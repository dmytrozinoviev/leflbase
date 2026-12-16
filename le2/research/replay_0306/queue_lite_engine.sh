#!/bin/bash
# 16.12: проверка Lite V3 «размер от ядра + прибыль копится» на реплее пролива (решение владельца: откатов должно быть 0).
# Ждёт конца калибровки G18 (le2_g18cal), откладывает её result.json, подменяет файлы из staging, собирает контракт,
# гоняет тесты и реплей N=30 (лимит ×3 — как калибровка, чтобы сравнивать только размер/контракт), сравнивает с калибровкой.
cd ~/research/le2_fork || exit 1
until [ -f ~/research/runs/le2_g18cal_20261216_1214/DONE ]; do sleep 30; done
cp research/replay_0306/result.json research/replay_0306/prev/result_g18cal_20261216.json || exit 1
STG=~/research/le2_stage_20261216
for f in $(cd $STG && find . -type f | sed 's|^\./||'); do cp "$STG/$f" "$f" || exit 1; done
(cd contracts && ~/.foundry/bin/forge build > /dev/null && ~/.foundry/bin/forge test --no-match-path "*fork*" 2>&1 | tail -1) || exit 1
.venv/bin/python -m pytest -q tests/ 2>&1 | tail -1
GASM=${GASM:-3} DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_lite_engine.log 2>&1; rc=$?
echo "Lite V3 размер от ядра: реплей N=30, лимит ×${GASM:-3} (rc=$rc): $(grep ИТОГ research/replay_0306/run_lite_engine.log)"
python3 - <<PY
import json
new = {r["tx"]: r for r in json.load(open("research/replay_0306/result.json"))["rows"]}
old = {r["tx"]: r for r in json.load(open("research/replay_0306/prev/result_g18cal_20261216.json"))["rows"]}
rev = [r for r in new.values() if r.get("what") == "ОТКАТ"]
print(f"ОТКАТОВ: {len(rev)} (критерий владельца: 0)")
for r in rev:
    print("  откат", r["tx"][:10], (r.get("why") or "")[:200])
took_old = sum(1 for r in old.values() if r.get("what") == "взяли")
took_new = sum(1 for r in new.values() if r.get("what") == "взяли")
print(f"взяли: было {took_old}, стало {took_new}; ошибок стенда {sum(1 for r in new.values() if r.get('skip') == 'ошибка')}")
dg = []
for h, r in new.items():
    o = old.get(h, {})
    if r.get("what") == "взяли" and o.get("what") == "взяли":
        dg.append(o["gas"] - r["gas"])
        print(h[:10], "газ", o["gas"], "→", r["gas"], f"({o['gas'] - r['gas']:+d})", "net", o.get("net_eth"), "→", r.get("net_eth"))
    elif r.get("what") != o.get("what"):
        print(h[:10], "ИСХОД ИЗМЕНИЛСЯ:", o.get("what") or o.get("skip"), "→", r.get("what") or r.get("skip"), (r.get("why") or "")[:120])
if dg:
    dg.sort()
    print(f"экономия газа на выстрел: p50 {dg[len(dg) // 2]}, min {dg[0]}, max {dg[-1]} (n={len(dg)})")
PY
exit $rc
