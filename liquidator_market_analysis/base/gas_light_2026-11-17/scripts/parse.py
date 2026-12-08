import gzip,re,json,collections
RX=re.compile(r"^(\S+ \S+) \| \[MORPHO_MISSED\] (\S+) (0x\w+) repaid≈\$([\d,]+) premium≈\$([\d,.]+) by (0x\w+)( 🏛ATLAS)?.*?block=(\d+)")
ev=[];atl=collections.Counter()
for l in gzip.open('raw_01_08.log.gz','rt'):
    m=RX.search(l)
    if not m: continue
    ts,mk,b,rep,pr,by,a,blk=m.groups()
    blk=int(blk);pr=float(pr.replace(',',''))
    if a: atl[blk]+=1; continue
    ev.append(dict(ts=ts,mk=mk,b=b,rep=float(rep.replace(',','')),pr=pr,by=by,blk=blk))
# dedupe
seen=set();E=[]
for e in ev:
    k=(e['b'],e['blk'])
    if k in seen: continue
    seen.add(k);E.append(e)
for e in E:
    e['atlas_blk']=atl.get(e['blk'],0)
    e['atlas_near']=sum(atl.get(e['blk']+d,0) for d in range(-30,31))
json.dump(E,open('events.json','w'))
big=[e for e in E if e['pr']>=3]
print(len(E),len(big),round(sum(e['pr'] for e in E)),round(sum(e['pr'] for e in big)))
c=collections.defaultdict(lambda:[0,0.0])
for e in big:
    k=(e['mk'],'left' if e['atlas_near'] else 'solo'); c[k][0]+=1;c[k][1]+=e['pr']
for k,v in sorted(c.items(),key=lambda x:-x[1][1])[:30]: print(k,v[0],round(v[1]))
print('blocks',len({e['blk'] for e in big}))
