import json,re,gzip,datetime as dt,collections
W=json.load(open('wtx.json'))
V=[]
for l in gzip.open('raw.log.gz','rt'):
    m=re.match(r"(\S+ \S+) \| \[V6\] (vt placed|vt skip|vt wait|vt mid skip|vts2 skip|vt result|vts2 placed|vt mid placed|vt plan)\s+(\S+)",l)
    if not m: continue
    ts=dt.datetime.strptime(m.group(1),"%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    tip=re.search(r"tip=([\d.]+)gwei",l); bal=re.search(r"bal=([\d.]+)",l)
    V.append(dict(ts=ts,k=m.group(2),a=m.group(3),tip=float(tip.group(1)) if tip else None,bal=float(bal.group(1)) if bal else None,l=l.strip()[:300]))
print(collections.Counter(v['k'] for v in V))
L=[g for g in W if g['cls']=='left']
cat=collections.defaultdict(lambda:[0,0.0]);rows=[]
for g in sorted(L,key=lambda g:-g['pr']):
    a=g['mk'].split('/')[0]
    near=[v for v in V if v['a']==a and -60<=g['ts']-v['ts']<=60]
    pl=[v for v in near if 'placed' in v['k']]
    sk=[v for v in near if 'skip' in v['k'] or v['k']=='vt wait']
    if g['to'][:10].lower() in ('0xb94a2a58',) or g['frm'][:10].lower() in ('0x1cd78507','0xedbd00e5'): c='наша победа'
    elif pl:
        mt=max(v['tip'] or 0 for v in pl)
        c='ставили, чаевые ниже' if mt<g['tip'] else 'ставили, чаевые ≥ победителя'
    elif sk: c='пропуск: баланс/полоса'
    elif any(v['a']==a and -60<=g['ts']-v['ts']<=60 and v['k']=='vt plan' for v in V): c='план без ставки'
    else: c='движок не видел раунд'
    cat[c][0]+=1;cat[c][1]+=g['pr']
    rows.append((c,g['mk'],round(g['pr']),round(g['tip'],1),[ (v['k'],v['tip']) for v in pl][:3]))
for k,v in sorted(cat.items(),key=lambda x:-x[1][1]): print(f"{k:32} {v[0]:4} ${v[1]:,.0f}")
for r in rows[:40]: print(r)
json.dump(rows,open('left_rows.json','w'))
