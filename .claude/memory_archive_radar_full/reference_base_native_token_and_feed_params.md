---
name: reference-base-native-token-and-feed-params
description: "Base: токены с кодом 0xEF (cbZEC) нативные — форк Foundry/anvil их не исполняет, приёмка через eth_call+blockOverrides; у фидов DualAggregator разные decimals (ZEC 18) и cutoff (ZEC ≈0, прочие 10 с) — мерить при вводе актива"
metadata:
  type: reference
---

Факты 05.10 (BR6, le-base):
- **Нативные токены Base.** `eth_getCode` = `0xef` (один байт) — например cbZEC `0xB2000000…cb2EC`. Вызовы исполняет сам узел; revm/anvil/forge-форк падает на любом transfer (`OpcodeNotFound`), `--evm-version` не помогает. Приёмку исполнения делать `eth_call` на архиве (Infura держит 4-й параметр `blockOverrides` {number,time}) + state override зонда-оператора: `liquidation_engine_base/scripts/br6_zec_callsim.py`, зонд `scripts/br6/BR6Probe.sol`. Маршрут победителя через наш v5 дал его прибыль до цента — метод верен.
- **Фиды DualAggregator не одинаковы.** ZEC/USD `decimals()` = 18 (остальные периметра — 8; в движке был зашит `/1e8` → теперь `config.chainlink_scale`). Cutoff ZEC ≈ 0 (раунд в следующем блоке после transmit), у XRP и прочих — 10 с; геттера cutoff нет, `CutoffTimeSet` не эмитится — мерить по истории `scripts/br6_feed_apply_delay.py`.
- Газ свопа в концентрированный пул (SS-3 cbZEC/USDC) на +40–70% выше модели «хоп = константа» — проверять исполнением, а не моделью.

**How to apply:** при вводе любого нового актива в периметр le-base — код токена, `decimals()` фида, задержка применения, исполнение против победителя через eth_call. Чек-лист — BR0 §4 строка «BR6».


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- [🔴 Base: нативные токены (код 0xEF, cbZEC) — форк Foundry бессилен, eth_call+blockOverrides; фиды Dual: decimals 18 у ZEC, cutoff ≈0 у ZEC](reference_base_native_token_and_feed_params.md)
