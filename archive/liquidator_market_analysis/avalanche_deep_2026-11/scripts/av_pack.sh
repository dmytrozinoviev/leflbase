#!/usr/bin/env bash
# AV (08.11.2026): Avalanche Benqi + Aave V3 — полная картина из цепи. Hetzner pylnist, ~/research/av, раннер run_probe.sh + TG.
# Строго последовательно (api.avax.network банит IP при параллельной нагрузке; Tenderly — 429).
# Ключевые RPC le-base не используются; drpc/publicnode/1rpc (общие с пробами ETH/BSC) — не для тяжёлых выборок.
#
#   0  ждём DONE AV-R (перепись RPC) → chains_av.json, AV_NODES
#   1  AV3a  лидеры: зрячие или спрей (лидеры из скана 09.10, окно 90 сут до сегодня)       ≈ 30–60 мин
#   2  AV0   ms_scan 90 сут → ms_bonus → a0_breakdown                                      ≈ 1–2 ч
#   3  AV1   a1_census + a1b_oracles (оракулы/SVR/режим Benqi, каденция 24 ч)               ≈ 20 мин
#   4  AV3b  лидеры по свежему скану (кэш transmit/форвардеров переиспользуется)            ≈ 20 мин
#   5  AV2   a3_trigger: класс каждого события ≥ $100 (тот же блок / N+1 / …)               ≈ 1–2 ч
#   6  AV5   a4_book: книга Aave+Benqi и кривая удара (заёмщики заново, без старого кэша)   ≈ 30 мин
#   7  AV5b  a5_exit: выход из залога (KyberSwap)                                            ≈ 5 мин
set -u
AV=$HOME/research/av
MS=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
OUT=$AV/out
mkdir -p "$OUT"
export PYTHONPATH=$MS:$MS/hyperevm

until ls "$HOME"/research/runs/av_r_rpc_*/DONE >/dev/null 2>&1 && [ -s "$AV/chains_av.json" ]; do sleep 60; done
# START=av0 — продолжить после AV3a (перезапуск 08.11 11:10: ждём DONE идущего av3a, AV_NODES задан снаружи)
START=${START:-av3a}
if [ "$START" = av0 ]; then
  until ls "$HOME"/research/runs/av3a_bots_*/DONE >/dev/null 2>&1; do sleep 60; done
fi
# узлы вызовов: живые, архив 20M, без общих с ETH/BSC; по задержке, до 5 (или AV_NODES снаружи)
[ -n "${AV_NODES:-}" ] || AV_NODES=$($PY - <<EOF
import json
n=json.load(open("$AV/chains_av.json"))["43114"]["nodes"]
n=[x for x in n if x.get("hist")]
n.sort(key=lambda x: x.get("lat_ms", 9e9))
u=[x["url"] for x in n][:5]
t="https://avalanche-mainnet.gateway.tenderly.co"
if t not in u: u.append(t)
print(",".join(u))
EOF
)
export AV_NODES
echo "$(date -u +%FT%TZ) AV_NODES=$AV_NODES" >> "$AV/pack.log"

export PROBE_CWD=$AV
[ "$START" = av3a ] && bash $MS/run_probe.sh av3a_bots $PY av3_bots.py --events $MS/out/43114.json.gz --days 90 --top 10 \
     --cache $AV/av3_cache.json.gz --out @DIR@/av3.json

export PROBE_CWD=$MS
bash $MS/run_probe.sh av0_scan $PY ms_scan.py --chains $AV/chains_av.json --out $OUT --days 90 --parallel 1 --only 43114 --nodes "$AV_NODES" || exit 1
bash $MS/run_probe.sh av0b_bonus $PY ms_bonus.py --chains $AV/chains_av.json --out $OUT --only 43114 || exit 1

export PROBE_CWD=$MS/avalanche
bash $MS/run_probe.sh av0c_a0 $PY a0_breakdown.py --events $OUT/43114.json.gz --bonus $OUT/bonus.json --out $AV/a0.json
bash $MS/run_probe.sh av1_census $PY a1_census.py --chains $AV/chains_av.json --events $OUT/43114.json.gz --a0 $AV/a0.json \
     --out $AV/a1_census.json
bash $MS/run_probe.sh av1b_oracles $PY a1b_oracles.py --chains $AV/chains_av.json --a1 $AV/a1_census.json --hours 24 \
     --out $AV/a1b_oracles.json

export PROBE_CWD=$AV
bash $MS/run_probe.sh av3b_bots $PY av3_bots.py --events $OUT/43114.json.gz --days 90 --top 12 \
     --cache $AV/av3_cache.json.gz --out @DIR@/av3.json

# фиды для a3: старые фазы + текущие агрегаторы (AV3 кэш)
$PY - <<EOF
import json, gzip
f = json.load(open("$MS/avalanche/a3_feeds.json"))
try:
    ag = json.load(gzip.open("$AV/av3_cache.json.gz", "rt")).get("aggs", {})
    for k, v in ag.items():
        f[k] = list(dict.fromkeys(f.get(k, []) + v))
except Exception as e:
    print("aggs", e)
json.dump(f, open("$AV/av_feeds.json", "w"), indent=1)
EOF

export PROBE_CWD=$MS/avalanche
bash $MS/run_probe.sh av2_trigger $PY a3_trigger.py --chains $AV/chains_av.json --events $OUT/43114.json.gz --bonus $OUT/bonus.json \
     --feeds $AV/av_feeds.json --upd-cache $AV/av2_upd.json.gz --out @DIR@/a3_trigger.json.gz --min 100 --threads 1 --gap 1.5
bash $MS/run_probe.sh av5_book $PY a4_book.py --chains $AV/chains_av.json --a1 $AV/a1_census.json --users-cache $AV/av5_users.json \
     --out @DIR@/a4_book.json.gz --gap 0.7
bash $MS/run_probe.sh av5b_exit $PY a5_exit.py --a1 $AV/a1_census.json --events $OUT/43114.json.gz --out $AV/a5_exit.json
echo "$(date -u +%FT%TZ) pack done" >> "$AV/pack.log"
