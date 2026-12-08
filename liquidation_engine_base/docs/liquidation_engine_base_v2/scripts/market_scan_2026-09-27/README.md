# Ончейн-скан рынка ликвидаций Base (ревью 2026-09-27)

Скрипты, которыми собраны данные для `docs/2026-09-27_LE_BASE_FULL_REVIEW.md` §2.

## Запуск (из `liquidation_engine_base/`, его venv)

```bash
export U=$(grep "^RPC_INFURA=" .env | cut -d= -f2- | tr -d '"')   # нужен RPC с историческим getLogs
D=../liquidation_engine_base_v2/scripts/market_scan_2026-09-27

venv/bin/python $D/scan.py 30 $D/liq30d.json   # 1) события ликвидаций за N суток (окна по 8 000 блоков)
venv/bin/python $D/enrich.py                    # 2) tx.to/тип + маркеты Morpho + underlying Moonwell + токены → enrich.json
python3 $D/report.py                            # 3) таблицы: протокол × Atlas, топ пар, ликвидаторы, премия по дням
```

- **`scan.py`** — топики `LiquidationCall` (Aave), `LiquidateBorrow` (Moonwell / Compound v2), `AbsorbDebt` (Comet), `Liquidate` (Morpho, Euler).
- **`enrich.py`** — 8 параллельных одиночных запросов: Infura душит батчи.
- **`report.py`** — Atlas = `tx.to == 0x583dcfef…` или селектор `0x4317ca01`. Премия грубая: Morpho `repaid × (LIF−1)`, Aave 6%, Moonwell 8%, Comet 5%. Цены захардкожены в словаре `P` на 27.09 — **обновить перед запуском**.

Бесплатные dRPC / Tenderly / publicnode / base.org историю режут (1–2k блоков или «archive требует токен»).

## Прод

- **`prod_queries.sql`** — запросы к `missed_liquidations` / `execution_attempts` / `liq_gate_skips`:
  ```bash
  scp prod_queries.sql ubuntu@100.60.101.139:/tmp/
  ssh … 'sudo -u postgres psql -d liquidation_engine_base -f /tmp/prod_queries.sql'
  ```
- **`xref.sh`** — сверка `watchlist_missed` с логом гейта. Запускать на хосте. Ожидает логи Virginia, распакованные в `/tmp/vlogs/logs`:
  ```bash
  tar xzf /opt/le-base/archive-virginia/virginia-logs-env-2026-09-27.tar.gz --wildcards '*.log*'
  ```
