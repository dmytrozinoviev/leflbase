---
name: project-mw-stream-ankr-2026-10-23
description: "MW-STREAM + MW-ANKR LIVE 23.10 07:31 (5e69c3a8): Moonwell снова видит Dual/OCR2-раунды из потока (был слеп к ~90% с FT 15.10); reactive-предпроверка через Ankr"
metadata:
  node_type: memory
  type: project
  originSessionId: 14a0e944-853a-4007-ae8f-d4e96cae4396
  modified: 2026-10-23T07:33:20.446Z
---

23.10.2026 07:31:56 UTC LIVE на le-base, код `5e69c3a8`, бэкап `backups/pre_MW_STREAM_20261023_073112/`, док `liquidation_engine_base/docs/2026-10_MOONWELL/2026-10-23_MW_STREAM.md`.

- Повод: первое взятие Moonwell 22.10 22:20 (пыль, приёмка MWRV2) село в N*+2 (#15, конкурентов 0) — reactive; MW-D раунд 9532 не получил.
- Дефект: FT (15.10) stream-лог `_doorbell_transmit` без `data` → `moonwell_feeds.decode_answer_updated`=None; опросную копию режет `_is_duplicate(("oracle_tx"))` до `_mw.on_preconf_answer`. С 16.10 MW видел 9–22 из 113–186 WETH-раундов/сутки (то же cbBTC/cbXRP и OCR2 AERO и др.).
- Фикс: data = `BASE_GENESIS_TS + 2·блок` (сверено 363/363 раунда 22.10); дедуп MW по `(agg, updatedAt)` — поток угадывает roundId с ошибкой (9533 при 9532), угаданный ключ съел бы следующий настоящий раунд; `undecoded=` в heartbeat.
- MW-ANKR: `_check_liquidatable` → `_preflight_reserved` → `morpho_gate.take_reserved_w3()` (Ankr из `MORPHO_CONFIRM_RESERVED_URLS`, общий потолок 20k/сут); «да» → выстрел, иначе бесплатный пул. Флаг `MOONWELL_PREFLIGHT_RESERVED` (деф. 1). Ankr тёплый 11–20 мс, blockOverrides принимает.
- Карта RPC Moonwell: отправка — секвенсер + вторая волна Ankr (уже была, общий `_fire_async_coro`); MW-D/PAID — без RPC в момент выстрела; тик книги — бесплатный пул (на Ankr ≈115k/сут ≈ $70/мес — не переводили).

**Why:** владелец: «надо пофиксить чтоб мы были максимально близки»; MW-D/MW-PAID-D = страховка краха (85–90% денег Moonwell при −20…−30%).
**How to apply:** приёмка по событию — `[MW] Dual 0x05c84a58 round=` на каждый `oracle_preconf WETH … src=stream`; при любой новой синтетике логов из потока проверять, что её разбирают ВСЕ потребители хука (Moonwell декодирует data). Откат — cp бэкапа + restart. Связано: [[project-moonwell-review-2026-10-22]], [[project-le-base-proliv-1303-2026-10-15]], [[feedback-enabled-feature-must-produce-rows]].
