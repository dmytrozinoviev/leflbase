import json,re,gzip,datetime as dt,collections,glob
W=json.load(open('wtx.json'));E=json.load(open('events.json'))
AL={'cbBTC':{'cbBTC','tBTC','cbBTC+tBTC'},'tBTC':{'cbBTC','tBTC'}}
V=[]
for f in sorted(glob.glob(''+__import__('sys').argv[1]+'/engine_*.log')):
  for l in open(f,errors='ignore'):
    m=re.match(r"(\S+ \S+) \| \[V6\] (vt \w+|vts2 \w+|vt mid \w+|place|summary)\s+(\S+) round=(\d+)",l)
    if not m: continue
    ts=dt.datetime.strptime(m.group(1),"%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    tip=re.search(r"tip=([\d.]+)gwei",l)
    V.append(dict(ts=ts,k=m.group(2),a=m.group(3),r=m.group(4),tip=float(tip.group(1)) if tip else None,l=l.strip()))
json.dump(V,open('./V.json','w'))
L=[g for g in W if g['cls']=='left']
cat=collections.defaultdict(list)
for g in L:
    a=g['mk'].split('/')[0]; A=AL.get(a,{a})
    near=[v for v in V if v['a'] in A and -90<=g['ts']-v['ts']<=60]
    pl=[v for v in near if v['k']=='vt placed']
    if g['frm'][:10].lower() in ('0x1cd78507','0xedbd00e5','0xa328cc63') or (g['to'] or '')[:10].lower()=='0xb94a2a58': c='1 наша победа'
    elif any(v['k']=='vt wait' for v in near) and not pl: c='3 полоса занята'
    elif pl: c='4 чаевые ниже' if max(v['tip'] for v in pl)<g['tip'] else '5 ставили ≥, не взяли'
    elif any('skip' in v['k'] for v in near): c='2 skip'
    elif near: c='6a был план, не ставили'
    else: c='6b никаких строк V6'
    g['cat']=c; g['rounds']=sorted({(v['a'],v['r']) for v in near}); cat[c].append(g)
for c in sorted(cat): print(f"{c:28} {len(cat[c]):4} ${sum(g['pr'] for g in cat[c]):>9,.0f}")
json.dump(L,open('./L.json','w'))
