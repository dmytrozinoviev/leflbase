---
name: project-le-base-hy-transmit-gil-2026-10-28
description: le-base аудит GIL 28.10: HY/HY2 (путь 2), FT (on_round не в потоке ленты), SEQ-MW, HY-MW, HL (кэш checksum, фоновый лог) LIVE 15:23; HL-OL 8d772b58 LIVE 18:09; HY-BG 14727198 LIVE 18:38
metadata:
  type: project
---
28.10 14:18 cbETH: подпись `prep=94/5ms` (89 мс ждала GIL за перебором 5124 кандидатов cbBTC) → мы кадр 4, победитель кадр 3 с tip НИЖЕ нашего. База с 26.10: wall p90 272 мс при CPU 9 мс, 38% раундов ждали >30 мс.
HY `b548eac9` + HY2 `30d49a66` LIVE 28.10 14:54 UTC: `services/hot_prep.py` окно enter/leave (кэп 150 мс), уступка в `_morpho_dispatch`, `_morpho_preconf_fire`, перед отбором кандидатов. Флаг `SVR_TRANSMIT_HOT_YIELD`. Бэкап `backups/pre_HY_20261028_144059/`.

**Why:** проигрыш пути 2 был не только ставкой (баланс полос), но и временем реакции.
**How to apply:** приёмка — сутки строк `transmit shadow-prep`/`signed`: wall−cpu p90 ≤ ~10 мс; если останется ожидание — следующие кандидаты: поток ленты (разбор кадра), MW-скан. Пути — `.claude/MORPHO_PATHS.md`; см. [[project-morpho-paths-mp-2026-10-27]], [[feedback-acceptance-by-event-not-timer]].

**28.10 15:23 LIVE `cb34a88b` (бэкап `backups/pre_AUDIT_20261028_152316/`):** FT — `on_round_async` (перебор Dual не в потоке ленты); SEQ-MW — MW с наступившим t_send сразу в seq_sender; HY-MW — платный/реактивный MW в окне HY, `prep=` в live signed; HL-CS — кэш `to_checksum_address` (51 мкс → 0.1; keccak был ~35k из 53k LOOP_STALL); HL-LOG — TeeLogger фоном; сэмплер LOOP_STALL больше не считает venv кадрами проекта.
Первые 25 мин (до → после): loop max/мин p50 267→134, p90 890→188; ≥100 мс/мин 6→1; лента handled p90 263→37; кадр после триггера busy p90 102→9.
**HL-OL `8d772b58` LIVE 18:09:02** (oracle_logs_loop в своём потоке — TLS ~250 мс уходит из hot loop; бэкап `backups/pre_HLOL_20261028_180841/`, откат `ORACLE_LOGS_OWN_THREAD=0`).
2.7 ч после `cb34a88b` (до HL-OL): loop max/мин p50 142 / p90 256 мс (26.10: 652/1054); handled p90 29 мс (было 233–354); checksum в LOOP_STALL 0. Выстрелов не было → SEQ-MW/HY-MW не проверены в бою. Chainstack 403 на receipt (43×). Остаток: фоновые потоки (лента, refresh-воркеры) окну HY не уступают — 36647 queue=89 мс.

**HL-OL итог (18:11–18:35):** LOOP_STALL с oracle_logs 0, ssl/socket 4 за 24 мин (было 64 за 2.7 ч); Traceback 0. Остаток — CPU гейта Morpho в loop на раундах cbBTC; 18:34:40 loop стоял 2.6 с одновременно с перебором svr_round cbBTC 5685 = 2573 мс (обычно ~60) — причина не установлена: гипотеза «конвой замков» опровергнута замером на прод-Python (**3.12.3**, не 3.11); кандидат — steal Lightsail (vmstat st≈10% в среднем с загрузки), не подтверждён.
**HY-BG `14727198` LIVE 18:38:47 (бэкап `backups/pre_HYBG_20261028_183810/`):** wait_if_hot(bg=True) в прогреве transmit и MW _candidates; потоки подготовки/event loop не ждут; сэмплер → `gil=` в строке transmit signed/shadow-prep. Повод: 36647/36651 подпись ждала GIL 52–92 мс при уступившем loop (2 из 10 раундов). Модель: 52→17 мс. Флаги SVR_TRANSMIT_HOT_BG / _SAMPLE.
**How to apply (HY-BG):** приёмка — строки `transmit shadow-prep/signed`: wall−cpu первой цели ≤ ~15 мс; `gil=` назовёт, кто ещё держит GIL. 2.6-с провал — смотреть, совпадает ли с steal/кредитами Lightsail.
**Поправка 28.10 18:55:** «до» 26–27.10 было под троттлингом Lightsail (кредиты 0) — [[reference-le-base-lightsail-burst-credits]]. Честная база (27.10 21:00–28.10 14:40, кредиты есть): loop max/мин p50 172 / p90 262, ≥100 мс/мин 2, handled p90 133, LOOP_STALL 130/ч, checksum 89/ч → после аудита 142 / 257, 1, **29**, 64/ч, **0**. Реальный эффект — лента/кадр transmit, checksum, вдвое меньше зависаний и ожидание GIL подписи; хвост loop p90 не изменился.
**ST `d5b4b986` LIVE 19:03:23 (бэкап `backups/pre_ST_20261028_190312/`):** LOOP_STALL/LOOP_LAG печатают `cpu=Xms/Yms steal=Z%`, прочие занятые потоки — всегда (пул без задачи — idle). Для провала 18:34:40 (2.6 с, кредиты 17%, steal 10-мин 6.5%, GC/malloc_trim не совпали по времени, замки опровергнуты).
ST первые минуты: процесс ≈25 с CPU/мин (≈21% машины), steal 2–4%. **How to apply:** при следующем провале ≥1 с читать `cpu=X/Y steal=Z%`: cpu≈Y → GIL у нашего потока (`other:`), steal высокий → гипервизор, оба низкие → блокировка/ввод-вывод.
