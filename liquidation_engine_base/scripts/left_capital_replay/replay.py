import json,collections
rows=json.load(open("na_rows.json")); ETH=1900.0
by_blk=collections.defaultdict(list)
for r in rows: by_blk[r["blk"]].append(r)
def g_new(n): return 400e3+70e3*(n-1)                       # факт форка, 1 нога Aero
def L_new(n): return 0.8*(500e3+60e3*n)+1.3*220e3           # лимит движка после GL3/RRT
def g_old(n): return 900e3+60e3*(n-1)                       # наши взятые пачки 01–08.11 (0.8–1.9M)
def L_old(n): return g_old(n)/0.47                          # used/limit 0.32–0.62
def room(bal,L): return 0.9*bal*1e9/L                        # макс. ставка gwei под резерв
def oracle(ts,bal,r,g,L):
    best=(0,0,[])
    tips=sorted({t["tip"] for t in ts})
    for tw in [0.0]+tips:
        T=tw+0.01
        el=sorted([t for t in ts if t["tip"]<T],key=lambda t:-t["prize"])
        for k in range(1,len(el)+1):
            if T>room(bal,L(k)): break
            pr=r*sum(t["prize"] for t in el[:k])-T*1e-9*g(k)*ETH
            if pr>best[0]: best=(pr,T,el[:k])
    return best
def policy(ts,bal,r,g,L,pct,chunk=8):
    top=sorted(ts,key=lambda t:-t["prize"])[:chunk]; k=len(top)
    T=min(pct*r*sum(t["prize"] for t in top)/ETH*1e9/g(k), room(bal,L(k)))
    T=T if T>=0.1 else 0
    won=[t for t in top if t["tip"]<T]
    if not won: return (0,T,[])
    return (r*sum(t["prize"] for t in won)-T*1e-9*g(len(won))*ETH,T,won)
def run(name,fn,**kw):
    tot=collections.Counter(); wins=collections.Counter(); prz=collections.Counter()
    for blk,ts in by_blk.items():
        cb="cbETH" if ts[0]["mk"].startswith("cbETH") else "atlas-mk"
        p,T,w=fn(ts,**kw)
        if p>0: tot[cb]+=p; wins[cb]+=len(w); prz[cb]+=sum(t["prize"] for t in w)
    return tot,wins,prz
print("пул вне Atlas: целей",len(rows),"приз $%.0f"%sum(r["prize"] for r in rows),
      "| cbETH $%.0f"%sum(r["prize"] for r in rows if r["mk"].startswith("cbETH")))
for r in (0.8,0.6):
  print(f"\n== выручка {r:.0%} приза ==")
  for bal in (0.2,0.5,1.0):
    for lab,kw in [("знаем ставки, газ НОВЫЙ",dict(fn=oracle,g=g_new,L=L_new)),
                   ("знаем ставки, газ СТАРЫЙ",dict(fn=oracle,g=g_old,L=L_old)),
                   ("правило 35%, газ новый",dict(fn=policy,g=g_new,L=L_new,pct=0.35)),
                   ("правило 50%, газ новый",dict(fn=policy,g=g_new,L=L_new,pct=0.50))]:
        fn=kw.pop("fn"); t,w,p=run(lab,fn,bal=bal,r=r,**kw)
        print(f" {bal:.1f} ETH  {lab:26s} прибыль: без cbETH ${t['atlas-mk']:>7,.0f} ({w['atlas-mk']:>3} целей)  cbETH ${t['cbETH']:>6,.0f} ({w['cbETH']:>3})")
