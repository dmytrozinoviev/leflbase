---
name: gate12b-poisoning-inclusion-race
description: Gate 12b (oracle_price_unconfirmed) defeated by oracle_price_cache self-poisoning → inclusion<0 reverts
metadata: 
  node_type: memory
  type: feedback
  originSessionId: cfe71c56-7655-402e-9a25-d20274fb7684
---

Реверт 2026-05-29 0x40D2 WETH/USDC (block 328 наш revert vs block 330 конкурент): стрельнули СЛИШКОМ РАНО — fire по pre-confirmation цене из декодированной pending-калладаты кипера, секвенсер упорядочил ликвидацию ПЕРЕД tx обновления оракула → inclusion=-536ms → not_liquidatable.

**Корень — Gate 12b отравлен.** `workers/sniper_loop.py:2547-2554` (`oracle_price_unconfirmed`) должен был заблокировать, но `_last_confirmed_p` уже равнялся новой pending-цене. Причина: `cache/price_cache.py:126` (`set_onchain_round_seen`) снимает «confirmed» цену через `oracle_price_cache.get()` — тот же кэш, в который pre-confirmation путь `services/sequencer_feed.py:528` (`_update_oracle_price`) уже записал ещё не-on-chain цену. Самоотравление: confirmed = pending. Усугубляет порядок в `workers/oracle_tx_worker.py:335` — `set_onchain_round_seen()` ПЕРЕД `update_oracle_price()`.

**Why:** confirmed-цена не независима от pending-записи, поэтому единственная защита от inclusion<0 (Gate 12b) молча отключается каждый раз, когда oracle_tx_worker подтверждает раунд после того, как калладата уже перезаписала `oracle_price_cache`.

**How to apply:** confirmed-цену брать из on-chain события (`new_price` в `_process_oracle_log`), передавать явно в `set_onchain_round_seen(asset, ts, confirmed_price=new_price)`, НЕ из `oracle_price_cache.get()`. Архитектурно — развести `oracle_pending_price` (есть, `sequencer_feed.py:531`) и confirmed `oracle_price_cache`; гейт доверяет только confirmed. Латентность тут не причина: seq_est=462ms при oracle-шторме, но мы и так были на 2 блока раньше — быстрее = хуже в inclusion<0. Связано: [[feedback_bootstrap_liq_price_timestamp]].

Полный разбор: `docs/Фиксы последовательно/После исполнений/2026-05-29_REVERT_40D2_WETH_USDC_gate12b_poisoning_inclusion_race.md`
