---
name: index-archive-feedback-old
description: Архив строк feedback из MEMORY.md (узкие/устаревшие уроки, перенесены 09.11)
metadata:
  type: reference
---

- 🔴 [Пределы бесплатных DEX-источников](feedback_dexscreener_30_pair_cap.md)
- 🎯 [Высокая ставка фандинга = метка неликвидности, а не возможность](feedback_high_funding_equals_illiquidity.md)
- 🎯 [«Гап» CEX vs mid-цена DEX = комиссия пула, а не возможность](feedback_mid_gap_equals_pool_fee.md)
- 🔴 [Поток-репортёр умер молча и унёс 2ч41м замера](feedback_silent_reporter_thread_death.md)
- 🔴 [У Alchemy исчерпана месячная квота — платный RPC не нужен, бесплатные быстрее в 1.6-2.5×](feedback_alchemy_quota_exhausted_free_rpc_faster.md)
- 🔴 [Деплой Ohio: `--delete` + `--exclude='.env'` сносит серверные backups/ с копиями .env](feedback_rsync_delete_eats_server_backups.md)
- 🔴 [v3: db/ — Python-пакет, не данные; исключать только db/*.db*](feedback_db_dir_is_python_package.md)
- 🔴 [Деплой le-base исключал cache/ — это ИСХОДНИКИ, замороженные с 12.08](feedback_le_base_deploy_excluded_source_cache.md)
- [slot0(): UniV3 = 7 значений, Aerodrome SlipStream = 6](feedback_slot0_shape_differs_univ3_slipstream.md)
- [🔴 «Prod-hardened» ≠ «везде»: util_monitor строил Web3 на каждый поллинг](feedback_egress_no_easy_wins.md)


## Вынесено из MEMORY.md 02.12
- 🔴 [Длительный процесс — сразу писать время ожидания (≈N мин, до ЧЧ:ММ) и как оценено (23.11)](feedback_announce_wait_time.md)
- 🔴 [Ожидание через `until ! pgrep -f X` виснет — pgrep видит сам цикл; ждать по строке лога/маркеру (23.11)](feedback_wait_loop_pgrep_self_match.md)
- 🔴 [Tx на цепи — сначала «что / с какого кошелька / сколько $», потом --go (16.11 деплой V3)](feedback_onchain_cost_before_send.md)
- 🔴 [Условные tx — всегда со стражем; не снимать защиту ради охвата без спроса (16.11 LS1G)](feedback_guards_everywhere_no_paid_misses.md)
- 🔴 [RPC: холодные — бесключевые первыми, бесплатные ключевые только запасом (не в голове, без прилипания), ключи под потолком; горячие — ключи/Ankr (02.11)](feedback_rpc_keys_fallback_only_cold.md)
- 🔴 [Новый искусственный отказ (потолок/гейт) — прогнать через все классификаторы ошибок потребителей (02.11 RBC)](feedback_new_error_must_match_consumer_classifiers.md)
- 🔴 [Новый ключ RPC ≠ ёмкость: только с потолком RPC_BUDGET и знанием, кто ест (02.11)](feedback_new_key_is_not_capacity.md)
- 🔴 [MORPHO_PATHS.md / MOONWELL_PATHS.md держать актуальными — обновлять в той же сессии при выкладке/.env/статусах путей (01.11)](feedback_keep_paths_docs_current.md)
- 🔴 [Base: пополнение выжженной полосы исполняет застрявшие tx пролива (pending=latest их не видит; 29.10 ≈0.0016 ETH)](feedback_topup_releases_frozen_pool_txs.md)
- 🔴 [Тесты с подменённым RPC не ловят ошибки web3 — дымовой старт против живого узла до деплоя (13.10)](feedback_mocked_rpc_tests_miss_web3.md)
- 🔴 [Moonwell/le-base — только общее дерево Radar/, worktree не создавать; 14.10 mw-moonwell влита ff, Radar-wt-mw удалён](feedback_moonwell_separate_branch.md)
- 🔴 [Пробы: сужать кандидатов, без буфера, разбор досрочно — R5б 17 ч→48 мин (13.10)](feedback_probe_speed_candidate_set.md)
- 🔴 [Пробы: платный Ankr прода не использовать; 🔄 21.11 исследования arb_engine_base — свой Ankr-ключ в arb_engine_base/.env (11.10/21.11)](feedback_no_paid_ankr_research.md)
- 🔴 [Новые рынки: малое ядро сразу боевое, без этапа наблюдения (11.10)](feedback_no_observer_mode_go_live.md)
- 🔴 [Капитал: $1 000 сразу — нет; свой капитал допустим по лестнице бумага → $100–200 → по результату (27–28.10)](feedback_no_1000_capital_new_directions.md)
- 🔴 [Исследования — в папке Radar, коммит в текущую ветку; research-ветки и worktree нет (11.10)](feedback_research_commits_to_research_branch.md)
- 🔔 [Напомнить включить MORPHO_RBF_ENABLED](feedback_remind_enable_morpho_rbf.md)
- 🔴 [Деплой le-base: rsync --delete сносит backups/ и data/*.json(.gz) — exclude backups/ + data/svr_oracle_feeds.json.gz, P data/*.json.gz, P data/*.json, -c](feedback_le_base_rsync_delete_backups_data.md)
- 🎯 [ALS 07.11: деньги вне Atlas — только в «провалах» Atlas (после Denim 1/26, 2325 $8.4k); одиночные — только с условием на borrowShares (бесплатный опцион), 1 tx на полосу](project_als_atlas_failure_singles_2026-11-07.md)
- 🔴 [arb_engine_base: фикс причины авто-стопа выложен → STOP снимать сразу, не ждать (23.11)](feedback_clear_stop_after_fix.md)
