import sys,json; sys.path.insert(0,'.')
import rpc as R
CODE=json.load(open(__import__("os").path.join(__import__("os").path.dirname(__file__),"out/Q.sol/Q.json")))["deployedBytecode"]["object"]
QA="0x5151515151515151515151515151515151515151"
def w(h): h=h[2:]; return [int(h[i:i+64],16) for i in range(0,len(h),64)]
def s256(x): return x-(1<<256) if x>=1<<255 else x
_t={}
def tokens(pool):
    if pool not in _t:
        _t[pool]=("0x"+R.rpc("eth_call",[{"to":pool,"data":"0x0dfe1681"},"latest"])[-40:],"0x"+R.rpc("eth_call",[{"to":pool,"data":"0xd21220a7"},"latest"])[-40:])
    return _t[pool]
def quote(pool,tin,amt,blk):
    """exact-in amt of tin into pool; returns amount out (positive)"""
    if amt<=0: return 0
    t0,t1=tokens(pool); zf1 = tin.lower()==t0.lower()
    d="0x"+"a1d48336"  # placeholder replaced below
    from_sel=__import__("hashlib")
    data=SEL+pool[2:].rjust(64,"0")+("1" if zf1 else "0").rjust(64,"0")+hex(amt)[2:].rjust(64,"0")
    r=R.rpc("eth_call",[{"to":QA,"data":data},hex(blk),{QA:{"code":CODE}}])
    a0,a1=[s256(x) for x in w(r)]
    return -(a1 if zf1 else a0)
import subprocess
SEL=subprocess.check_output(["cast","sig","q(address,bool,int256)"]).decode().strip()
