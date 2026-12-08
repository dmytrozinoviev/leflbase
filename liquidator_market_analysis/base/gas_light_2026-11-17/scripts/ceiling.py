"""Потолок рынка остатков Atlas по чаевым: одиночка-лайт ставит pct × приз / газ G (полоса bal ETH, лимит 1.2×G);
выигрывает, если её чаевые > чаевых победителя. Не учитывает, увидел ли движок цель вовремя (это код, не газ).
Запуск: python3 scripts/ceiling.py <wtx.json> [ETH]"""
import json,sys,collections,datetime as dt
W=json.load(open(sys.argv[1])); ETH=float(sys.argv[2]) if len(sys.argv)>2 else 1822
OURS=('0x1cd78507','0xedbd00e5','0xa328cc63','0x3f41272b','0x1c137093')
L=[g for g in W if g['cls']=='left' and g['pr']>=3 and g['frm'][:10].lower() not in OURS and (g['to'] or '')[:10].lower()!='0xb94a2a58']
def run(pct,G,bal,sel=lambda g:True):
    win=[]
    for g in L:
        if not sel(g): continue
        t=min(pct*g['pr']/ETH*1e18/G/1e9, bal*1e18/(1.2*G)/1e9)
        if t>g['tip']: win.append((g,G*(t+g['base']/1e9)*1e-9*ETH))
    return len(win),sum(g['pr'] for g,_ in win),sum(0.9*g['pr']-c for g,c in win)
days=sorted({dt.datetime.fromtimestamp(g['ts'],dt.timezone.utc).strftime('%m-%d') for g in L})
print(f"остатки (не наши, приз ≥$3): {len(L)} tx, ${sum(g['pr'] for g in L):,.0f}; дни {days[0]}…{days[-1]}")
for bal in (0.05,0.15):
    print(f"\nполоса {bal} ETH, pct 0.5:   газ → целей / премия / чистыми")
    base=None
    for G in (450_000,300_000,250_000):
        n,p,net=run(0.5,G,bal); base=net if base is None else base
        print(f"  {G//1000}k: {n:4} ${p:>9,.0f} ${net:>9,.0f}   прирост к 450k ${net-base:>8,.0f}")
print("\nпо дням (полоса 0.05, pct 0.5): чистыми 450k → 300k → 250k")
for d in days:
    s=lambda g,d=d: dt.datetime.fromtimestamp(g['ts'],dt.timezone.utc).strftime('%m-%d')==d
    r=[run(0.5,G,0.05,s)[2] for G in (450_000,300_000,250_000)]
    print(f"  {d}: ${r[0]:>7,.0f} → ${r[1]:>7,.0f} → ${r[2]:>7,.0f}   (остатков ${sum(g['pr'] for g in L if s(g)):,.0f})")
print("\nпо размеру приза (полоса 0.05): прирост 450k→300k")
for lo,hi in ((3,50),(50,200),(200,1000),(1000,3000),(3000,1e9)):
    s=lambda g,lo=lo,hi=hi: lo<=g['pr']<hi
    a=run(0.5,450_000,0.05,s);b=run(0.5,300_000,0.05,s)
    print(f"  ${lo}-{hi if hi<1e9 else '∞'}: целей {a[0]}→{b[0]}, чистыми ${a[2]:,.0f}→${b[2]:,.0f}")
