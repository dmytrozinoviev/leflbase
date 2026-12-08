# Ликвидаторы Morpho Base вне Atlas — 20.11 14:00 → 21.11 05:00 UTC

Документ с выводами: https://claude.ai/artifact/1eLB7MDPuh8exm2Tn7RcBf

- Окно: блоки 59 964 122 → 60 234 122 (блок 0.2 с).
- Morpho: $4.06M премии по оракулу; Atlas $3.76M (92.5%, ставки $2.99M = 79.5%); вне Atlas $303k у 95 контрактов; мы $0.
- `liquidations_all.csv` — все 4 460 Liquidate (Atlas = metacall `0x4317ca01`).
- `offatlas_tx.csv` — 1 044 tx вне Atlas: tip/maxFee/лимит/газ/nonce, источник денег (флеш/колбэк/свой), отступ от metacall и AnswerUpdated.
- `liquidators.csv` — 95 контрактов: EOA, получатели, балансы на старте/конце окна.

Скрипты (`scripts/`, запуск по порядку из одной папки):
1. `fetch4m.py "2026-11-20 14:00" "2026-11-21 05:00" raw.json`
2. `ann.py raw.json ann.json` — символы, премия по oracle.price() на блоке, ставки SolverTxResult
3. `enrich.py ann.json enr.json 59964122 60234122` — квитанции, флеш/колбэк по порядку логов, балансы
4. `agg.py` → libs.json; `blocks.py` → конкуренция в ключевых блоках (вкл. откаты)
