"""Разбор VT (vt_probe.py): где легла validity tx B относительно триггера A.

dblk = блок B − блок A: 0 и idx_b > idx_a → условие пересчитано ВНУТРИ блока (тот же блок, что триггер);
1 → проверка на старте сборки следующего блока; ≥2 → опрос пула; B раньше A → условие проигнорировано (аномалия).
"""
import collections
import json
import sys


def main(path):
    rows = [json.loads(l) for l in open(path) if l.strip()]
    ev = collections.Counter(r["ev"] for r in rows)
    tr = [r for r in rows if r["ev"] == "trial"]
    out = [f"VT validity tx после Denim: попыток {len(tr)}; события {dict(ev)}"]
    for r in rows:
        if r["ev"] in ("slot_check", "abort", "fmt_switch"):
            out.append(f"  {r['ev']}: {json.dumps({k: v for k, v in r.items() if k not in ('t', 'ev')})[:300]}")
    errs = [r for r in rows if r["ev"] in ("vt_error", "a_error", "trial_exc")]
    for r in errs[:5]:
        out.append(f"  {r['ev']} #{r.get('i')} {r.get('v', '')}: {json.dumps(r.get('err'))[:200]}")
    by = collections.defaultdict(list)
    for r in tr:
        by[r["v"]].append(r)
    for v in ("st_hi", "st_lo", "nc_hi", "ctl"):
        rs = by.get(v)
        if not rs:
            continue
        c = collections.Counter()
        for r in rs:
            if "blk_b" not in r:
                c["B не легла"] += 1
            elif v == "ctl":
                c["легла"] += 1
            elif "blk_a" not in r:
                c["A не легла"] += 1
            elif r["dblk"] < 0 or (r["dblk"] == 0 and r["idx_b"] < r["idx_a"]):
                c["⚠️ B РАНЬШЕ A"] += 1
            elif r["dblk"] == 0:
                c["тот же блок (за A)"] += 1
            else:
                c[f"+{r['dblk']} блок"] += 1
        gaps = [r["idx_b"] - r["idx_a"] for r in rs if r.get("dblk") == 0 and r["idx_b"] > r["idx_a"]]
        lat = sorted(r["lat_b_ms"] for r in rs if r.get("lat_b_ms") is not None)
        line = f"{v}: n={len(rs)} " + ", ".join(f"{k} {n}" for k, n in c.most_common())
        if gaps:
            line += f"; idx B−A в том же блоке {sorted(gaps)}"
        if lat:
            line += f"; t(блок B)−отправка p50={lat[len(lat) // 2]} мс"
        out.append(line)
    same = sum(1 for r in tr if r["v"] != "ctl" and r.get("dblk") == 0 and r["idx_b"] > r["idx_a"])
    base = sum(1 for r in tr if r["v"] != "ctl" and "dblk" in r)
    if base:
        out.append(f"ИТОГ: тот же блок за триггером {same}/{base} "
                   + ("→ ✅ условие пересчитывается внутри блока" if same * 2 > base else
                      "→ ❌ внутри блока НЕ пересчитывается (смотри +1/+2)"))
    print("\n".join(out))


if __name__ == "__main__":
    main(sys.argv[1])
