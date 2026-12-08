---
name: index-archive-2026-11d
description: Архив строк индекса MEMORY.md, вынесенных 24.11 при сжатии (arb_engine_base S1–S18, le-base 16–21.11, reference/feedback уроки)
metadata:
  type: reference
---

## arb_engine_base — сессии S1–S18 / BOT / CAP (22–24.11), записи индекса дословно
🆕 **[24.11 слепота зеркала $88/26ч (16% упущенного) → BOT-1..4 c75445a5: лечение late log без RPC, пауза WS-url, Ankr HTTP ≤$1/сут + WS ≤$0.5/сут только на сбой; ⏭ 25.11 проверка ops/paid_report.py --since-h 24 по docs/07_PAID_RPC.md §5](project_blind_rpc_analysis_2026-11-24.md)**
💼 **[24.11 CAP ✅ LIVE 10:06 UTC: вложено извне в казну 0.3291 ETH ($565) — /treasury показывает вложено/заработано; новые переводы: funds pull/send, сторож le-base, /treasury add](project_capital_invested_2026-11-24.md)**
🆕 **[S18 24.11: маршрут WETH/cbBTC 0xc211↔0xa15a LIVE 09:41 UTC (setRoute в v2), 10 маршрутов, ферма 540; USDT-треугольники — отдельный спринт, отложены; ⏭ приёмка по событию, потом S16](project_s18_cbbtc_route_2026-11-24.md)**
🆕 **[S16 24.11: ✅ запас подписей 90/с, A/B preconf, tip_share 0.8; шаг 2 ✅ порог активации по ВРЕМЕНИ (<200 мс = 0), в пролив опаздывает НАША отправка (send_lag p50 146 мс у SW); ✅ тайминги по блоку LIVE 11:37; ✅ шаг 3 плитки: ширина — плато 5–10, выбор [1, 7] +41…55% в модели (540 ключей хватает); ✅ шаг 4 плитки [1, 7] LIVE 15:00:56 UTC (в БД level виртуальный: k=level//2); ✅ A/B: preconf хуже → всё на секвенсер; ✅ ферма 600 (+0.012 с KEY_2 le-base), рестарт 15:27; ⏭ приёмка плиток/фермы по проливу (no_key рывками!)](project_s16_capture_fixes_2026-11-24.md)**
🆕 **[S15 23.11 20:37 UTC: ферма 480 ключей × 0.00064 + потолок газа 465k LIVE (OOG v2 в пролив; модель +35% в пролив); 0.137 ETH с оунера le-base 0x567E, профит ArbExec выведен в ETH казны; ферму > 480 НЕ растить (+$1/сут); ⏭ приёмка по проливу](project_s15_farm480_gas465_2026-11-23.md)**
🆕 **S14 23.11: ставка 1.05 (19:09) + lag 2 settle0 0.2 (19:32) LIVE — доля 24.5→34.8% (15 мин), ⏭ ключи/OOG L5+** · 🆕 **[23.11 S12 максимум на 8 маршрутах (цель ≥30%; семейства — после): угол стража; модель — размер на цепи +40%, lag +13…31%, плитки/без стража ✗; ✅ подписи 12→18 LIVE 12:28 UTC — разбор боя по окнам 10:39/12:28; ✅ S13 ArbExec v2 0xb8b6820b LIVE 15:29 UTC (cap по пределу цены, +16…17% сим); ⏭ S13b lag 2](project_s12_max_current_routes_2026-11-23.md)**
🆕 **[23.11 S10b/S10c: ставка на плато (не трогать); страж level_exp 0.35 (+7% на 1-х сутках с потолком газа) ✅ LIVE 10:39 UTC — ⏭ приёмка по событию; 3 OOG → gas_pad 35k / gas_pad_min 10k LIVE 09:27 UTC; 14:01 gas_pad 75k (5 OOG 13:56 pcs3: тик пересечён при исполнении, модель на состоянии подписи) 8e5b05e4; OOG-стоп: 3/30 мин → авто 10 мин (09:52)](project_s10b_bids_guard_gas_2026-11-23.md)**
🔴 **[23.11 S8 ревью боя 9.1 ч: доля 5.9%, потери — стоп по ревёрту (OOG pcs3) + сверка ключей, ставка ок; ✅ 06:27 все 6 правок LIVE (c3d6f064), 8 маршрутов](project_s8_review_2026-11-23.md)**
🆕 **[23.11 S9 этап 2 слоя А (план §8): проливы карты = LP-ребаланс клон-фермы (К2 снят); S10 ✅ XDP потолок $214–334/сут → S11 свой лёгкий контракт PoolArb (по OK владельца), потом USDT-треугольники](project_layer_a_expansion_plan_2026-11-23.md)**
🆕🟢 **[22.11 GO: движок слоя А (площадки маркет-мейкера) — план и сессии S1–S7 в arb_engine_base/docs/04_ENGINE_PLAN.md, начинать каждую сессию с него; пул решает maxFee ≥ 0.75](project_arb_engine_base_2026-11-21.md)**
🟢 **[Движок arb_engine_base по сессиям: ✅ S1–S4, ✅ S5 22.11 модель ордеров (37 ч истории: 0 ревёртов, форк 40/40, 0xe256 $79–281/сут, ≈120 ключей, config/model.json) → ⏭ S6 бой (ArbExec v1.1 с base fee на цепи, orders/keys/guard, деплой — с OK владельца) → S7 разбор; деньги S6 ✅: казна 0x28c63745 (0.044), ферма 600 HD/320 × 0.0003, ArbExec v1.1 0xfbdf5535 задеплоен; 🔴 БОЙ с 22.11 16:37; 17:39 выкладка: ставка 0.9 + $0.64, БД aeb.db, arb-missed, бот (расчёт оптимистичнее боя: 27% vs 5% спорных) — ⏭ итог по /missed, S7 размер + второй WS, docs/06_FUNDS.md + ops/funds.py, сервер le-base-44 CPUQuota 15%; БЕЗ режима «бумага»; ветка `arb-engine-base`, коммит+отчёт docs/sessions/ после каждой сессии, только бесплатные RPC](project_arb_engine_sessions.md)**
🔴 **[22.11 ≈18:00 S7: «пересчитать всё на живых данных, чтобы выигрывать» — калибровка на боевых арбах (data/s7, research/s7/frontier.py), доки обновлять постоянно; Ankr Premium оплачен $10 = 100M кредитов (≈0.5–1 сут горячего WS — только резерв); 18:24 выкладка: плоский страж 0.5 bp, ×2 до $1.28 (живые побед 5→46), 2 WS одновременно — 75714583; 🔴 19:05 истинная причина 0 побед: секвенсер исполняет ≈5–10% validity-tx при любых чаевых (проба 50 пар, 8d2f2b4a) — ключи не доливать; ⏹ 19:25 движок ВЫКЛ, Ankr запрещён в коде (39843e20); 🟢 19:47 РЕШЕНИЕ: причина — maxFee 0.75 (пул вытесняет по maxFee; 1.0/1.5 → 16/16), keys.json maxFee 1.3; 19:56 KEY_3 → казна 0.054, рестарт le-base, 320 ключей × 0.00048, 19:59 движок ВКЛ; 🟢 20:25 ПЕРВЫЕ ПОСАДКИ: idx+1 за триггером, к 20:32 3 сработки / 0 ревёртов / +$0.05; 20:12 3 WS (publicnode→Tenderly→Sentio→Tenderly-2→drpc); ⏭ ждём арбов, потом ставка по lost_tip, затем 0x7ea7 + ключи, ArbExec v1.2](project_s7_recalc_to_win_2026-11-22.md)**

## le-base: пробы с датами, VT2G, полосы, солвер (16–20.11)
⏳🔔 **[ВЕРНУТЬСЯ — пробы с датами](project_pending_returns_2026-11-15.md): ✅ ARB90 + ✅ P4 (17.11: потолок A1 $458/нед. краха, всё за 0–1 блок — A1 не окупает; §7.1, bf160324) · FEED72 19.11 21:15 (Arbitrum, [[project-arbitrum-open-week-2026-11-16]]) · agg_watch + agg_watch2_kyg (AGG-LEG) 18.11 15:41 · W1: B2 ⛔ стоп 21.11 (0 наших, txpool full; ETH вернули), D1b ⛔ стоп 21.11 ≈$50–70/сут, D1b2 на 429 — решение владельца — [[project-w1-small-arb-niche-2026-11-15]] · svr_chains ≈25.11 · фикс sim.py → le-base · ⏳ выкладка MRG/LTC/GAS-OVH солвера (§22, готово локально, ждёт разбора Moonwell)**
⏳🔔 **[Газлимит VT2G: VGE `01088006` LIVE 17.11 08:21 (estimateGas×1.2 при сборке) — пауза VT2G снимается без правок газа; 13k/тик в модели занижен ×2–3](project_vt2g_gas_limit_todo_2026-11-16.md)**
🔴 **20.11 12:31 K10: своя полоса Moonwell KEY_10 0x149BD31f (0.02) + V6 пачка от $5 / пыль ≤50% приза** · **[20.11 09:08: солвер ВЫКЛ, бонд → полосы (KEY_5 VT2G 0.31 без паузы), MCV LIVE с одним сканером (MC1) — LANES4; 10:00 MVT 2 полосы (KEY_1 — прочие, свои выстрелы Moonwell ВЫКЛ) + страж](project_lanes4_solver_off_2026-11-20.md)** (было: [MCV выкл 18.11](project_mcv_off_return_later_2026-11-18.md))
🆕 **16.11: VT2G LIVE на KEY_5 (гонка transmit cbETH/AERO, проигрыш $0) — [[project-vt2g-live-2026-11-16]]; карта полос — [[project-lanes-map-2026-11-16]]**
⛔ **20.11 солвер ВЫКЛ** (без капитала ≈0). Было — 🎯 стратегия 14.11: солвер Atlas на Base → `.claude/ATLAS_SOLVER_STRATEGY.md`; 🔴 LIVE солвером с 14.11 11:32 (§9) → разбор первых раундов → [[project-atlas-solver-strategy]]

## Projects le-base 20–21.11
- 🔴 [21.11 13:18 MPO: Moonwell только MVT до средств — CASH_PUSH/REFILL=0, TG пропусков только платные; REST_PUSH/PAID_UNLOCK не трогать (гейты MVT); выключать путь = и код/TG, не только деньги](project_moonwell_mvt_only_mpo_2026-11-21.md)
- 🎯 [Портрет рынка 20.11 14:00–21.11 05:00 UTC: Atlas 92.5%, вне $303k/95 ботов; место за metacall = баланс EOA ÷ лимит (all-in), одиночки ≤500k](project_offatlas_market_portrait_2026-11-21.md)
- 🔴 [Ревью 21.11 (10 ч после рестарта 19:47): вне Atlas $236k, мы $0, LEFT −0.221 ETH на ProfitTooLow; хвост N+1..+8 $91k — ✅ форк: нам в +2 лишь $55 (DEX −4.2% к оракулу, 0x91D68269 — инвентарь), не включать; баг: tip от премии по оракулу, а не от выхода DEX](project_review_2026-11-21_after_restart.md)
- 🔴 [20.11 TWO: только 2 пути — остатки Atlas (LEFT KEY_3 0.371, V6/VTS2 KEY_4 0.277) + MVT KEY_2 0.10 (с 19:48); VT2G ВЫКЛ 19:51 (KEY_3 0.401); Moonwell (кроме MVT) и KEY_6 ВЫКЛ; VT2G-фиксы VSP/VSL/VGW/VRP; LITE2 не выкладывать (V7≈победитель)](project_two_paths_2026-11-20.md)
- 🔴 [Пролив 20.11 15:10–17:40: Morpho $1.14M, Atlas 97.2%, вне $32k (cbETH $15.5k, cbBTC/EURC $7.4k) — мы $0, газ −$27; VT2G проигрывает gwei (1M газа vs 150k), KEY_10 insufficient funds $320, LEFT бюджет](project_pour_review_2026-11-20_1510.md)
- 🔴 [20.11 15:29 MW-E1/E2 LIVE: ocr2 на 0.2 с раньше (если Skipped N*−1 ≤ $3) + ноги по ставке гонки; полный деплой вместе с V5E](project_mw_ocr2_early_racelegs_2026-11-20.md)
- 🔴 [20.11 12:08 GBL LIVE: путь 8 governance — полоса взаймы за 45 с до ETA (KEY_1–4 операторы V2), возврат после; приёмка по событию](project_mw_gov_lane_manual.md)
- 🔴 [20.11 13:13 MW-LITE+MW-RL LIVE: MVT → лайт 0x5BD69144, ноги по ставке гонки; MCV на V6 (MW_CV_LITE=0); приёмка по событию](project_mw_lite_plan_deferred_2026-11-20.md)
- 🎯 [Ретро ноября 20.11: Atlas 80→99.5%, вне Atlas $140k/11 дн, мы #22 из 181 ($1.7k) + Moonwell $511; драйверы роста](project_november_retro_2026-11-20.md)
- 🔴 [Ревью ночи 19→20.11 + решения: остатков нет; конкуренты (0xeD989EE2 = наша модель, маржа ≈0.1%); маржа 0.1%/$1, надбавка 450k, cbLTC — готово, ⏳ НЕ выложено (§22)](project_pour_review_2026-11-20_night.md)

## Reference le-base (Base/Atlas/Moonwell)
- [Скрипт scripts/morpho_hf_onchain.py — реальный HF Morpho Base по цепи (p_liq, приз, --block); сверка книги с цепью](reference_morpho_hf_onchain_script.md)
- 🎯 [Конкуренция солверов Atlas: закрытые ставки, побеждает наибольшая успешная; инвентарные (73% премии) сильнее продающих (мы); выигрываем крупные cbBTC → §11 стратегии](reference_atlas_auction_competition.md)
- **Atlas/SVR справочник** → `.claude/ATLAS.md` — адреса, metacall, экономика ~3%, is_atlas; Alchemy stale-replica bug report (отправить!)
- [🔴 Base: eth_call@pending = снимок раз в 5 блоков у всех узлов (≤04.10) …](reference_base_eth_call_pending_snapshot.md)
- [🔴 Base: нативные токены (код 0xEF, cbZEC) — форк Foundry бессилен, eth_call+blockOverrides; фиды Dual …](reference_base_native_token_and_feed_params.md)
- 🔴 [Base: cutoff Dual 10→30 с с ≈04.11 19–20 UTC (apply T+16) без CutoffTimeSet; CUT30 .env 05.11 15:40](reference_base_dual_cutoff_30s.md)
- 🔴 [Base Aerodrome CL: ещё фабрики 0x9cb22058/0xade65c38 — глубокие пулы; b5b не видел до NF 05.11; сверять с DexPaprika](reference_base_aerodrome_new_cl_factories.md)
- 🔴 [Base validity tx (Cobalt): base_sendRawTransactionValidity → ✅ ТОТ ЖЕ блок за триггером 23/23 (проба VT 05.11) — пути 2/6/хвост 1 в обход N+2; ревью 06.11 `608792f2` LIVE 00:49](reference_base_validity_transactions.md)
- 🔴 [Moonwell WETH/cbBTC/cbXRP: новые обёртки на быстром прокси — цена в T+0 без Atlas, платный с T+0; код считает их Dual и опаздывает (06.11)](reference_moonwell_dual_proxy_not_atlas_gated.md)
- 🔴 [Tenderly WS 13.11 отдал newHeads ЧУЖОЙ цепи (№65.5M) → ложная голова Denim заморозила оракулы 40 мин; фиксы HJ 8f649d60 + HJ2 89bc2b1e (chainId на WS); «стоят без ошибок» → grep DENIM catchup на номера](reference_tenderly_ws_wrong_chain_heads.md)

## Feedback — общие баг-уроки 10–11.2026
- 🔴 [Стенд доказывает только рынок, который моделирует: деньги у границы HF=1 и при Binance≠Aave …](feedback_stand_must_model_money_market.md)
- 🔴 [Прод-SQLite: одна выборка по индексу и сравнение локально](feedback_prod_sqlite_single_indexed_select.md)
- 🔴 [anvil-форк: --max-persisted-states (иначе 27 ГБ/80 мин), НЕ --prune-history (форк встаёт) …](feedback_anvil_fork_fills_disk.md)
- 🔴 [sqlite3 .backup на живой БД прода не завершается и грузит ядро …](feedback_sqlite_online_backup_live_db.md)
- 🔴 [Фича «включена» ≠ работает: проверять строки в данных прода; тест с подменой входа маскирует баг](feedback_enabled_feature_must_produce_rows.md)
- 🔴 [auto mode блокирует запись/чтение прода — сразу просить выйти из auto mode (Shift+Tab) и подтверждать](feedback_auto_mode_blocks_prod_writes.md)
- 🔴 [Метрика приёмки обязана печататься в ОБОИХ сравниваемых состояниях](feedback_metric_only_exists_in_the_state_it_judges.md)
- 🔴 [Фантомный импорт: ссылка есть, модуля не было никогда](feedback_phantom_module_imports.md)
- 🔴 [Ссылка на функцию — это токен, а не слово; но строковый литерал = вызов](feedback_dead_code_reference_is_a_token.md)
- 🔴 [Аудит файлов не ловит формулы](feedback_audit_files_vs_formulas.md)
- 🔴 [Фолбэк обязан стоять ДО вердикта, а не в точке переподключения](feedback_fallback_must_precede_the_verdict.md)
- 🔴 [RPC проверять методами самого пути, с прод-машины и на его каденции (soak ≥10 мин)](feedback_probe_the_path_not_the_chain_id.md)
- 🔴 [Перенос через границу: спрашивать «кто заполняет то, что он читает»](feedback_cross_process_who_fills_what_it_reads.md)
- 🔴 [systemd EnvironmentFile не срезает хвостовой комментарий, dotenv срезает](feedback_systemd_environmentfile_eats_inline_comments.md)
- 🔴 [Замер сразу после рестарта ≠ замер; сокеты по пиру врут](feedback_measurement_discipline_steady_state.md)
- 🔴 [Heartbeat — утверждение о ПОЛНОТЕ доставки, а не «я жив»](feedback_heartbeat_is_a_completeness_claim.md)
- 🔴 [Реплей реверта: ответ узла авторитетен только если он ПРО КОНТРАКТ](feedback_replay_rpc_failure_is_not_a_verdict.md)
- 🔴 [Арб по дельтам ловит LP-менеджеров Aerodrome/агрегаторы/CoW — квитанцию лидера открывать (29.10, рынок Base ×3–4 завышен)](feedback_delta_arb_catches_lp_managers.md)
- 🔴 [RPC-ответ без ошибки ≠ полный ответ — три тихие потери данных за день](feedback_rpc_silent_truncation.md)
- 🔴 [«Поток жив» ≠ «поток работает» — паралич проверять py-spy, не is_alive()](feedback_web3_lock_deadlock_liveness_vs_alive.md)
- 🔴 [Сбой RPC ≠ отрицательный ответ: проверка-приговор обязана иметь три исхода](feedback_transient_rpc_error_must_not_be_a_verdict.md)
