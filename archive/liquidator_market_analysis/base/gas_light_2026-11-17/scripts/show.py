import json,sys
SIG={"0xd8eabcb8":"Morpho.liquidate","0xe0232b42":"Morpho.flashLoan","0x31f57072":"onMorphoLiquidate","0x31f5707f":"?","0x128acb08":"UniV3.swap","0xa9059cbb":"transfer","0x23b872dd":"transferFrom","0x095ea7b3":"approve","0x70a08231":"balanceOf","0xfeaf968c":"latestRoundData","0xa035b1fe":"price()","0x151e3bd0":"accrueInterest?","0x93c52062":"position","0x5c60e39a":"market","0x1e8ea1ca":"?"}
def walk(n,d=0,maxd=4):
    g=int(n.get("gasUsed","0x0"),16); sel=(n.get("input") or "")[:10]
    if g>=4000 or d<2:
        print("  "*d+f"{n['type']:<12}{n.get('to','')[:10]} {SIG.get(sel,sel)} gas={g}"+(" ERR" if n.get("error") else ""))
    if d<maxd:
        for c in n.get("calls",[]) or []: walk(c,d+1,maxd)
t=json.load(open(sys.argv[1])); walk(t,0,int(sys.argv[2]) if len(sys.argv)>2 else 4)
