---
name: project-le-base-proliv-1303-2026-10-15
description: "le-base 15.10 13:03–13:58 разбор ревертов → 7aee575e на проде 14:17 (FT transmit из потока, SF стоящие позиции MW, BD баланс по квитанциям, RL l1Fee hex, RC гонка≠not_liquidatable)"
metadata:
  node_type: memory
  type: project
  originSessionId: 5f494c44-60e8-4908-a624-e495178248a6
  modified: 2026-10-15T14:21:52.866Z
---

Пролив 15.10 13:03–13:58 на le-base: все «реверты» — MorphoSkipped (status=1), проигранные гонки; главная потеря — Moonwell $1 326 (0x2d7a6b61 USDC→AERO стоял HF 0.77 17 мин, `_reactive` армил только переход 0→shortfall).

Ончейн: конкуренты бэкранят transmit в следующем флешблоке (idx+2), мы — на флешблоки/блок позже, потому что transmit видели HTTP-опросом (звонок→опрос 40–513 мс). В кадрах потока `wss://mainnet.flashblocks.base.org/ws` НЕТ квитанций (metadata = block_number, prev_flashblock_id) — только сырые tx; цена берётся из calldata (forward 0x6fadcf72 → OCR2 0xb1dc65a4 → медиана), сверено до wei. Два трансмиттера шлют один отчёт в один флешблок — второй status=0 (дубль надо отсекать).

Фиксы `7aee575e`, прод 14:17:59, доки `liquidation_engine_base/docs/fixes/2026-10-15_PROLIV_1303_REVERTS.md`. Также: web3 отдаёт `l1Fee` hex-строкой; кэш баланса оператора читался раз в час.

**Реплей PR1303-R (da3c9ef8, docs/fixes/2026-10-15_PR1303_REPLAY.md):** Morpho за день $91.5k: Atlas $70.8k недостижимо, вне периметра $8.7k; «внутри блока» 108 соб — код 7aee575e исполнил бы все, $11.5k (кап 6/раунд $11.0k), 94% в окне deadlock 02:22–02:30. Победители в 1–5 tx за триггером (следующий флешблок). Разлок Atlas (cbXRP $7.1k) FT НЕ ускоряет — поток только будит опрос → следующий шаг: разлок из кадра. **Moonwell 0x2d7a6b61 не взять ни SF, ни старым кодом: кэш USDC ≈ 0 (limit=2), redeem невозможен** — мой вывод «SF чинит $1 326» был неверен. eth_simulateV1 (mainnet.base.org/drpc/publicnode) переигрывает триггер; для Atlas нужны поля комиссии оригинала, время блока > родителя.

**FU (0170334d, прод 15.10 15:18):** разлок Atlas из кадра потока → on_preconf_unlock сразу, уходят все подписанные выстрелы раунда. Кого Atlas возьмёт, из calldata НЕ узнать: адрес заёмщика есть в calldata у 155/155 взятых, но и у 13/19 добитых (все в первой ставке солвера, исполнилась одна ликвидация). Метакол несёт ровно один Dual-агрегатор (31/31). Откат FLASHBLOCKS_STREAM_UNLOCK=0; приёмка — первый `unlock_preconf … src=stream`.

**Why:** приёмка FT/SF — по событию (первый transmit с целями, первая стоящая позиция ≥$5), см. [[feedback-acceptance-by-event-not-timer]].
**How to apply:** при разборе следующего пролива смотреть `src=stream` и idx наших tx относительно transmit; `doorbell 60s … direct=/no_round=`. Откаты: FLASHBLOCKS_STREAM_TRANSMIT=0, MOONWELL_STANDING_RETRY_SEC=0, CB_GLOBAL_COUNT_COMPETITOR=1. Связано: [[project-le-base-feed-mismatch-cbeth-2026-10-13]], [[project-moonwell-review-2026-10-15]].
