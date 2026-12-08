---
name: project-le-base-fx-frame-lag-2026-10-25
description: "le-base 25.10 FX/FX2/FX3 LIVE (9653d01b) — строки transmit_frame/unlock_frame/fx_trail (lag против EWMA, wait/busy, head_tip, ours); повод AERO 0xcEEA 11:29 — конкурент голова кадра k+1 (не Atlas), кадры k/k+1 пришли пачкой; ждём пачку с wait/busy для вердикта"
metadata:
  node_type: memory
  type: project
  originSessionId: 082a386a-53f5-46d4-8657-aef41140fbdd
  modified: 2026-10-25T14:32:53.933Z
---

11:29:04 UTC 25.10 AERO/USDC 0xcEEA5c19 ($30, блок 53069199): transmit idx 115 = хвост кадра k; победитель 0xf4B7c058 (EOA 0xa60bbfc3, nonce 1) — голова кадра k+1 idx 116, tip 4.61 gwei. НЕ Atlas (прямой вызов; transmit — обычный `forward` 0x6fadcf72), не мемпул, спама попыток нет. Мы — след. блок idx 4 (tip 0.64): кадры k и k+1 дошли до нас пачкой (15 мс), выстрел ушёл после сборки k+1.

LIVE: FX 13:00 (fc5ab22d), FX2 13:04 (6848b8db), FX3 13:16 (9653d01b). Строки `[FLASHBLOCKS] transmit_frame|unlock_frame|fx_trail`: rel от ts(N)−2, `lag` = rel − EWMA rel того же index (кадры идут через 130–185 мс, не 200), `wait` (ожидание в ws.recv), `busy` (поток звонка занят прошлым кадром), `head_tip`, `ours=[i]`. 13:08 AERO — снова пачка (idx 4/5 через 1 мс, lag +210) до FX3; 13:20–13:21 тихо: lag ±20, busy 0–24 мс.

**Why:** владелец — «мы должны быть первыми».
**How to apply:** по первой пачке с FX3: wait≈0 и busy≈опоздание → выносить печать из потока звонка (TeeLogger); busy мал → источник (второй поток кадров параллельно). Сборку calldata на прогрев НЕ переносить: CPU подготовки 5–8 мс (build 1–4), build37 в 11:29 = ожидание GIL (prep 42/5) во время шторма 429 (DT 12:42). Дальше — потолок tip = баланс операторов (решение владельца, [[project-le-base-capital-by-receipts-2026-10-06]]). Косметика: фид 0x82a8739c без имени в agg_map. Связано [[project-le-base-proliv-2410-rg-stall]] (BR21).

**⏳ Не выкачено (25.10 ~13:40, нет SSH: владелец с 185.117.121.34, ufw пускает только 188.125.171.0/24; Lightsail-правило 22 уже 0.0.0.0/0):** RT `8c460ef6` (ставка гонки = SVR_RACE_TIP_PCT 35% оценки, сколько держит баланс; откат SVR_RACE_TIP_PCT=0) + `.env` MORPHO_V5_LEG_GAS_RACE=on, MORPHO_V5_LEG_GAS_TIP_MAX_GWEI=2. При входе: проверить вход только по ключу → `ufw allow 22/tcp` → fail2ban → деплой. Владелец пополнил оператора 0x1C137093 до 0.00424 ETH (остальные ~0.001): после RT+ноги потолок 1-ноги ≈7.8 gwei на этой полосе. Новых инстансов не создавать (запрет владельца).
