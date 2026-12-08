import json,re,gzip,datetime as dt,collections
W=json.load(open('wtx.json'));ETH=1822
V=[]
for l in gzip.open('raw.log.gz','rt'):
    m=re.match(r"(\S+ \S+) \| \[V6\] (vt \w+|vts2 \w+|vt mid \w+)\s+(\S+)",l)
    if not m: continue
    ts=dt.datetime.strptime(m.group(1),"%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    tip=re.search(r"tip=([\d.]+)gwei",l)
    V.append(dict(ts=ts,k=m.group(2),a=m.group(3),tip=float(tip.group(1)) if tip else None,l=l))
L=[g for g in W if g['cls']=='left']
cat=collections.defaultdict(list)
for g in L:
    a=g['mk'].split('/')[0]
    near=[v for v in V if v['a']==a and -60<=g['ts']-v['ts']<=60]
    pl=[v for v in near if v['k']=='vt placed']
    if g['frm'][:10].lower() in ('0x1cd78507','0xedbd00e5') or (g['to'] or '')[:10].lower()=='0xb94a2a58': c='1 наша победа'
    elif any(v['k']=='vt wait' for v in near) and not pl: c='3 полоса занята другим раундом'
    elif pl:
        c='4 ставили, чаевые ниже победителя' if max(v['tip'] for v in pl)<g['tip'] else '5 ставили ≥, но цель не в нашей tx / tx не села'
    elif any('skip' in v['k'] for v in near): c='2 не ставили: баланс полосы < планки'
    else: c='6 движок не ставил (нет плана/вне окна)'
    cat[c].append(g)
def q(xs,p): xs=sorted(xs); return xs[min(len(xs)-1,int(p*len(xs)))] if xs else 0
print('категория | целей | премия | чаевые победителя p50/p80 | баланс нужен (0.39M газа×(tip+1)) p50/p80 ETH')
for c in sorted(cat):
    G=cat[c]; t=[g['tip'] for g in G]; need=[0.39e6*(g['tip']+1)*1e-9 for g in G]
    print(f"{c:52} {len(G):4} ${sum(g['pr'] for g in G):>8,.0f} | {q(t,.5):6.0f} {q(t,.8):6.0f} | {q(need,.5):.3f} {q(need,.8):.3f}")
# value by required balance for categories 2 and 3
for c in ('2 не ставили: баланс полосы < планки','3 полоса занята другим раундом','4 ставили, чаевые ниже победителя'):
    G=cat[c];print('\n',c)
    for B in (0.05,0.1,0.2,0.3,0.5,1.0):
        S=[g for g in G if 0.39e6*(g['tip']+1)*1e-9<=B]
        net=sum(0.9*g['pr']-g['used']*(g['tip']+1)*1e-9*ETH for g in S)
        print(f"   при балансе одиночки ≥{B}: целей {len(S)}, премия ${sum(g['pr'] for g in S):,.0f}, чистыми ≈${net:,.0f}")
print()
import datetime as dt
for c in sorted(cat):
    d=collections.defaultdict(lambda:[0,0])
    for g in cat[c]:
        k=dt.datetime.fromtimestamp(g['ts'],dt.timezone.utc).strftime('%d.%m'); d[k][0]+=1; d[k][1]+=g['pr']
    print(c[:40], ' '.join(f"{k}:{v[0]}/${v[1]:,.0f}" for k,v in sorted(d.items())))
