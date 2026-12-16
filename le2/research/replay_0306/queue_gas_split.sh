#!/bin/bash
# 16.12, вопрос (в) ревью Lite V3: газ «размер в контракте» (старая 94066ff против текущей) на форке векторов пролива.
# Первый прогон 16.12 15:04 (с вариантом «прибыль на контракте», удалён): перевод прибыли 28.1k, размер 11.4k.
cd ~/research/le2_fork/contracts || exit 1
for U in https://base-rpc.publicnode.com https://mainnet.base.org; do
  FOUNDRY_PROFILE=fork FORK_URL=$U FORK_VECTORS=../research/pour_0306_s2/data/vectors.json \
    ~/.foundry/bin/forge test --match-test test_fork_gas_split --isolate -vv > ../research/replay_0306/gas_split.log 2>&1 && break
done
grep "split v" ../research/replay_0306/gas_split.log
python3 - <<PY
import re
rows=[tuple(map(int, m.groups())) for m in re.finditer(r"ok (\d)(\d) old (\d+) new (\d+)", open("../research/replay_0306/gas_split.log").read())]
ok=[r for r in rows if r[0]==r[1]==1]
if ok:
    a=sorted(r[2]-r[3] for r in ok)
    print(f"векторов {len(rows)}, обе ok {len(ok)}; размер в контракте (old−new): p50 {a[len(a)//2]}, min {a[0]}, max {a[-1]}")
PY
