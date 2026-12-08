import json,re,gzip,datetime as dt,collections
W=json.load(open('wtx.json'));ETH=1822
V=[]
for l in gzip.open('raw.log.gz','rt'):
    m=re.match(r"(\S+ \S+) \| \[V6\] (vt placed)\s+(\S+)",l)
    if not m: continue
    ts=dt.datetime.strptime(m.group(1),"%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    tip=re.search(r"tip=([\d.]+)gwei",l); gas=re.search(r" gas=(\d+)",l); txs=re.search(r"txs=(\d+)",l)
    V.append(dict(ts=ts,a=m.group(3),tip=float(tip.group(1)),gas=int(gas.group(1)) if gas else None,txs=int(txs.group(1)) if txs else 1))
L=[g for g in W if g['cls']=='left' and not (g['frm'][:10].lower() in ('0x1cd78507','0xedbd00e5') or (g['to'] or '')[:10].lower()=='0xb94a2a58')]
rows=[]
for g in L:
    a=g['mk'].split('/')[0]
    pl=[v for v in V if v['a']==a and -60<=g['ts']-v['ts']<=60 and v['gas']]
    if not pl: continue
    best=max(pl,key=lambda v:v['tip'])
    if best['tip']>=g['tip']: continue
    rows.append((g,best))
print("категория 'ставили, чаевые ниже': целей",len(rows),"премия $%.0f"%sum(g['pr'] for g,_ in rows))
for lim in (1000,3000):
  R=[(g,b) for g,b in rows if g['pr']<lim]
  out=[]
  for G in (450000,300000,250000):
    w=[(g,G*(min(0.5*g['pr']/ETH*1e18/G/1e9,0.05e18/(1.2*G)/1e9)+0.005)*1e-9*ETH) for g,b in R if min(0.5*g['pr']/ETH*1e18/G/1e9,0.05e18/(1.2*G)/1e9)>g['tip']]
    out.append(f"{G//1000}k: {len(w)} ${sum(0.9*g['pr']-c for g,c in w):,.0f}")
  print(f"приз < ${lim}: целей {len(R)} | "+" | ".join(out))
