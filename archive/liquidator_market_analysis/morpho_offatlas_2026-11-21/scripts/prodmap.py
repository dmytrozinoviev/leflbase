import re,json,collections
L=open('prod.log').read().splitlines()
B=json.load(open('blocks.json'));per={int(k):v for k,v in B['per'].items()}
E=json.load(open('enr.json'))
# chain: non-atlas prem per metacall block (off_atlas 0..30) for all rounds
A=json.load(open('ann.json'))['rows']
mc={}
for r in A:
    if r['atlas']: mc.setdefault(r['blk'],{'csym':r['csym'],'n':0,'prem':0.0,'ts':r['ts']}); mc[r['blk']]['n']+=1; mc[r['blk']]['prem']+=r['prem']
import bisect
mb=sorted(mc)
out=collections.defaultdict(float)
for t in E['tx']:
    if t['off_atlas'] is not None and t['off_atlas']<=30:
        out[t['blk']-t['off_atlas']]+=t['prem']
place={}  # blk -> (asset,round,line)
rx=re.compile(r"^(\S+ \S+) \| \[V6\] place (\S+) round=(\d+) blk=(\d+) metacall=(\S+).*ours=\[(.*?)\] of (\d+) verdict=(\S+)")
for l in L:
    m=rx.search(l)
    if m: place.setdefault(int(m.group(4)),[]).append((m.group(2),int(m.group(3)),m.group(1),m.group(6),m.group(8)))
rows=[]
for b in mb:
    o=out.get(b,0)
    if o<300: continue
    rows.append((b,mc[b]['csym'],mc[b]['n'],round(mc[b]['prem']),round(o),place.get(b)))
for r in rows: print(r)
json.dump({'rows':rows},open('prodmap.json','w'))
