#!/usr/bin/env python3
"""N0 Monad (ИТОГ §0.4): где производители блоков и у каких лидеров мы проигрываем. Только чтение, бесплатно.

1. Валидаторы: monad.valopers.com/analytics (valId, ставка, GeoIP узла: город, провайдер, lat/lon) —
   в странице Next.js лежит JSON {"totalValidators":…,"validators":[…]}.
2. Адрес автора блока: системная tx индекса 0 каждого блока — `syscallReward(address)` (0x791bdcf3) на 0x…1000;
   аргумент = адрес из secp-ключа валидатора. Ключ — из стейкинг-прекомпайла `getValidator(uint64 valId)`
   (0x…1000, последний bytes-аргумент = 33 байта сжатого secp256k1) → keccak(несжатый)[12:].
   `miner` блока — адрес получателя награды (у многих свой), поэтому связка miner → автор — по выборке блоков.
3. Выборка блоков за --hours (каждый --step-й) → доля блоков по городу / стране / провайдеру / макрорегиону.
4. RTT-оценка от площадок-кандидатов до лидеров по доле блоков (ms_n0_geo.site_table).
5. Наши данные R1f/R1h (`networks/monad/data/r1{f_send,h_prio}.json.gz`: tx по transmit, блок, индекс, miner) и гонки R1c
   (`r1c_races.json.gz`: состав блоков гонок Neverland) → по региону лидера: в b0+1 ли мы, индекс; кто из эшелона наверху.

  python ms_n0_monad.py --data ../networks/monad/data --hours 24 --step 40 --json n0_monad.json.gz
"""
import argparse
import collections
import gzip
import json
import os
import re
import statistics
import sys
import time
import urllib.request

from eth_keys import keys
from eth_utils import keccak

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ms_n0_geo as G  # noqa: E402

RPCS = ['https://rpc.monad.xyz', 'https://monad-mainnet.drpc.org']  # rpc1 — 403 на пакеты, rpc3 — 413 на 25 полных блоков
STAKING = '0x0000000000000000000000000000000000001000'
SEL_GETVAL = keccak(text='getValidator(uint64)')[:4].hex()
SEL_REWARD = '0x791bdcf3'
SPAM = '0xd32edf66'  # контракт спам-бота R1h (to)

_ri = 0


def rpc_batch(calls, tries=6):
    global _ri
    body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    for k in range(tries):
        url = RPCS[_ri % len(RPCS)]
        _ri += 1
        try:
            r = urllib.request.Request(url, body, {'content-type': 'application/json', 'user-agent': 'n0'})
            res = json.load(urllib.request.urlopen(r, timeout=30))
            if isinstance(res, dict):
                raise RuntimeError(str(res)[:200])
            res = sorted(res, key=lambda x: x['id'])
            if any('error' in x for x in res):
                raise RuntimeError(str([x for x in res if 'error' in x][0])[:200])
            return [x['result'] for x in res]
        except Exception as e:  # noqa: BLE001
            print(f'[rpc] {url} {e}', file=sys.stderr)
            time.sleep(1 + 2 * k)
    raise RuntimeError('rpc: все попытки')


def load_valopers(path):
    if path and os.path.exists(path):
        return json.load(open(path))
    req = urllib.request.Request('https://monad.valopers.com/analytics', headers={'user-agent': 'Mozilla/5.0'})
    s = urllib.request.urlopen(req, timeout=60).read().decode()
    parts = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', s, re.S)
    t = ''.join(json.loads('"' + p + '"') for p in parts)
    i = t.find('{"totalValidators"')
    d, _ = json.JSONDecoder().raw_decode(t[i:])
    return d


def secp_addr(ret_hex):
    """getValidator → последний динамический bytes: [смещение][len 33][ключ]. Берём bytes длиной 33."""
    b = bytes.fromhex(ret_hex[2:])
    for off in range(0, len(b) - 64, 32):
        if int.from_bytes(b[off:off + 32], 'big') == 33 and b[off + 32] in (2, 3):
            pk = keys.PublicKey.from_compressed_bytes(b[off + 32:off + 65])
            return pk.to_checksum_address().lower()
    return None


