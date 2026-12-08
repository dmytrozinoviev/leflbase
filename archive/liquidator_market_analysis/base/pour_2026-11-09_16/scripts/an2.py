import json,collections
W=json.load(open('wtx.json'));ETH=1822;REAL=0.9;GW=1e-9
OURS={'0xb94a2a58','0xfb5149a7','0x4b90e129','0xe4b63443'};LANES={'0x1cd78507','0xedbd00e5','0x3f41272b','0x1c137093','0x16a8bf8c'}
ours=[g for g in W if (g['to'] or '')[:10].lower() in OURS or g['frm'][:10].lower() in LANES]
print('our wins in set',len(ours),round(sum(g['pr'] for g in ours)),[ (g['mk'],round(g['pr']),round(g['tip'])) for g in ours][:10])
def clusters(cls,gap=20):
    L=sorted([g for g in W if g['cls']==cls],key=lambda g:g['ts']);C=[];cur=[]
    for g in L:
        if cur and g['ts']-cur[-1]['ts']>gap: C.append(cur);cur=[]
        cur.append(g)
    if cur: C.append(cur)
    return C
def eth(gas,tip,base): return gas*(tip+base*GW*1e9)*GW  # tip gwei
def single(g,lim):
    bid=g['tip']+1; fr=lim*(bid+2*g['base']/1e9)*GW; cost=g['used']*(bid+g['base']/1e9)*GW*ETH
    return fr,REAL*g['pr']-cost
def sim_singles(C,Btot,k,limf):
    tot=0;wins=0;blocked=0
    for c in C:
        cand=[]
        for g in c:
            fr,net=single(g,limf(g))
            if net>0: cand.append((net,fr))
        cand.sort(reverse=True); lanes=[Btot/k]*k
        for net,fr in cand:
            ok=[i for i in range(k) if lanes[i]>=fr]
            if ok: lanes[ok[0]]=-1;tot+=net;wins+=1
            elif any(Btot/k>=fr for _ in [0]): blocked+=net
    return tot,wins,blocked
def sim_batch(C,B,gpt=300e3,limf=1.3):
    tot=0;wins=0
    for c in C:
        best=(0,0)
        for X in sorted({g['tip']+1 for g in c}):
            S=[g for g in c if g['tip']<X]
            base=max(g['base'] for g in c)/1e9
            fr=len(S)*gpt*limf*(X+2*base)*GW
            if fr>B: break
            net=REAL*sum(g['pr'] for g in S)-len(S)*gpt*(X+base)*GW*ETH
            if net>best[0]: best=(net,len(S))
        tot+=best[0];wins+=best[1]
    return tot,wins
Cl=clusters('left');Ct=clusters('transmit')
print('left clusters',len(Cl),'multi-target',sum(1 for c in Cl if len(c)>1),'| transmit clusters',len(Ct),'multi',sum(1 for c in Ct if len(c)>1))
grid=[0.02,0.05,0.1,0.15,0.2,0.3,0.5,0.75,1.0,1.5,2.0,3.0]
print('\nОСТАТКИ (left) — неделя, $ чистыми')
print('B ETH | пачка(300k/цель,лим×1.3) | одиночки 1 полоса | 2 полосы B/2 | 3 полосы B/3 | 4 полосы B/4')
for B in grid:
    r=[sim_batch(Cl,B)]+[sim_singles(Cl,B,k,lambda g:g['used']*1.2) for k in (1,2,3,4)]
    print(f"{B:5} | "+" | ".join(f"${x[0]:,.0f} ({x[1]})" for x in r))
print('\nTRANSMIT cbETH/AERO (VT2G, лимит 640k) — неделя')
print('B ETH | 1 полоса | 2 полосы B/2 | 3 | 4 || лимит как у победителей (×1.2 used), 1 полоса | 3 полосы')
for B in grid:
    r=[sim_singles(Ct,B,k,lambda g:640e3) for k in (1,2,3,4)]+[sim_singles(Ct,B,k,lambda g:g['used']*1.2) for k in (1,3)]
    print(f"{B:5} | "+" | ".join(f"${x[0]:,.0f} ({x[1]})" for x in r))
