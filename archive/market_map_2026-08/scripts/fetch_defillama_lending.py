#!/usr/bin/env python3
"""
Слой 0 (RAW, дешёвый) многочейновой воронки поиска рынка для движка ликвидаций.

Идея (обсуждение 2026-08-03): вместо того чтобы строить движок под чейн/протокол
"вслепую" (как было с Arbitrum Aave — оказалось, что 96% бонуса съедает SVR), сначала
широко и дёшево ранжируем ВСЕ lending-протоколы на ВСЕХ чейнах по TVL (этот скрипт),
потом отсекаем по структурным фильтрам (RWA/permissioned, soft-liquidation типа
LlamaLend, мёртвые/взломанные, чейны без реалистичной инфры) — и только для того,
что прошло оба фильтра, гоняем ДОРОГУЮ проверку (перепись активных заёмщиков +
детект монополиста/OEV-рекаптура — метод, отработанный в `le-base/research/`).

Источник: публичный DefiLlama API (`https://api.llama.fi/protocols`), НЕ HTML-скрейпинг
страницы https://defillama.com/protocols/lending — тот же набор данных (category=="Lending"),
но структурированный JSON вместо рендеренной таблицы. Проверено на 2026-08-03: 632
протокола в категории Lending (CDP — отдельная категория, на defillama.com/protocols/cdp,
сюда НЕ включаем, т.к. модель ликвидации/риска другая — см. `strategy_expansion` note).

Строит одну строку на КАЖДУЮ пару (протокол, чейн) — то есть "Aave V3 Base" и
"Aave V3 Arbitrum" две разные строки (так же, как страница defillama.com/protocols/lending
считает per-chain TVL, и так же, как мы уже трактовали протоколы в strategy_expansion).
Использует chainTvls, ОТФИЛЬТРОВАННЫЙ по полю chains (у DefiLlama chainTvls содержит
служебные ключи вида "<Chain>-borrowed", "<Chain>-staking" и т.п. — это НЕ отдельные
чейны, а разбивка компонентов TVL, их исключаем).

Запуск: python3 fetch_defillama_lending.py
Вывод: ../data/defillama_lending_raw.json (сырой снимок API, кэш)
       ../LENDING_TVL_RAW_<date>.md (ранжированная таблица, читаемый документ)
"""
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

API = "https://api.llama.fi/protocols"
HERE = os.path.dirname(__file__)
DATA_DIR = os.path.join(HERE, "..", "data")
DOC_DIR = os.path.join(HERE, "..")
RAW_CACHE = os.path.join(DATA_DIR, "defillama_lending_raw.json")


def fetch_all_protocols():
    req = urllib.request.Request(API, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode())


def build_rows(protocols):
    rows = []
    for p in protocols:
        if p.get("category") != "Lending":
            continue
        chains = set(p.get("chains") or [])
        chain_tvls = p.get("chainTvls") or {}
        name = p.get("name") or "?"
        slug = p.get("slug") or ""
        total_tvl = p.get("tvl") or 0
        for chain in chains:
            tvl = chain_tvls.get(chain)
            if tvl is None:
                continue
            rows.append({
                "protocol": name,
                "slug": slug,
                "chain": chain,
                "chain_tvl_usd": tvl,
                "protocol_total_tvl_usd": total_tvl,
                "n_chains": len(chains),
                "url": p.get("url", ""),
                "audits": p.get("audits", ""),
                "listedAt": p.get("listedAt"),
            })
    rows.sort(key=lambda r: -r["chain_tvl_usd"])
    return rows


def fmt_usd(x):
    if x >= 1e9:
        return f"${x/1e9:,.2f}B"
    if x >= 1e6:
        return f"${x/1e6:,.1f}M"
    if x >= 1e3:
        return f"${x/1e3:,.1f}k"
    return f"${x:,.0f}"


