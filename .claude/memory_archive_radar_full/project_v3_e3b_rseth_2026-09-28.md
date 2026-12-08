---
name: project-v3-e3b-rseth-2026-09-28
description: "v3 E3b 28.09 — rsETH сделан видимым (флаг ARB_RSETH_EMODE, ветка e3b-rseth 98598bd7), но позиции $36M в e-mode 5 экономически недоступны: DEX rsETH на Arbitrum ≈ $9k, бонус 1% < своп"
metadata:
  node_type: memory
  type: project
  originSessionId: 24fc1fbf-c231-4036-98fb-42e8daf5a553
  modified: 2026-09-28T20:44:07.922Z
---

E3b (rsETH, v3 Arbitrum) выполнена 28.09 в worktree `Radar-wt-e3b`, ветка `e3b-rseth` (коммиты `98598bd7` код, `e320b148` хеш в доке). В `s3-a3-util-monitor` НЕ влита — ждала коммита E5b (параллельная сессия держала незакоммиченный `config.py`).

- Флаг `ARB_RSETH_EMODE` (дефолт false): цена rsETH = getRatio() адаптера Aave `0x9F54…292B` × WETH при чтении (price_cache), LT/бонус из e-mode заёмщика (getUserEMode), rsETH/WETH и rsETH/wstETH — корр-пары, rsETH в семействе E3.
- Без флага: маршруты rsETH 500→3000 (пул 0.05% пуст), засев глубины rsETH/WETH $5k (иначе дефолт $5M).
- Живая цепь: 0x0F8Dd218 ($32.7M, HF 1.0347, ликв. при −3.35% курса) и 0xd8495B95 ($3.9M, −2.42%) — 1:1 с Aave.
- **Экономика:** DEX rsETH на Arbitrum ≈ $9k (Uni V3 fee3000 ~$5k + Camelot ~$4k), пул ниже курса Aave на 0.1–0.4% + комиссия 0.3% → при бонусе 1% (e-mode 5) убыток на любом размере. «$150k приз» не существует. e-mode 6 / вне e-mode (7.5%) — до ~$150 за событие.
- Сплит HOT/COLD: опрос ratio только в HOT → при сплите rsETH снова невидим в COLD.

**Why:** чтобы не возвращаться к rsETH как к «крупной возможности» и не путать его с E5b.
**How to apply:** rsETH — телеметрия, не доход; включать флаг вместе с sim-гейтом E2 (модель прибыли считает своп по оракулу и даёт e-mode 5 ложные +$1.5). Связано с [[project-v3-arbitrum-full-review-2026-09-28]], [[project-v3-e4b-atoken-transfer-rseth-2026-09-28]], [[project-v3-e3-corr-model-aave-source-2026-09-28]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [v3 E3b 28.09 (ветка e3b-rseth 98598bd7, НЕ влита): rsETH видим за ARB_RSETH_EMODE, но $36M e-mode 5 не наши — DEX $9k, бонус 1% < своп](project_v3_e3b_rseth_2026-09-28.md)
