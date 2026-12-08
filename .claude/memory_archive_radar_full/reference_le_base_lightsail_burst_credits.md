---
name: reference-le-base-lightsail-burst-credits
description: "le-base-44 (Lightsail large_3_0) — burstable: при нуле кредитов CPU режется до ~30%, steal 13–42%, loop/лента хуже ×4; 26.10 ~12:00 – 27.10 ~18:00 UTC кредиты были 0"
metadata:
  node_type: memory
  type: reference
  originSessionId: 010969f6-ac41-4491-8a04-aca34fbf91c2
  modified: 2026-10-29T06:49:48.068Z
---

le-base-44 = Lightsail `large_3_0` (2 vCPU, $44) — burstable. Метрики: `aws lightsail get-instance-metric-data --instance-name le-base-44 --metric-name BurstCapacityPercentage|BurstCapacityTime|CPUUtilization` (локальный aws CLI работает; метки времени в выводе — локальные +3). История steal — `sar -u -f /var/log/sysstat/saDD` на сервере (10-мин средние).

**Факт 28.10:** кредиты 0 с 26.10 ~12:00 до 27.10 ~18:00 UTC → CPUUtilization ровно 29–30%, steal (sar) 13–19% в среднем, до 42%. При этом loop max/мин p50 664 / p90 1139 мс, handled p90 452, LOOP_STALL 1739/ч. С кредитами (27.10 21:00–28.10 14:40, до правок GIL): 172 / 262 мс, handled 133, 130/ч. Баланс: CPU в среднем 24–28% (ниже ~30% базы) → кредиты +~1%/ч; 26.10 было 30–36% → выгорели.

**How to apply:** сравнение «до/после» на le-base — только на окнах с кредитами > 0 (иначе троттлинг выдаётся за эффект правки — так ошибся в отчёте аудита GIL 28.10). Рост CPU (новый перебор, пролив) = риск снова выйти в 0. Альтернатива — бандл `c_large_1_0` (2 vCPU, 4 GB, $42): то, что он не burstable, НЕ проверено. См. [[project-le-base-hy-transmit-gil-2026-10-28]].

**Почему вообще Lightsail (29.10 владелец помнил иначе — «там нет кредитов»):** неверно, ВСЕ планы Lightsail burstable. Переехали 27.09 ради цены и трафика (3 ТБ в цене против $0.09/ГБ на EC2, тот же регион) — `liquidation_engine_base/docs/2026-09-26_VIRGINIA_COST_PLAN.md`, риск «burstable без unlimited» там записан. Без кредитов — Ohio c8g.medium (фиксированная производительность), запасной Linode. При вопросе — напоминать это, а не соглашаться.

**Сторож LIVE 28.10 19:01 UTC:** `scripts/lightsail_credit_watch.py` → на сервере `~/probes/bin/`, cron */5, лог `~/probes/lightsail_credit/cron.log`, состояние `state.json`. API Lightsail (SigV4 на stdlib) BurstCapacityPercentage: пуши при 15/5/0%, ✅ при ≥20%, тренд %/ч и «до нуля ≈N ч»; steal из /proc/stat ≥10% два замера подряд → 🔴. Ключ — копия локального `ec2-temp-test` (решение владельца; права неизвестны, IAM у ключа нет) в `~/probes/lightsail_credit/aws_credentials` (600).

**18.11 кредиты снова 0 (≈19:05 UTC), steal 50%:** CPU бота 22→49 с/мин с 16.11 23:07 (MCV4) и дрейф вверх без выкладок. Сделано: MCV выкл (20:25), SVC `c27a9326` 20:45 (кэш оценки пыли Moonwell, hit 89%), MRB `8c75eafb` 21:02 (перепись Morpho одной транзакцией + COUNT; цикл refresh 12.6→2.1 с), MVN `cbe87c28` 21:07 (кэш «целей нет» mw_vt). Мерить CPU по потокам: /proc/PID/task/*/stat (utime+stime) + имена из `py-spy dump` (`~/probes/pyspy/bin/py-spy`, отдельный venv); comm у всех потоков «python3». Не трогали без потерь: morpho_attack (живой HF 12k позиций/8 с), oracle_logs (275 ротаций/ч по 429 → TLS), v5_pools (обёртки web3).

**20.11 MCN (14:24 UTC, `789b5b6d`):** после выкладок дня (MC1 + MW-RL race_legs) машина 34–35%, кредиты 28% −0.8%/ч → `mw_cv_scan` (9 с/мин из 31) получил кэш отрицательного исхода (TTL 60 с) + `MW_CV_SCAN_SEC=6`: сканер 2.8 с/мин, бот 25.5 с/мин, машина ≈25%. Урок: каждый новый расчёт на кандидата в скане (race_legs) умножается на ~75 позиций × частоту скана — мерить потоки после выкладки, а не ждать сторожа.

**20.11 V5E (15:29 UTC, `4747a7ce`):** TLS-рукопожатия (новый поток/провайдер на запрос) 25%→5% активного CPU, ABI web3 11%→<1%; машина ≈35% (13 UTC) → ≈25% (16:15–16:45). 🔴 Метод: сумма по /proc/PID/task теряет умершие потоки (одноразовые Thread/ThreadPoolExecutor в `with`) — мерить /proc/PID/stat процесса + py-spy record (доли), не сумму потоков. Новые места с `threading.Thread(...)` или `Web3(HTTPProvider)` на каждый запрос = новое TLS (web3 7 кэширует Session по потоку+URL внутри провайдера).