def pct(a, b):
    return f'{100 * a / b:5.1f}%' if b else '   — '


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', required=True, help='networks/monad/data (R1f/R1h/R1c)')
    ap.add_argument('--valopers', help='кэш JSON валидаторов (иначе — скачать)')
    ap.add_argument('--hours', type=float, default=24)
    ap.add_argument('--step', type=int, default=40)
    ap.add_argument('--json', help='выход json.gz')
    a = ap.parse_args()
    out = print

    d = load_valopers(a.valopers)
    V = d['validators']
    out(f'N0 Monad — {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}')
    out(f'валидаторов (valopers): {len(V)}, ставка {d["totalStakeMon"] / 1e9:.2f} млрд MON')

    # 2. secp → адрес автора
    calls = [('eth_call', [{"to": STAKING, "data": "0x" + SEL_GETVAL + "%064x" % v['valId']}, 'latest']) for v in V]
    res = []
    for i in range(0, len(calls), 40):
        res += rpc_batch(calls[i:i + 40])
    by_author = {}
    for v, r in zip(V, res):
        v['author'] = secp_addr(r)
        if v['author']:
            by_author[v['author']] = v
    out(f'адрес автора из secp-ключа: {len(by_author)}/{len(V)}')

    # 3. выборка блоков
    head = int(rpc_batch([('eth_blockNumber', [])])[0], 16)
    nblk = int(a.hours * 3600 / 0.4)
    nums = list(range(head - nblk, head, a.step))
    blocks = []
    for i in range(0, len(nums), 10):
        rs = rpc_batch([('eth_getBlockByNumber', [hex(n), True]) for n in nums[i:i + 10]])
        for B in rs:
            tx0 = B['transactions'][0] if B['transactions'] else None
            au = ('0x' + tx0['input'][-40:]) if tx0 and tx0['input'].startswith(SEL_REWARD) else None
            blocks.append((int(B['number'], 16), B['miner'].lower(), au))
        if i % 300 == 0:
            print(f'[blk] {i}/{len(nums)}', file=sys.stderr)
    m2a = collections.defaultdict(collections.Counter)
    for _, mi, au in blocks:
        if au:
            m2a[mi][au] += 1
    miner_author = {mi: c.most_common(1)[0][0] for mi, c in m2a.items()}
    known = [b for b in blocks if b[2] in by_author]
    out(f'выборка: {len(blocks)} блоков за {a.hours:.0f} ч (каждый {a.step}-й, {nums[0]}…{nums[-1]}); '
        f'автор известен: {pct(len(known), len(blocks))}; разных авторов {len({b[2] for b in blocks})}, '
        f'miner → автор однозначно: {sum(1 for c in m2a.values() if len(c) == 1)}/{len(m2a)}')

    vb = lambda b: by_author[b[2]]  # noqa: E731
    G.share_table(known, lambda b: f'{vb(b)["city"]}, {vb(b)["countryCode"]}', lambda b: 1, 'доля блоков по городу', out)
    G.share_table(known, lambda b: vb(b)['countryCode'], lambda b: 1, 'доля блоков по стране', out, 10)
    G.share_table(known, lambda b: vb(b)['isp'], lambda b: 1, 'доля блоков по провайдеру', out, 10)
    G.share_table(known, lambda b: G.macro(vb(b)['lat'], vb(b)['lon']), lambda b: 1, 'доля блоков по макрорегиону', out)
    G.share_table(known, lambda b: vb(b)['name'], lambda b: 1, 'топ лидеров по блокам', out, 10)
    # ставка vs блоки (лидер ∝ ставке?)
    bc = collections.Counter(b[2] for b in known)
    tot = sum(bc.values())
    dev = [(abs(100 * bc[v['author']] / tot - v['sharePct']), v['name']) for v in V if v.get('author') and v['sharePct'] > 1]
    out(f'\nлидер ∝ ставке: у валидаторов > 1% ставки |доля блоков − доля ставки| p50 '
        f'{statistics.median(x for x, _ in dev):.2f} п.п., макс {max(dev)[0]:.2f} ({max(dev)[1]})')
    pts = [(vb(b)['lat'], vb(b)['lon'], 1) for b in known if vb(b)['lat'] is not None]
    sites = G.site_table(pts, 'Monad', out)

    # 5. наши tx по региону лидера
    def region_of_miner(mi):
        v = by_author.get(miner_author.get(mi.lower()))
        return (G.macro(v['lat'], v['lon']), v['city'], v) if v else ('?', '?', None)

    hel = G.SITES['Helsinki (Hetzner, мы сейчас)']
    rep = {}
    for fn, label in (('r1f_send.json.gz', 'R1f (2 gwei)'), ('r1h_prio.json.gz', 'R1h (2/20/100/500 gwei)')):
        p = os.path.join(a.data, fn)
        if not os.path.exists(p):
            continue
        D = json.load(gzip.open(p))
        mm = D.get('miner', {})
        recs = [r for r in D['recs'] if r.get('kind') == 'T' and r.get('arm') == 'all' and r.get('blk')]
        agg = collections.defaultdict(lambda: [0, 0, [], 0])
        byrtt = collections.defaultdict(lambda: [0, 0, 0])
        hi = collections.defaultdict(lambda: [0, 0])
        for r in recs:
            lead = mm.get(str(r['b0'] + 1))
            reg, city, v = region_of_miner(lead) if lead else ('?', '?', None)
            g = agg[reg]
            g[0] += 1
            ok = r['blk'] == r['b0'] + 1
            g[1] += ok
            if ok:
                g[2].append(r['idx'])
            if (r.get('prio_gwei') or 2) >= 100:
                hi[reg][0] += 1
                hi[reg][1] += ok and r['idx'] <= 1
            if v and v['lat'] is not None:
                t = G.rtt_ms(hel, (v['lat'], v['lon']))
                bkt = '<15 мс' if t < 15 else '15–40 мс' if t < 40 else '40–100 мс' if t < 100 else '≥100 мс'
                byrtt[bkt][0] += 1
                byrtt[bkt][1] += ok
        out(f'\n── {label}: наши tx по transmit (все узлы) по региону лидера b0+1 ──')
        out(f'{"регион лидера":28} {"n":>4} {"в b0+1":>7} {"индекс p50":>10} {"≥100 gwei: n, индекс ≤1":>24}')
        for reg, (n, ok, idx, _) in sorted(agg.items(), key=lambda x: -x[1][0]):
            h = hi.get(reg, [0, 0])
            out(f'{reg:28} {n:4} {pct(ok, n):>7} {statistics.median(idx) if idx else "—":>10} '
                f'{h[0]:>14} {pct(h[1], h[0]):>9}')
        out('  по оценке RTT Хельсинки → лидер b0+1:')
        for k in ('<15 мс', '15–40 мс', '40–100 мс', '≥100 мс'):
            n, ok, _ = byrtt[k]
            out(f'    {k:10} n {n:4}  в b0+1 {pct(ok, n)}')
        rep[fn] = {k: v[:2] for k, v in agg.items()}

    # Победители Neverland (R1, 90 сут): EOA → контракт. 0xd32edf — общий маршрутизатор эшелона (его же tx
    # «спам-бота» R1h наверху 90% блоков), поэтому «эшелон против спам-бота» по полю to не разделить.
    p = os.path.join(a.data, 'r1_neverland.json.gz')
    if os.path.exists(p):
        D = json.load(gzip.open(p))
        usd = collections.Counter()
        cnt = collections.Counter()
        for r in D['rows']:
            k = (r['from'][:10], r['to'][:10])
            usd[k] += r['pp']
            cnt[k] += 1
        tot = sum(usd.values()) or 1
        out('\n── Neverland R1 (90 сут): победитель EOA → контракт ──')
        for k, v in usd.most_common(8):
            out(f'  {k[0]} → {k[1]}  {cnt[k]:3} соб.  ${v:7,.0f}  {100 * v / tot:4.0f}%')
        d32 = sum(v for (f, t), v in usd.items() if t == SPAM)
        out(f'  через {SPAM}: ${d32:,.0f} = {100 * d32 / tot:.0f}% премии')
        reg = collections.defaultdict(collections.Counter)
        mm = {}
        for fn in ('r1f_send.json.gz', 'r1h_prio.json.gz'):
            q = os.path.join(a.data, fn)
            if os.path.exists(q):
                mm.update(json.load(gzip.open(q)).get('miner', {}))
        rc = os.path.join(a.data, 'r1c_races.json.gz')
        if os.path.exists(rc):
            for blk, mi, w, usd_ in json.load(gzip.open(rc))['A']:
                reg[region_of_miner(mi)[0]][w[:10]] += usd_
            out('  победители гонок R1c ($) по региону лидера блока:')
            for g, c in reg.items():
                out(f'    {g:28} ' + ', '.join(f'{k} ${v:,.0f}' for k, v in c.most_common(4)))

    if a.json:
        json.dump({'validators': V, 'blocks': blocks, 'miner_author': miner_author, 'sites': sites, 'ours': rep},
                  gzip.open(a.json, 'wt'))
        print(f'сохранено: {a.json}', file=sys.stderr)


if __name__ == '__main__':
    main()
