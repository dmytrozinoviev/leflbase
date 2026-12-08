#!/usr/bin/env python3
"""Разбор PR1303-R: probe.jsonl → отчёт (что взял бы код 7aee575e из сегодняшнего пролива)."""
import json
import sys
from collections import defaultdict

BR9_CLS = {
    "unreachable_atlas": "Atlas: ликвидировал в своей tx разлока — недостижимо",
    "same_block": "стала ликвидируемой внутри блока (бэкран transmit/иное) → ветка FT",
    "would_take": "взяли бы: наш блок РАНЬШЕ победителя",
    "race_same_block": "гонка в блоке победителя (исполнение прошло бы)",
    "lost_late": "опоздали (наш блок позже)",
    "sim_revert": "исполнение ревертит", "sim_skip": "исполнение — MorphoSkipped",
    "engine_reject": "движок не стал бы стрелять", "outside": "вне периметра залогов", "dust": "пыль < $1",
    "rpc_fail": "сбой RPC (не вердикт)", "error": "ошибка разбора",
}


def money(x):
    return f"${(x or 0):,.0f}"


def main() -> None:
    rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
    meta = next((r for r in rows if r.get("k") == "meta"), {})
    ev = [r for r in rows if r.get("k") == "ev"]
    mo = [r for r in ev if r.get("proto") == "morpho"]
    mw = [r for r in ev if r.get("proto") == "moonwell"]
    print(f"PR1303-R — пролив с 00:00 UTC, блоки {meta.get('from')}…{meta.get('to')}; "
          f"transmit-выстрел: {meta.get('transmit_assets')} (прогрев HF<{meta.get('warm_hf')}); "
          f"SF раз в {meta.get('standing_sec')} с")
    tot = sum(r.get("prem_usd") or 0 for r in mo)
    print(f"\nA. Morpho: {len(mo)} ликвидаций, премия {money(tot)}")
    by = defaultdict(lambda: [0, 0.0])
    for r in mo:
        by[r.get("cls")][0] += 1
        by[r.get("cls")][1] += r.get("prem_usd") or 0
    for c, (n, p) in sorted(by.items(), key=lambda x: -x[1][1]):
        print(f"  {n:>4}  {money(p):>9}  {c:<18} {BR9_CLS.get(c, '')}")

    sb = [r for r in mo if r.get("cls") == "same_block"]
    if sb:
        print(f"\n  FT (новый код) по {len(sb)} событиям «внутри блока», премия {money(sum(r.get('prem_usd') or 0 for r in sb))}:")
        byf = defaultdict(lambda: [0, 0.0, 0.0])
        for r in sb:
            k = (r.get("ft") or "?").split(":")[0]
            tag = (f"[{r.get('ft_kind', '-')}] " if r.get("ft_kind") else "") + ("покрыт+прогрет" if r.get("ft_covered") and r.get("ft_warm") else
                   "покрыт, не прогрет" if r.get("ft_covered") else
                   f"актив {r.get('ft_asset')} не в transmit" if r.get("ft_asset") else "")
            byf[(k, tag)][0] += 0
            byf[(k, tag)][0] += 1
            byf[(k, tag)][1] += r.get("prem_usd") or 0
            byf[(k, tag)][2] += r.get("ft_sim_usd") or 0
        for (k, tag), (n, p, s) in sorted(byf.items(), key=lambda x: -x[1][1]):
            print(f"  {n:>4}  премия {money(p):>9}  наша симуляция {money(s):>9}  {k:<32} {tag}")
        take = [r for r in sb if r.get("ft") == "would_take_if_first"]
        ok = [r for r in take if r.get("ft_covered") and r.get("ft_warm")]
        print(f"  ⇒ код 7aee575e стрелял бы и исполнение прошло бы: {len(ok)} событий, "
              f"наша прибыль {money(sum(r.get('ft_sim_usd') or 0 for r in ok))} "
              f"(премия {money(sum(r.get('prem_usd') or 0 for r in ok))}) — ЕСЛИ встаём сразу за transmit раньше бэкранера")
        gaps = sorted(r.get("ft_gap_idx") for r in take if r.get("ft_gap_idx") is not None)
        if gaps:
            print(f"  зазор idx победителя от transmit (сколько tx между): p50={gaps[len(gaps) // 2]} "
                  f"min={gaps[0]} max={gaps[-1]}")
        rest = [r for r in take if not (r.get("ft_covered") and r.get("ft_warm"))]
        if rest:
            print(f"  исполнимо, но код не стреляет: {len(rest)} событий, {money(sum(r.get('ft_sim_usd') or 0 for r in rest))} "
                  f"(активы {sorted({r.get('ft_asset') for r in rest})}; не прогрет: "
                  f"{sum(1 for r in rest if r.get('ft_covered') and not r.get('ft_warm'))})")

    top = sorted([r for r in mo if r.get("cls") not in ("unreachable_atlas", "outside", "dust")],
                 key=lambda r: -(r.get("prem_usd") or 0))[:12]
    if top:
        print("\n  крупнейшие достижимые/спорные:")
        for r in top:
            print(f"   N={r['bn']} idx={r.get('idx')} {r.get('pair', '?'):<14} премия {money(r.get('prem_usd')):>8} "
                  f"{r.get('cls'):<16} ft={r.get('ft', '-')} sim={money(r.get('ft_sim_usd') or r.get('sim_usd'))} "
                  f"{r.get('ft_asset') or ''} gap={r.get('ft_gap_idx', '-')} hf_pre={r.get('ft_hf_pre') and round(r['ft_hf_pre'], 4)} "
                  f"tx={r.get('tx', '')[:12]}")

    print(f"\nB. Moonwell: {len(mw)} ликвидаций, премия {money(sum(r.get('prem_usd') or 0 for r in mw))}")
    bym = defaultdict(lambda: [0, 0.0])
    for r in mw:
        bym[r.get("cls")][0] += 1
        bym[r.get("cls")][1] += r.get("prem_usd") or 0
    names = {"mw_sf_would_arm": "SF армит (стояла ≥ 30 с, приз ≥ $5)",
             "mw_inblock": "стала ликвидируемой внутри блока (путь раунда OCR2, не SF)",
             "mw_standing_short": "переход < 30 с до победителя (реактивный путь, как было)",
             "mw_standing_dust": "пыль",
             "mw_standing_cash_limited": "стояла, но кэш рынка залога ≈ 0 — redeem невозможен, наша схема не берёт", "mw_standing_no_candidate": "стояла, но отбор не выбрал (пара/исключение)"}
    for c, (n, p) in sorted(bym.items(), key=lambda x: -x[1][1]):
        print(f"  {n:>4}  {money(p):>9}  {c:<26} {names.get(c, '')}")
    for r in sorted([r for r in mw if r.get("cls") in ("mw_sf_would_arm", "mw_standing_cash_limited")
                     or (r.get("prem_usd") or 0) >= 50], key=lambda r: -(r.get("prem_usd") or 0)):
        print(f"   N={r['bn']} {r.get('pair')} премия {money(r.get('prem_usd'))} стояла {r.get('window')} бл "
              f"(~{(r.get('window') or 0) * 2 // 60} мин) наша пара {r.get('our_pair')} gross {money(r.get('our_gross'))} "
              f"limit={r.get('our_limit')} маршрут v5={r.get('route_in_table')} {r.get('cls')} tx={r['tx'][:12]}")


if __name__ == "__main__":
    main()
