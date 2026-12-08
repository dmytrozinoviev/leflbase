#!/usr/bin/env python3
"""F1 — перепись Compound-v2-форков Flare (Kinetic и др.): comptroller, рынки, оракул, бонус, close factor.

Только чтение (eth_call). Эмиттеры берутся из скана (data/14.json.gz).
Запуск: python3 -I scripts/f1_census.py [--rpc URL] > data/f1_census.txt
"""
import argparse, gzip, json, os, urllib.request, collections

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, '..', 'data')

SEL = {
    'comptroller': '0x5fe3b567', 'underlying': '0x6f307dc3', 'symbol': '0x95d89b41',
    'oracle': '0x7dc0d1d0', 'getAllMarkets': '0xb0772d0b',
    'liquidationIncentiveMantissa': '0x4ada90af', 'closeFactorMantissa': '0xe8755446',
    'protocolSeizeShareMantissa': '0x6752e702', 'admin': '0xf851a440',
    'getUnderlyingPrice': '0xfc57d4df', 'markets': '0x8e8f294b',
}


def rpc(url, method, params):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
    req = urllib.request.Request(url, body, {'Content-Type': 'application/json', 'User-Agent': 'f1'})
    r = json.load(urllib.request.urlopen(req, timeout=20))
    if 'error' in r:
        raise RuntimeError(r['error'])
    return r['result']


def call(url, to, data):
    try:
        return rpc(url, 'eth_call', [{'to': to, 'data': data}, 'latest'])
    except Exception as ex:
        return None


def addr(h):
    return '0x' + h[-40:] if h and len(h) >= 66 else None


def uint(h):
    return int(h, 16) if h and h != '0x' else None


def string(h):
    if not h or len(h) < 130:
        return None
    try:
        b = bytes.fromhex(h[2:])
        n = int.from_bytes(b[32:64], 'big')
        return b[64:64 + n].decode(errors='replace')
    except Exception:
        return None


def arr_addr(h):
    if not h or len(h) < 130:
        return []
    b = h[2:]
    n = int(b[64:128], 16)
    return ['0x' + b[128 + 64 * i + 24:128 + 64 * (i + 1)] for i in range(n)]


def pad(a):
    return a[2:].lower().rjust(64, '0')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rpc', default='https://flare-api.flare.network/ext/C/rpc')
    a = ap.parse_args()
    u = a.rpc
    ev = json.load(gzip.open(os.path.join(DATA, '14.json.gz')))['events']
    emitters = collections.Counter(x['emitter'] for x in ev if x['protocol'] == 'compound_v2')
    comps = collections.defaultdict(set)
    for em in emitters:
        c = addr(call(u, em, SEL['comptroller']))
        comps[c].add(em)
    out = {'comptrollers': {}}
    for c, ems in comps.items():
        print(f'\n=== comptroller {c} (эмиттеров в скане: {len(ems)})')
        if not c:
            print('  нет comptroller():', ems)
            continue
        info = {
            'oracle': addr(call(u, c, SEL['oracle'])),
            'admin': addr(call(u, c, SEL['admin'])),
            'liq_incentive': (uint(call(u, c, SEL['liquidationIncentiveMantissa'])) or 0) / 1e18,
            'close_factor': (uint(call(u, c, SEL['closeFactorMantissa'])) or 0) / 1e18,
            'markets': [],
        }
        code = rpc(u, 'eth_getCode', [info['oracle'], 'latest']) if info['oracle'] else '0x'
        info['oracle_code_len'] = (len(code) - 2) // 2
        print(f"  oracle {info['oracle']} (код {info['oracle_code_len']} Б), admin {info['admin']}, "
              f"liqIncentive {info['liq_incentive']}, closeFactor {info['close_factor']}")
        for m in arr_addr(call(u, c, SEL['getAllMarkets'])):
            sym = string(call(u, m, SEL['symbol']))
            und = addr(call(u, m, SEL['underlying']))
            usym = string(call(u, und, SEL['symbol'])) if und else 'native'
            pss = uint(call(u, m, SEL['protocolSeizeShareMantissa']))
            px = uint(call(u, info['oracle'], SEL['getUnderlyingPrice'] + pad(m))) if info['oracle'] else None
            mk = call(u, c, SEL['markets'] + pad(m))
            cf = uint('0x' + mk[2 + 64:2 + 128]) / 1e18 if mk and len(mk) >= 130 else None
            row = {'ctoken': m, 'symbol': sym, 'underlying': und, 'usym': usym,
                   'protocol_seize_share': pss / 1e18 if pss is not None else None,
                   'collateral_factor': cf, 'oracle_price_raw': px,
                   'in_scan': emitters.get(m, 0)}
            info['markets'].append(row)
            print(f"  {m} {sym:>10} und {usym:>10} CF {cf} seizeShare {row['protocol_seize_share']} "
                  f"px {px} событий {row['in_scan']}")
        out['comptrollers'][c] = info
    json.dump(out, open(os.path.join(DATA, 'f1_census.json'), 'w'), indent=1)


if __name__ == '__main__':
    main()
