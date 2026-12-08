# Программа Base, октябрь 2026 — сессии BR

Итоговые документы по движку Base (`liquidation_engine_base/`, прод Lightsail `le-base-44`, с 24.10). Код правится в
`liquidation_engine_base/`, здесь — только документы. Ветки работ — с префиксом `base/` (Arbitrum живёт в `s3-a3-util-monitor`).

| документ | что внутри |
|---|---|
| [2026-10-04_BR0_BASE_REVIEW_AND_PLAN.md](2026-10-04_BR0_BASE_REVIEW_AND_PLAN.md) | состояние прода и рынка на 04.10, сверка с уроками Arbitrum (§4), план сессий BR1–BR11 (§6), журнал (§9) |
| [2026-10-07_BR13_ATLAS_UNLOCK_STUDY.md](2026-10-07_BR13_ATLAS_UNLOCK_STUDY.md) | BR13: когда Atlas не разлочивает раунд с целями — план, прогон 90 сут и ✅ разбор 07.10 (§10.5: тайминг N\* верен, рынок = каскад + cbZEC, рычаги — газ плана и резерв полосы); ✅ дозамер `br13u` 08.10 (§10.6: вне окон раундов после 26.08 — $1.8) |
| [runs/br20_nonatlas_triggers_20261013_0752.txt](runs/br20_nonatlas_triggers_20261013_0752.txt) | BR20-1 (13.10): не-Atlas $137k/30 дн по отставанию победителя от триггера во флешблоках — основание BR20 (выстрел по разлоку и по transmit cbETH); итоги BR19/BR20 — BR0 §6.2 и §9 |
| [runs/br20x_nonsvr_feed_scan_20261013.txt](runs/br20x_nonsvr_feed_scan_20261013.txt) | BR20x (13.10): фиды оракулов рынков Morpho Base × не-Atlas премия — transmit-деньги только у cbETH/USDC (CBETH/USD), расширять `SVR_TRANSMIT_ASSETS` нечего |
| [runs/rss1_rss_usdc_oracle_set_in_tx_20261013.txt](runs/rss1_rss_usdc_oracle_set_in_tx_20261013.txt) | RSS-1 (13.10): пролив RSS/USDC $222.7k от 09.10 — ручной оракул, цену меняют внутри tx ликвидации; нам недоступен, «премия» — формула от долга |

**Начало любой сессии BR:** стартовое правило `MEMORY.md` → `.claude/VIRGINIA.md` → BR0 §0, §4 и карточка своей сессии в §6.
**Конец:** коммит `…(le-base/BRn): …`, строка в журнале BR0 §9, статус в таблице §6.2.
