"""Реальный HF заёмщиков Morpho Blue (Base) по цепи — сверка с книгой движка и «насколько близко к ликвидации».
usage: morpho_hf_onchain.py [--market <id>] [--rpc <url>] [--block <n>] <borrower> [borrower ...]
По умолчанию рынок cbBTC/USDC (0x9103c3b4…), RPC publicnode, блок latest. Нужен `cast` (Foundry).
HF = collateral × oracle.price() / 1e36 × LLTV / долг; долг — по долям без начисления процентов с lastUpdate
(занижен на доли bps). p_liq — цена залога, при которой HF = 1 (при стабильном долге), приз — долг × (LIF − 1).
Повод — 30.10: фантомные «Наш раунд» tBTC (книга HF 0.996, цепь 1.009) и кластер $430k у HF 1.001–1.006 после фикса SIB."""
import argparse
import subprocess

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
CBBTC_USDC = "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"

ap = argparse.ArgumentParser()
ap.add_argument("--market", default=CBBTC_USDC)
ap.add_argument("--rpc", default="https://base-rpc.publicnode.com")
ap.add_argument("--block", default="latest")
ap.add_argument("borrowers", nargs="+")
a = ap.parse_args()


def call(to: str, sig: str, *args: str) -> list:
    out = subprocess.run(["cast", "call", "--rpc-url", a.rpc, "--block", a.block, to, sig, *args],
                         capture_output=True, text=True, check=True).stdout
    vals = [x.split()[0] for x in out.splitlines() if x.strip()]
    return [int(v) if v.isdigit() else v for v in vals]


def dec(token: str) -> int:
    return call(token, "decimals()(uint8)")[0]


loan, coll, oracle, _irm, lltv = call(MORPHO, "idToMarketParams(bytes32)(address,address,address,address,uint256)", a.market)
_tsa, _tss, tba, tbs, _lu, _fee = call(MORPHO, "market(bytes32)(uint128,uint128,uint128,uint128,uint128,uint128)", a.market)
price = call(oracle, "price()(uint256)")[0]
d_loan, d_coll = dec(loan), dec(coll)
p_coll = price / 1e36 * 10 ** d_coll / 10 ** d_loan          # цена залога в единицах долга
lif = min(1.15, 1 / (0.3 * lltv / 1e18 + 0.7))
print(f"market {a.market[:12]} oracle={oracle} block={a.block} price={p_coll:,.4f} "
      f"lltv={lltv / 1e18} LIF={lif:.4f}")

rows = []
for b in a.borrowers:
    _ss, bshares, collateral = call(MORPHO, "position(bytes32,address)(uint256,uint128,uint128)", a.market, b)
    debt = bshares * (tba + 1) / (tbs + 10 ** 6)
    if not debt:
        rows.append((float("inf"), b, 0.0, collateral / 10 ** d_coll))
        continue
    rows.append((collateral * price / 1e36 * lltv / 1e18 / debt, b, debt / 10 ** d_loan, collateral / 10 ** d_coll))

tot_debt = tot_prize = 0.0
for hf, b, debt, col in sorted(rows):
    if hf == float("inf"):
        print(f"{b} долга нет (залог {col:.6f})")
        continue
    prize = debt * (lif - 1)
    flag = "  ⚠️ ПОД ВОДОЙ" if hf < 1 else ""
    print(f"{b} HF={hf:.4f} долг={debt:,.0f} залог={col:.6f} p_liq≈{p_coll / hf:,.2f} приз≈{prize:,.0f}{flag}")
    tot_debt += debt
    tot_prize += prize
print(f"итого долг={tot_debt:,.0f} приз≈{tot_prize:,.0f}")
