"""Контрфакт LEFT: одиночки через лайт ниже порога $300 / больше 3 штук (17.11). Запуск из ../pour_2026-11-09_16/data:
   python3 ../../gas_light_2026-11-17/scripts/singles_cf.py
Остатки Atlas 09–16.11 (не transmit cbETH/AERO, приз ≥ $3), каждая цель — со ставкой своего победителя (blocks.json).
Цепочка раунда (цели по призу) на полосе LEFT bal × 0.9: одиночки (лайт: газ 185k + ноги, лимит ×1.35; V7: лимит
left_gas, ставка на 0.5 × формулы) и куски по 8 (V7). Ставка = доля приза / газ ставки, потолок — баланс на лимит и 1000
gwei; бюджет цепочки = ожидаемые траты по порядку ценности (left_reserve: раунд < $3k — max(0.4, приз/3000) баланса).
Верхняя граница: считаем, что все остатки были в плане LEFT (ранг > 30) и tx легла бы до победителя при большей ставке."""
import json, collections, sys
E = json.load(open('events.json')); B = json.load(open('blocks.json'))
ETH = 1822.0; USE = 0.9; TR = {'cbETH', 'AERO', 'weETH', 'wstETH'}
OURS = ('0x1cd78507', '0xedbd00e5', '0xa328cc63')
LEGS = {'cbBTC': 110_000, 'cbXRP': 110_000, 'WETH': 110_000, 'tBTC': 110_000}

def winner(e):
    b = B.get(str(e['blk']))
    if not b: return None
    for x in b['liq']:
        if any(bb.startswith(e['b'][2:].lower()) for bb in x['borrowers']):
            return dict(tip=(x['eff'] - b['base']) / 1e9, frm=x['frm'].lower(), base=b['base'] / 1e9)
    return None

T = []
for e in E:
    a = e['mk'].split('/')[0]
    if e['pr'] < 3 or a in TR or not e.get('atlas_near'): continue
    w = winner(e)
    if not w or w['frm'][:10] in OURS: continue
    T.append(dict(a=a, pr=e['pr'], blk=e['blk'], wt=w['tip'], base=w['base']))
# раунды: тот же залог, блоки в пределах 60
T.sort(key=lambda t: (t['a'], t['blk']))
rounds, cur = [], []
for t in T:
    if cur and (t['a'] != cur[-1]['a'] or t['blk'] - cur[0]['blk'] > 60):
        rounds.append(cur); cur = []
    cur.append(t)
if cur: rounds.append(cur)

def run(S, K, lite, bal):
    won_pr = cost = 0.0; won_n = 0; txs = 0
    for r in rounds:
        r = sorted(r, key=lambda t: -t['pr'])
        legs = LEGS.get(r[0]['a'], 220_000)
        prize = sum(t['pr'] for t in r)
        budget = bal * USE * (max(0.4, prize / 3000) if prize < 3000 else 1.0) * 1e18
        k = 0
        while k < min(K, len(r)) and r[k]['pr'] >= S: k += 1
        plan = []
        for t in r[:k]:
            if lite:
                g_tip = g_real = 185_000 + legs; lim = int(g_tip * 1.35)
            else:
                lim = 300_000 + 50_000 + int(1.3 * legs); g_tip = int(0.5 * (560_000 + legs)); g_real = 185_000 + legs + 65_000
            plan.append(([t], t['pr'], g_tip, g_real, lim, 0.5 if t['pr'] >= 500 else 0.35))
        rest = r[k:]
        for i in range(0, len(rest), 8):
            ch = rest[i:i + 8]; n = len(ch)
            lim = 300_000 + 50_000 * n + int(1.3 * legs); g_tip = int(0.5 * (500_000 + 60_000 * n + legs))
            plan.append((ch, sum(t['pr'] for t in ch), g_tip, int(0.6 * lim), lim, 0.35))
        spent = 0.0
        for ch, val, g_tip, g_real, lim, pct in plan:            # порядок — по ценности (LEFT3)
            want = min(1000.0, pct * val / ETH * 1e18 / g_tip / 1e9)
            base = ch[0]['base'] * 4
            cap_bal = bal * USE * 1e18 / lim / 1e9 - base
            room = (budget - spent) / g_real / 1e9 - base
            tip = min(want, cap_bal, room)
            if tip < 0.1: continue
            txs += 1
            got = [t for t in ch if tip > t['wt']]
            if got:
                spent += g_real * (tip + ch[0]['base']) * 1e9
                won_n += len(got); won_pr += sum(t['pr'] for t in got)
                cost += g_real * (tip + ch[0]['base']) / 1e9 * ETH
    return won_n, won_pr, cost, txs

print(f"остатков (не наши, ≥$3): {len(T)} целей ${sum(t['pr'] for t in T):,.0f}, раундов {len(rounds)}")
for bal in (0.2, 0.4):
    print(f"\nполоса LEFT {bal} ETH:            целей   премия    газ   чистыми   tx")
    for name, S, K, lite in (("сейчас: ≥$300, ≤3, V7", 300, 3, False), ("≥$300, ≤3, лайт", 300, 3, True),
                             ("≥$100, ≤8, лайт", 100, 8, True), ("≥$100, ≤16, лайт", 100, 16, True),
                             ("≥$50, ≤16, лайт", 50, 16, True), ("≥$20, ≤40, лайт", 20, 40, True)):
        n, p, c, tx = run(S, K, lite, bal)
        print(f"  {name:<24} {n:5} ${p:>8,.0f} ${c:>6,.0f} ${p * 0.9 - c:>8,.0f} {tx:5}")
