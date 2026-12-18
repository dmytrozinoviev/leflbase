#!/bin/bash
# 18.12: реплей ×1 с новой моделью газа ноги (dex/router.py: a + cross·[тики ≥ 1] + b·тики, × gas_k пула из
# pools.json; калибровка GasHop, research/gas_hop/fit3.py) против базы — тот же код на HEAD (le2_gas18base), подряд,
# на одном узле. Регрессия: откатов 0, limit_ok, сколько целей и ETH потеряли от запаса газа.
# Только на сервере (pylnist):  bash ~/research/bin/run_probe.sh le2_replay_gas18 bash ~/research/le2_gas18/research/replay_0306/queue_gas18.sh
set -u
run() {  # $1 — каталог
  cd ~/research/$1 || exit 1
  (cd contracts && ~/.foundry/bin/forge build > /dev/null) || exit 1
  GASM=1 DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_gas18.log 2>&1
  echo "$1 rc=$?: $(grep ИТОГ research/replay_0306/run_gas18.log)"
}
run le2_gas18
run le2_gas18base
python3 - <<'PY'
import json, os
H = os.path.expanduser("~/research")
new = json.load(open(f"{H}/le2_gas18/research/replay_0306/result.json"))["rows"]
old = {r["tx"]: r for r in json.load(open(f"{H}/le2_gas18base/research/replay_0306/result.json"))["rows"]}
def s(rows):
    took = [r for r in rows if r.get("what") == "взяли"]
    rev = [r for r in rows if r.get("what") == "ОТКАТ"]
    rat = sorted(r["gas"] / r["gas_exp"] for r in took if r.get("gas") and r.get("gas_exp"))
    return (f"взяли {len(took)}, ОТКАТОВ {len(rev)}, впереди {sum(1 for r in took if r.get('ahead'))}, "
            f"net {sum(float(r.get('net_eth') or 0) for r in took):.3f} ETH, limit_ok ложно "
            f"{sum(1 for r in took + rev if r.get('limit_ok') is False)}, газ÷модель "
            + (f"{rat[0]:.2f}/{rat[len(rat) // 2]:.2f}/{rat[-1]:.2f}" if rat else "—"))
print("НОВАЯ модель:", s(new))
print("БАЗА (HEAD): ", s(list(old.values())))
diff = [(r["tx"][:10], (old.get(r["tx"]) or {}).get("what"), r.get("what"), r.get("why")) for r in new
        if (old.get(r["tx"]) or {}).get("what") != r.get("what")]
print("исход изменился:", diff or "нет")
PY
