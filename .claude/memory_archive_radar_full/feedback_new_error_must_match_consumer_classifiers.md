---
name: feedback-new-error-must-match-consumer-classifiers
description: "Новый искусственный отказ (потолок, kill, гейт) — проверить каждым классификатором ошибок потребителей; иначе «не транспорт» → без ротации (02.11 RPC_BUDGET уронил Moonwell)"
metadata:
  type: feedback
---

Вводя искусственный отказ внутри транспорта (RPC_BUDGET поднимал ConnectionError с текстом «RPC_BUDGET: daily cap cs#2»), прогонять его текст через КАЖДЫЙ классификатор потребителей: Moonwell `_is_transport_error`, `on_protocol_429`/`on_logs_429` (should_rotate + `_QUOTA_MARKERS`), `sniper_oracle._logs_cooldown_for`, `flashblocks_feed._is_429`. Классифицируют по `str(exc)`, тип исключения в строке не виден.
**Why:** 02.11 10:05 UTC текст не совпал ни с одним маркером → Moonwell не ротировал, тик падал ~58 мин; другие пулы ставили короткий кулдаун и возвращались на закрытый ключ (RBC `ebe061d2`, [[project-rpc-budget-2026-11-02]]).
**How to apply:** тест «ошибка X распознаётся всеми классификаторами» в той же выкладке, что и источник ошибки; для отказов на часы — явный предикат (`is_closed`) в выборе узла, а не кулдаун по тексту. Родственное: [[feedback-transient-rpc-error-must-not-be-a-verdict]].
