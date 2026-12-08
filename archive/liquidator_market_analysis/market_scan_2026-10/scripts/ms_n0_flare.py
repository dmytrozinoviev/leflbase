#!/usr/bin/env python3
"""N0 Flare (ИТОГ §0.4): где валидаторы (они же предлагают блоки C-chain, Snowman++: окно предложения ∝ ставке).

1. `platform.getCurrentValidators` (flare-api.flare.network/ext/bc/P) → nodeID, вес (стейк + делегирование).
2. `info.peers` (…/ext/info) несколько раз (за балансировщиком разные узлы) → nodeID → публичный IP.
3. Геолокация IP: ip-api.com/batch (бесплатно, 100 IP на запрос, ≤ 15 запросов/мин).
4. Доля веса по городу / стране / провайдеру / макрорегиону; RTT-оценка от площадок (ms_n0_geo.site_table).

Что N0 не отвечает: увидит ли не-валидатор gossip `submitAndPass` (R1a) — это N2 (свой узел).

  python ms_n0_flare.py --rounds 6 --json n0_flare.json.gz
"""
import argparse
import collections
import gzip
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ms_n0_geo as G  # noqa: E402

API = 'https://flare-api.flare.network'


def call(path, method, params=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    r = urllib.request.Request(API + path, body, {'content-type': 'application/json', 'user-agent': 'n0'})
    return json.load(urllib.request.urlopen(r, timeout=60))['result']


def geolocate(ips):
    res = {}
    ips = list(ips)
    for i in range(0, len(ips), 100):
        body = json.dumps([{"query": ip, "fields": "status,query,country,countryCode,city,lat,lon,isp,as"}
                           for ip in ips[i:i + 100]]).encode()
        r = urllib.request.Request('http://ip-api.com/batch', body, {'content-type': 'application/json'})
        for x in json.load(urllib.request.urlopen(r, timeout=60)):
            if x.get('status') == 'success':
                res[x['query']] = x
        time.sleep(4.5)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rounds', type=int, default=6, help='сколько раз спросить info.peers')
    ap.add_argument('--json')
    a = ap.parse_args()
    out = print

    vals = call('/ext/bc/P', 'platform.getCurrentValidators')['validators']
    W = {}
    for v in vals:
        w = int(v['weight'])
        for dl in v.get('delegators') or []:
            w += int(dl.get('weight') or dl.get('stakeAmount') or 0)
        W[v['nodeID']] = W.get(v['nodeID'], 0) + w
    tot = sum(W.values())

    peers = {}
    for k in range(a.rounds):
        try:
            ps = call('/ext/info', 'info.peers')['peers']
        except Exception as e:  # noqa: BLE001
            print(f'[peers] {e}', file=sys.stderr)
            continue
        for p in ps:
            ip = (p.get('publicIP') or p.get('ip') or '').rsplit(':', 1)[0].strip('[]')
            if ip and not ip.startswith(('10.', '192.168.', '127.')):
                peers.setdefault(p['nodeID'], ip)
        print(f'[peers] раунд {k + 1}: всего nodeID с IP {len(peers)}', file=sys.stderr)
        time.sleep(2)

    geo = geolocate({peers[n] for n in W if n in peers})
    rows = []
    for n, w in W.items():
        ip = peers.get(n)
        g = geo.get(ip) if ip else None
        rows.append({'nodeID': n, 'weight': w, 'ip': ip, 'geo': g})
    cov = sum(r['weight'] for r in rows if r['geo'])

    out(f'N0 Flare — {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}')
    out(f'валидаторов {len(W)}, вес {tot / 1e9 / 1e9:.2f} млрд FLR; IP найден у {sum(1 for r in rows if r["ip"])}, '
        f'геолокация у {sum(1 for r in rows if r["geo"])} — покрытие по весу {100 * cov / tot:.1f}%')
    top = sorted(rows, key=lambda r: -r['weight'])
    out(f'топ-10 валидаторов держат {100 * sum(r["weight"] for r in top[:10]) / tot:.1f}% веса, '
        f'топ-30 — {100 * sum(r["weight"] for r in top[:30]) / tot:.1f}%')
    known = [r for r in rows if r['geo']]
    G.share_table(known, lambda r: f'{r["geo"]["city"]}, {r["geo"]["countryCode"]}', lambda r: r['weight'],
                  'доля веса по городу (из геолоцированных)', out)
    G.share_table(known, lambda r: r['geo']['countryCode'], lambda r: r['weight'], 'доля веса по стране', out, 10)
    G.share_table(known, lambda r: r['geo']['isp'], lambda r: r['weight'], 'доля веса по провайдеру', out, 10)
    G.share_table(known, lambda r: G.macro(r['geo']['lat'], r['geo']['lon']), lambda r: r['weight'],
                  'доля веса по макрорегиону', out)
    out('\nтоп-15 по весу:')
    for r in top[:15]:
        g = r['geo'] or {}
        out(f'  {r["nodeID"][:20]} {100 * r["weight"] / tot:5.2f}%  {g.get("city", "?")}, {g.get("countryCode", "?")}'
            f'  {g.get("isp", "")[:30]}')
    sites = G.site_table([(r['geo']['lat'], r['geo']['lon'], r['weight']) for r in known], 'Flare', out)

    if a.json:
        json.dump({'rows': rows, 'sites': sites}, gzip.open(a.json, 'wt'))
        print(f'сохранено: {a.json}', file=sys.stderr)


if __name__ == '__main__':
    main()
