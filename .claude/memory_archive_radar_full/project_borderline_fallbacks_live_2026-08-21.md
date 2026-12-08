---
name: project-borderline-fallbacks-live-2026-08-21
description: "v3 Ohio — два послабления гейтов включены через .env 21.08.2026, проверить результат 22.08.2026 (запрос и критерии внутри)"
metadata: 
  node_type: memory
  type: project
  originSessionId: b2cc3fa1-071e-4c29-b315-186977efc930
  modified: 2026-08-21T11:27:22.307Z
---

**2026-08-21** на Ohio включены два on-chain fallback'а в цепочке гейтов v3. **Проверить
результат 2026-08-22** — пользователь явно просил вернуться к этому.

## Состояние прода (в git НЕ выводится — это `/opt/radar/.env`, дефолты в `config.py` другие)

```
DEBT_BORDERLINE_VERIFY_ENABLED = True    # дефолт кода: true
DEBT_BORDERLINE_BYPASS_SVR     = True    # дефолт кода: false ← включено вручную
DEBT_BORDERLINE_MAX_WS_LEAD_MS = inf     # дефолт кода: inf (было 100.0 до 21.08)
CORR_BORDERLINE_VERIFY_ENABLED = True    # дефолт кода: false ← включено вручную
GATE_SKIPS_RETENTION_DAYS      = 30      # было 7
```

Бэкапы: `/opt/radar/backups/2026-08-21_p1p2p3/` (`.env.bak`, `.env.pre_corr.bak`, `*.py.bak`).
Откат любого — флаг в `false` + `sudo systemctl restart radar`, по отдельности.

## Что проверить

```sql
SELECT COALESCE(path,'?') p, revert_category, COUNT(*) n
FROM executions WHERE timestamp >= '2026-08-21' GROUP BY 1,2;
```

- `path_d` = debt-side fallback, `path_c` = corr-side, `path_e` = коллатеральный
  (добавлен позже 21.08, **флаг на проде ещё не включён** — см.
  [[project-three-borderline-fallbacks-2026-08-21]]). Пути разведены специально, чтобы
  реверты послаблений были атрибутируемы.
- **success=1 по любому из путей** → фиксы окупились, движок снова стреляет (не стрелял
  с 2026-07-30 22:01).
- **серия `not_liquidatable`** → сужать `_BORDERLINE_HF_TTL` (5.0s в `sniper_gates.py`) —
  это единственное реальное окно риска, — а НЕ выключать путь целиком.
- `not_liquidatable` kill switch не кормит (исключён из `MAX_CONSECUTIVE_REVERTS` и из
  технического daily loss, FIX-2.5).

Замер сразу после включения: corr-путь ожил за 3 минуты (7 `corr_borderline_verify_pending`
+ 1 `corr_borderline_onchain_not_liq`), debt-side за сутки до этого — ноль строк.

## Контекст

Полный разбор — в репозитории, читать оттуда, не по памяти:
`liquidation_engine_v3/docs/fixes/2026-08-21_REVIEW_DEBT_BORDERLINE_FIX.md` (Части 4-5) и
`..._PUMP_MISSED_LIQUIDATIONS_DEBT_BORDERLINE_FIX.md` (редакция 2). Коммиты `e01a5fb1`,
`9505f17d`, `3ddaf796`, `2e841565`, `6aaed708`.

Экономический фон, влияющий на интерпретацию: за 30.07-18.08 весь оспоримый (не-Atlas)
рынок дал $11 ожидаемого профита — **пустые `executions` в тихие дни это норма, а не
симптом**. Судить об эффекте фиксов можно только по волатильному окну.
См. [[project-atlas-net-economics]], [[feedback-core-principle]].
