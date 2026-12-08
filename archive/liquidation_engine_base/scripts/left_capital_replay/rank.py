import json,re,collections
exec(open("replay.py").read().split("print(\"пул")[0])
# раунды Atlas: блок metacall по рынку + призы его целей
atl=collections.defaultdict(list)
for l in open("na_all.log"):
    if "ATLAS" not in l: continue
    m=re.search(r"\] (\S+) 0x\w+ repaid≈\$[\d,]+ premium≈\$([0-9,.]+).*block=(\d+)",l)
    if m: atl[(m.group(1),int(m.group(3)))].append(float(m.group(2).replace(",","")))
rounds=sorted(atl)           # (market, block)
def round_of(mk,blk):
    best=None
    for (m,b) in rounds:
        if m==mk and 0<=blk-b<=75 and (best is None or b>best): best=b
    return best
# ранг каждой цели вне Atlas в своём раунде (вместе с целями Atlas), по призу
grp=collections.defaultdict(list)
for r in rows:
    rb=round_of(r["mk"],r["blk"]); r["round"]=rb
    if rb is not None: grp[(r["mk"],rb)].append(r)
noatl=[r for r in rows if r["round"] is None]
for key,ts in grp.items():
    allp=sorted([("A",p) for p in atl[key]]+[("N",id(t)) for t in ts],key=lambda x:0)
    prizes=sorted(atl[key]+[t["prize"] for t in ts],reverse=True)
    for t in ts:
        t["rank"]=1+sum(1 for p in prizes if p>t["prize"])
        t["K"]=len(atl[key])
print("целей вне Atlas в раундах Atlas:",sum(len(v) for v in grp.values()),"| вне раундов Atlas (cbETH/прочие):",len(noatl),
      "$%.0f"%sum(t["prize"] for t in noatl))
inr=[t for v in grp.values() for t in v]
le30=[t for t in inr if t["rank"]<=30]; gt30=[t for t in inr if t["rank"]>30]
print("в раундах Atlas: ранг ≤30 — %d целей $%.0f | ранг >30 (зона LEFT) — %d целей $%.0f"%(len(le30),sum(t["prize"] for t in le30),len(gt30),sum(t["prize"] for t in gt30)))
print("K Atlas по раундам с остатками:",sorted(collections.Counter(min(t['K'],40) for t in inr).items())[:20])
# реплей: только зона LEFT (ранг>30), по раунду (вся пачка — в блоке разлока), правило 35%, и «знаем ставки»
by_round=collections.defaultdict(list)
for t in gt30: by_round[(t["mk"],t["round"])].append(t)
by_round_all=collections.defaultdict(list)
for t in inr: by_round_all[(t["mk"],t["round"])].append(t)
for r in (0.8,0.6):
  for bal in (0.2,0.5,1.0):
    out=[]
    for lab,src in (("LEFT ранг>30",by_round),("все остатки раунда",by_round_all)):
        po=sum(max(0,oracle(ts,bal,r,g_new,L_new)[0]) for ts in src.values())
        pp=sum(max(0,policy(ts,bal,r,g_new,L_new,0.35)[0]) for ts in src.values())
        out.append(f"{lab}: знаем ставки ${po:,.0f} / правило ${pp:,.0f}")
    print(f"выручка {r:.0%} {bal:.1f} ETH | "+" | ".join(out))
# где деньги: топ раундов, все остатки, 0.5 ETH, oracle
top=sorted(((oracle(ts,0.5,0.8,g_new,L_new)[0],k,len(ts),sum(t['prize'] for t in ts),max(t['tip'] for t in ts)) for k,ts in by_round_all.items()),reverse=True)[:8]
print("топ раундов (0.5 ETH, знаем ставки, 80%):")
for p,k,n,pz,mt in top: print(f"  {k[0]:13s} блок {k[1]} целей {n} приз ${pz:,.0f} макс. ставка соперника {mt:.0f} gwei → ${p:,.0f}")