def write_doc(rows, protocols_count, snapshot_ts):
    date_str = datetime.fromtimestamp(snapshot_ts, timezone.utc).strftime("%Y-%m-%d")
    out_path = os.path.join(DOC_DIR, f"LENDING_TVL_RAW_{date_str}.md")

    total_tvl = sum(r["chain_tvl_usd"] for r in rows)
    n_protocols = len({r["protocol"] for r in rows})
    n_chains = len({r["chain"] for r in rows})

    by_chain = {}
    for r in rows:
        by_chain[r["chain"]] = by_chain.get(r["chain"], 0) + r["chain_tvl_usd"]
    top_chains = sorted(by_chain.items(), key=lambda x: -x[1])[:25]

    lines = []
    lines.append(f"# Lending — RAW TVL по всем протоколам × чейнам (снимок {date_str})")
    lines.append("")
    lines.append(
        "> **Слой 0 воронки поиска рынка** (обсуждение 2026-08-03, после précheck "
        "`le-base/docs/PRECHECK_BASE_2026-08-03.md`). Идея: не строить движок "
        "\"вслепую\" под один чейн/протокол (как вышло с Arbitrum Aave — 96% "
        "бонуса съедает SVR), а сначала широко и дёшево ранжировать ВСЕ "
        "lending-рынки везде, потом уже фильтровать и только для выживших "
        "гонять дорогую проверку (census заёмщиков + монополист/OEV — метод из "
        "`le-base/research/`)."
    )
    lines.append("")
    lines.append(
        f"**Источник:** публичный DefiLlama API `https://api.llama.fi/protocols`, "
        f"category `\"Lending\"` — тот же набор, что показывает "
        f"https://defillama.com/protocols/lending (НЕ HTML-скрейпинг страницы, "
        f"структурированный JSON). CDP-протоколы (MakerDAO/Sky и т.п.) — "
        f"**отдельная категория DefiLlama, сюда НЕ входят** (другая модель "
        f"ликвидации/риска, см. `strategy_expansion`)."
    )
    lines.append("")
    lines.append(f"**Скрипт:** `scripts/fetch_defillama_lending.py` (реран → обновит эту таблицу). "
                  f"**Сырой кэш:** `data/defillama_lending_raw.json`.")
    lines.append("")
    lines.append(
        "**Это ЕЩЁ НЕ отфильтрованный список.** Здесь нет: (1) отсева "
        "permissioned/RWA, soft-liquidation (LlamaLend-подобные), мёртвых/"
        "взломанных протоколов — это уже делали вручную для Arbitrum/Base в "
        "`strategy_expansion/README.md`, здесь его пока нет системно; (2) census "
        "активных заёмщиков; (3) проверки монополиста/OEV-рекаптура. Это "
        "**сырой вход воронки** — следующий шаг (Слой 1) наложит структурные "
        "фильтры, следующий за ним (Слой 2, дорогой) — census+OEV только для "
        "прошедших."
    )
    lines.append("")
    lines.append("## Сводка")
    lines.append("")
    lines.append(f"- Протоколов в категории Lending (DefiLlama): **{protocols_count}**")
    lines.append(f"- Из них с ненулевым TVL хотя бы на одном чейне: **{n_protocols}**")
    lines.append(f"- Уникальных чейнов с хоть каким-то lending TVL: **{n_chains}**")
    lines.append(f"- Строк протокол×чейн ниже: **{len(rows)}**")
    lines.append(f"- Суммарный TVL (сумма по всем строкам, protocol×chain): **{fmt_usd(total_tvl)}**")
    lines.append("")
    lines.append("## Топ чейнов по суммарному lending TVL")
    lines.append("")
    lines.append("| # | Чейн | Lending TVL (сумма по протоколам) |")
    lines.append("|---|---|---|")
    for i, (chain, tvl) in enumerate(top_chains, 1):
        lines.append(f"| {i} | {chain} | {fmt_usd(tvl)} |")
    lines.append("")
    lines.append("## Полная таблица — протокол × чейн, сортировка по chain TVL desc")
    lines.append("")
    lines.append("| # | Протокол | Чейн | TVL на чейне | TVL протокола всего | # чейнов у протокола |")
    lines.append("|---|---|---|---|---|---|")
    for i, r in enumerate(rows, 1):
        lines.append(
            f"| {i} | {r['protocol']} | {r['chain']} | {fmt_usd(r['chain_tvl_usd'])} | "
            f"{fmt_usd(r['protocol_total_tvl_usd'])} | {r['n_chains']} |"
        )
    lines.append("")

    with open(out_path, "w") as f:
        f.write("\n".join(lines))
    return out_path


def main():
    print("[DEFILLAMA] fetching https://api.llama.fi/protocols ...")
    t0 = time.time()
    protocols = fetch_all_protocols()
    print(f"[DEFILLAMA] {len(protocols)} протоколов всего ({time.time()-t0:.1f}s)")

    lending = [p for p in protocols if p.get("category") == "Lending"]
    print(f"[DEFILLAMA] {len(lending)} в категории Lending")

    snapshot_ts = int(time.time())
    os.makedirs(DATA_DIR, exist_ok=True)
    json.dump({"snapshot_ts": snapshot_ts, "protocols": lending}, open(RAW_CACHE, "w"))
    print(f"[write] {os.path.abspath(RAW_CACHE)}")

    rows = build_rows(lending)
    print(f"[DEFILLAMA] {len(rows)} строк protocol×chain (ненулевой TVL)")

    out_path = write_doc(rows, len(lending), snapshot_ts)
    print(f"[write] {os.path.abspath(out_path)}")


if __name__ == "__main__":
    main()
