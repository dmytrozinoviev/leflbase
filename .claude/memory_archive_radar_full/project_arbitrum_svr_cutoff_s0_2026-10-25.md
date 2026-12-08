---
name: project-arbitrum-svr-cutoff-s0-2026-10-25
description: Arbitrum Aave таймерный выстрел к cutoff SVR — S0 ❌ ($224/мес), владелец решил делать; S3 код a3264c01, S4 тень 05:29, 🔴 БОЕВОЙ (on) с 25.10 07:29 — TS2 f2e46743
metadata:
  type: project
---

25.10.2026 S0 по `liquidator_market_analysis/arbitrum/2026-10-24_SVR_CUTOFF_TIMED_SHOT/README.md` §0 (коммит b398b949).
- cutoff-сегмент = 85% открытого Aave Arbitrum за 90 дн, но $1 276/90 дн; медиана июл–сен $224/мес < $300; эпизодов ≥$1k/сутки — 2 (05.06, 26.06) → СТОП, S1–S5 не начаты.
- Метод: триггер искать по HF (блок F, blockOverrides.time), НЕ по залогу/долгу события — 24.10 случай 1 открыл раунд AAVE другого залога.
- Победители cutoff опаздывают на 1 блок от F чаще всего (39/75); конкурент 24.10 шлёт серию tx, 5/7 ревертов ≈$0.1.
- Повторный скан: `scripts/s0_cutoff_scan.py` на Hetzner (~1.5 ч).

- 25.10 владелец решил реализовать вопреки гейту; S2 разбор 24.10 (README §0b, 9a2fdbae): окно apply не стреляло — depth guard (HF после 0.99983) и мультизалог (раунд AAVE). S3 остановлен: воркер НЕ написан; флаги `ARB_SVR_TIMED_SHOT*` в config.py — заготовка, кодом не читаются. Недоделки — README §0c (4ddc0dcb).

- 25.10 05:29 UTC S3 ✅ + S4 тень LIVE: `workers/svr_timed_shot.py` (`a3264c01`, тег prod-2026-10-25-TS), `.env` ARB_SVR_TIMED_SHOT=shadow, бэкап backups/2026-10-25_TS/. Метка timed_hf = `_sweep_ok` в гейтах + sim-обход окна apply; HF после — Multicall3 + blockOverrides.time=T за 1 с до T. Приёмка — по событию (строки `[TIMED_SHOT] would` + `verify taken ts=T+k`); Детали — README §0d/§0e.

- 25.10 07:29 UTC владелец: «в боевой режим» → TS2 f2e46743 (тег prod-2026-10-25-TS2), .env ARB_SVR_TIMED_SHOT=on (бэкап backups/2026-10-25_TS/.env.bak_shadow). Cancel теперь различает «уточнение apply_ts ±1 с» (¾ отмен, у окна свой план) и «разлок Atlas −28 с»; CAND_MAX 600 кусками по 200 (с Ohio ≈300 мс). README §0e.

**Why:** владелец хотел реализовать выстрел по таймеру к cutoff; гейт рынка до кода.
**How to apply:** состояние — README §0d (не §0c); флаг рабочий (off/shadow/on). Открыто: дрейф часов Ohio↔секвенсер (SEND_OFFSET 20 мс — допущение), серия выстрелов. Связано: [[project-arbitrum-recheck-2026-10-22]].
