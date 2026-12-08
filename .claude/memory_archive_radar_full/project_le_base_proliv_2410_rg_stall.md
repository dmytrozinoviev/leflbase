---
name: project-le-base-proliv-2410-rg-stall
description: "le-base пролив 24.10: RG/LS/TS/VA/MC LIVE; LOOP_STALL = кредиты CPU → ПЕРЕЕЗД на le-base-44 (large_3_0, 30%) 18:26, stall max 386 мс; lec NF в коде (деплой заблокирован auto mode); Arbitrum WBTC cutoff-выстрел — не делали (решение 22.10)"
metadata:
  node_type: memory
  type: project
  originSessionId: 0a1253b5-6ea3-4f15-9804-a800e86d7647
  modified: 2026-10-24T17:29:26.032Z
---

Пролив 24.10 (ETH 2366→2289): Morpho Base ≈$23.6k премий, Atlas ≈$20.1k, не-Atlas ≈$3.5k — почти всё cbETH/USDC 0x0ca10126 (оракул = только CBETH/USD 0xd7818272, сверено на цепи).

1. **RG — LIVE 24.10 17:13:06 UTC (6b0f7a6b):** лог опроса раунда приходил раньше кадра → копия той же tx из потока делала last+1 ещё раз → следующий transmit угадан +1 → `on_transmit` отбрасывал прогретые цели (`round_gap`, fire=0). 24.10: 46/81 transmit cbETH. Фикс `_counted_tx`/`ft_seen` в `services/flashblocks_feed.py`. Приёмка по событию: `transmit cbETH … round_gap=0 fire>0`.
2. **LOOP_STALL — корень: кредиты CPU Lightsail.** BurstCapacityTime 14 481 с (16.10) → 0 (24.10 ~08:00 UTC); нагрузка 21–24% всю неделю при планке small_3_0 20% (по 2 vCPU), steal 45%. 58 зависаний ≥5 с за 24.10 (до 39 с), 22–23.10 — 0. Стеки — ожидание крошечных lock'ов (держатель без CPU). Transmit блока 53032839 ($2.28k) не увиден.
   **LS LIVE 17:21:43 (a780ee98):** `_reactive` Moonwell начисляет рынки раз за тик (13.7→3.4 мс/тик). Прочее в профиле: morpho_refresh (postgres upsert/commit, keccak pycryptodome), новые TLS на каждый `requests.post` (svr_shot `_eth_call_raw`/`_rpc`, receipt_collector `chain_pending_nonce`) — кандидаты дальше.
   Тарифы Lightsail (docs): $24 — та же планка 20%; $44 (2 vCPU, 8 ГБ) — 30%; $84 (4 vCPU) — 40%. Апгрейд = снимок → новый инстанс → перенос статического IP. py-spy на сервере: `/tmp/spyenv/bin/py-spy` (под steal завышает «активность» — сравнивать только относительно).

SVR_SHOT `landed_early` — не баг (выстрел по разлоку Atlas в N*−4; Atlas берёт цели в своей tx). Деплой le-base: в rsync добавлять `--filter='P data/*.tmp'` (иначе удаляет пишущийся `morpho_watch_seed.json.gz.tmp`).

**Why:** владелец — «брать всё, что не Atlas»; ср. урок Ohio 26.05 про burstable ([[project_cpu_throttle_root_cause]]), риск №1 VIRGINIA принят 12.08.
**How to apply:** при зависаниях le-base сначала смотреть `aws lightsail get-instance-metric-data … BurstCapacityTime`; связано [[project-le-base-feed-mismatch-cbeth-2026-10-13]].

**Итог 24.10 вечер:** переезд на `le-base-44` (large_3_0) 18:26 UTC, простой 37 с, старый `le-base` остановлен (снимок `le-base-pre44-20261024`). LIVE на новом: RG, LS, TS (keep-alive), VA (verify с ev_block при разлоке), MC (composite ETH-LST Moonwell = курс × ETH/USD, двигается с раундом WETH; ложный shortfall cbETH/WETH 0x689584e4; флаг `MOONWELL_COMPOSITE_ETH`). lec NF (повтор getLogs на «block not found», 12% блоков) — коммит 23221105, деплой `deploy.sh --go` заблокирован auto mode → [[feedback_auto_mode_blocks_prod_writes]]. Arbitrum WBTC $178: конкурент шлёт к блоку cutoff SVR — порт SVR_SHOT на v3 = фича, против решения 22.10 ([[project_arbitrum_recheck_2026-10-22]]), вынесено владельцу.

**Ревью 25.10 + BR21 (`liquidation_engine_base/docs/fixes/2026-10-25_BR21_BACKRUN_RECON.md`, 96c25da6):** не-Atlas cbETH $3.44k — победители сразу за transmit, НО по чаевым это голова СЛЕДУЮЩЕГО флешблока (transmit — хвост кадра k с минимальным tip, затем прыжок 1–25 gwei и убывание) → мемпул, скорее всего, не нужен: реакция на кадр + чаевые. Наш потолок ставки — баланс операторов 0.0005–0.0015 ETH (резерв gas_limit 1.4M × maxFee ⇒ tip ≤ ~1 gwei). RG работает (64/64 gap=0 после переезда). Проба BR21 на le-base 25.10 10:02–16:02 UTC (мемпул 48 RPC 30 мин + кадры 6 ч), отчёт ~/probes/br21_20261025_1002/report.txt + TG. Дым: ожидающие tx дают только chainstack_ws (2.2%), blockpi_ws, ankr_ws (почти 0); Ankr HTTP — Method disabled. Moonwell за день ≈$37; Gnosis 0; Arbitrum не-Atlas $178 — цель TS2. Base Denim (200 мс канонические блоки, mainnet ~ноябрь) сломает поток кадров.
