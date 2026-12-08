---
name: project-phantom-crash-stale-rpc-2026-07-18
description: "2 реверта 2026-07-18 — фантомный «краш WETH −14%» из-за stale-ответа Alchemy (17-дневный round), guard пропустил из-за _ROUND_RESET_GAP"
metadata: 
  node_type: memory
  type: project
  originSessionId: fcebd225-94c1-4580-87fc-edc55c3cfb7e
---

**Инцидент 2026-07-18 17:27 UTC:** batch_sniper_x2 дважды выстрелил (0x5957...dD33 WETH/USDT, 0x23Ed...daEF WETH/USDC) и оба раза revert. Причина — НЕ конкуренты и НЕ Atlas: никто этих заёмщиков вообще не ликвидировал, on-chain HF был 1.084/1.096, позиции живы.

**Root cause:** HTTP-poll `latestRoundData` Aave-прокси WETH (0xbd41...) через Alchemy radar-warm вернул **17-дневный стейт**: round 175835 = $1581.85 (реальный round от 2026-07-01 06:20:48, блок 479181205; обычный Chainlink forwarder transmit, НЕ transmitSecondary). Движок принял как «flash drop −14.3%» → 141 позиция «в окне» → fire.

**Почему guard пропустил:** `update_oracle_price` в `cache/price_cache.py` отбрасывает stale round только если `last - round_id < _ROUND_RESET_GAP` (10 000). Разрыв 187325−175835=11 490 ≥ 10 000 → интерпретирован как «апгрейд агрегатора» → принят. `updatedAt` из latestRoundData (17 дней в прошлом!) нигде не проверяется — ни в http-poll, ни в force_fetch.

**Дважды:** тот же stale-ответ (тот же round/цена) приходил 2026-07-17 20:03:07 (force_fetch) — но http-poll исправил через 2s, выстрела не было. 18-го WS молчал (нового раунда не было до 17:30), окно отравления длилось 15s до recovery force_fetch → успел выстрелить. Похоже на замороженную реплику в пуле Alchemy (radar-warm, ключ XKgG).

**Ущерб:** ~$0.03 газа, 15s cooldown. Упущенной прибыли нет.

**Фиксы FIX-STALE-RPC (применены и задеплоены 2026-07-19):** (1) `_round_data_is_stale()` в price_worker.py — дроп latestRoundData с `updatedAt` старше 26ч (> max heartbeat 24ч) в http-poll и обоих путях force_fetch; (2) reset-эскейп в `update_oracle_price` (price_cache.py) принимает откат ≥ `_ROUND_RESET_GAP` только с `updated_at` свежее `_ROUND_RESET_MAX_AGE_SEC=3600`; WS/calldata-пути передают None → reset через них отвергается (настоящий апгрейд примет http-poll за секунды). Тесты: test_ws_lead_lst_audit.py 8/8, полный прогон 241 passed + 2 известных baseline-фейла. Health-check после рестарта пройден. Не сделано: репорт битой реплики в Alchemy (ключ radar-warm XKgG). Связано: [[feedback-price-cache-round-id-guard]].

**Урок про «141 в окне, но всего 2 выстрела»:** это правильное поведение — burst из 141 HF_CROSS отсеяли TTL 1s на события, on-chain перепроверка HF_BATCH (реальные HF 1.02–1.10 → MAINTAIN), 15s revert-cooldown и последовательный nonce. Иначе было бы 10+ ревертов → kill switch pause.

**FIX-BATCH-REARM (2026-07-19, задеплоен):** закрыта найденная при разборе щель — batch-ветка реверта в `services/receipt_collector.py` выходила ДО FIX-2.3 re-verify, т.е. член батча с реально открывшейся позицией сидел полные 15s (GATE0_cooldown блокирует и single-fire). Новый хелпер `_batch_still_liq_rearm()`: при not_liquidatable/contract_revert батч-реверте — eth_call getUserAccountData по каждому члену; HF<1 сейчас → cooldown 2s + seed onchain_hf (sweeper bypass FIX-2.1) + sniper_target(ttl=30). Кап общий с single: `_still_liq_rearm_allowed` 3/60s. Детерминированные причины (swap_unprofitable/swap_oog/pool_no_liquidity) re-verify не запускают. Тесты: tests/test_batch_still_liq_rearm.py (5), полный прогон 246 passed + 2 baseline-фейла. Эмпирика до фикса: с фиксов 06-10 ни одного подтверждённого случая потери из-за 15s cooldown (все совпадения revert→missed: gap 0s либо 60–66s), фикс превентивный.
