import json,re,gzip,statistics as st,collections
E=json.load(open('events.json'));B=json.load(open('blocks.json'))
TR={'cbETH','AERO','weETH','wstETH'}
# winner tx per event
G={}
miss=0
for e in E:
    if e['pr']<3: continue
    b=B[str(e['blk'])]; bp=e['b'][2:].lower()
    t=[x for x in b['liq'] if any(bb.startswith(bp) for bb in x['borrowers'])]
    if not t: miss+=1; continue
    t=t[0]; k=t['h']
    g=G.setdefault(k,dict(h=k,blk=e['blk'],ts=b['ts'],base=b['base'],tip=(t['eff']-b['base'])/1e9,used=t['used'],lim=t['gas'],frm=t['frm'],to=t['to'],idx=t['idx'],pr=0,n=0,mk=e['mk'],cls='transmit' if e['mk'].split('/')[0] in TR else 'left',ntx=b['ntx']))
    g['pr']+=e['pr'];g['n']+=1
print('unmatched',miss,'winner txs',len(G))
json.dump(list(G.values()),open('wtx.json','w'))
ETH=1822
for c in ('left','transmit'):
    L=[g for g in G.values() if g['cls']==c]
    tips=[g['tip'] for g in L]; 
    print(c,len(L),'prem $%d'%sum(g['pr'] for g in L),'tip med %.0f p25 %.0f p75 %.0f max %.0f'%(st.median(tips),*st.quantiles(tips,n=4)[::2],max(tips)),
      'used med %dk'%(st.median([g['used'] for g in L])/1e3),'n/tx med',st.median([g['n'] for g in L]),
      'gas $%d'%sum(g['used']*(g['tip']*1e9+g['base'])/1e18*ETH for g in L))
# who wins
for c in ('left','transmit'):
    cc=collections.Counter(); 
    for g in G.values():
        if g['cls']==c: cc[g['to'][:10]]+=g['pr']
    print(c,[(k,round(v)) for k,v in cc.most_common(8)])
gs=[]
for l in gzip.open('raw_01_08.log.gz','rt'):
    m=re.search(r"vt plan .*цели=(\d+) .*gas=(\d+)",l)
    if m and int(m.group(1))>0 and int(m.group(2))>0: gs.append(int(m.group(2))/int(m.group(1)))
print('our gas/target med %dk p25 %dk p75 %dk'%(st.median(gs)/1e3,st.quantiles(gs,n=4)[0]/1e3,st.quantiles(gs,n=4)[2]/1e3))
