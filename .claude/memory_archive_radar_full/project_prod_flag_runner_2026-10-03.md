---
name: project-prod-flag-runner-2026-10-03
description: "Раннер флагов на Ohio (/opt/radar-ops, radar-ops.timer) с 03.10 — правки .env по плану, автооткат, TG; S2 окна 2b через него; N5b не готов (317 у края)"
metadata:
  node_type: memory
  type: project
  originSessionId: bb6e6692-d95e-4643-8080-7d713f36420e
  modified: 2026-10-03T13:01:54.104Z
---

С 03.10 12:58 UTC на Ohio работает **раннер флагов**: `/opt/radar-ops/flag_runner.py` (из git `liquidation_engine_v3/ops/`),
`radar-ops.timer` тикает раз в минуту, активный план — `/opt/radar-ops/plan.json`, состояние/итоги — `/opt/radar-ops/state/<plan>/`
(`state.json`, `results.jsonl`, `<step>/env.before`). Стоп-кран — `touch /opt/radar-ops/STOP`. Установка/новый план —
`ops/install.sh plans/X.json [--arm]`. Документ: `liquidation_engine_v4/docs/2026-10-03_PROD_FLAG_RUNNER.md`.

Первый план `W2b_env` / шаг S2 (MIN_PROFIT=10, FEED_IP_DIVERSITY, VERDICT_URLS publicnode+pokt) — not_before 14:06 UTC 03.10.

N5b: 317 замкнутых ETH-позиций с HF<1.05 ($134M) держали бы seed-путь на потолке → N5c `07c3c544` (порог clamp((HF−1)·1e4, 0.25, 60) с)
выкачен 03.10 13:50 (W2c, флаг off); план раннера `W2b_env` = S2 → CLOSED (`ARB_CORR_ETH_CLOSED=true`, 24 ч, откат при seed rpc > 2100/10м).

Стенд N2/N8 — временный EC2 `i-050ab71ea2b257b18` (c8g.2xlarge, 3.142.45.161, SG sg-0f063021bfd9b9e5a), **сам удаляется 21:17 UTC
03.10** — забрать `~/drill_l3/report_N*`, `metrics_N.txt`, затем удалить SG. Корень «SIGKILL ноутбука» — утечка anvil 1.5.1
(~29 МБ/блок), нужен anvil ≥ 1.8.4. N2 — режим прокси `--lie-neg pokt`. На стенде `pkill -f` из ssh убивает свою сессию —
останавливать только `./stop_drill.sh` отдельной командой.

**Why:** владелец не хочет вручную ждать и делать рестарты; раннер ловит регрессии, пользу доказывает только событие
([[feedback-acceptance-by-event-not-timer]]).

**How to apply:** флаговые шаги — новым планом через раннер, не руками; перед рестартом руками проверить `flag_runner.py status`
(не ломать идущий шаг). Код — по-прежнему только `deploy.sh`. Стенд N2/N8 — нужна машина (Hetzner CX23 bezpeka не годится).

**Проба N2 (Ohio 03.10 17:09–21:09, /tmp/n2_state.jsonl, разбор 04.10):** 21 разлок со сдвигом цены (13 ARB, 3 WETH). @0 мс:
Chainstack ok12/STALE_STATE5/lag4 (p50 24 мс), publicnode ok12/lag9/STALE 0 (26 мс), pokt ok3/STALE11/lag7 (32 мс). @150 мс CS и PN
21/21 ok (pokt там не спрашивали). Прод сейчас (CONFIRM_NEG off): ложный отказ 2/21 — оба Chainstack STALE на WETH; pokt первым
не пришёл ни разу → сегодня вердикт не решает, но при N2 он «подтверждатель» на старом состоянии (свежий ответ pokt = STALE в 11/14).
Расходится с N4-2 («Chainstack 0 STALE из 7»). Симуляция N2 on: CS+PN — ложных 0, fail-open истинных отказов 8/21 (второй узел lag);
с pokt — fail-open 2, но pokt подтверждает отказы протухшим состоянием. Предложение: VERDICT_URLS=RPC_PUBLICNODE; N2b (код) —
неподтверждённый отказ переспросить через +150 мс вместо fail-open.

**04.10 07:13 UTC — окно W2d:** код `f0b2b9d9` (N2b, `ARB_VERDICT_RECHECK_MS`, по умолчанию 0), тег `prod-2026-10-04-W2d`, откат — тег W2c.
CLOSED принят владельцем досрочно (15 ч без регрессий, событий нет), флаг остаётся; `W2b_env` в state — CLOSED `applied`, не трогать.
Активный план — `W2d_env`: VERDICT (`ARB_RPC_VERDICT_URLS=RPC_PUBLICNODE`, 120 мин) → N2 (`CONFIRM_NEG=true` + `RECHECK_MS=150`, 24 ч)
→ NORETRY (24 ч). Док: PROD_FLAG_RUNNER §10. Перед деплоем посреди шага — `touch /opt/radar-ops/STOP`, иначе смена PID = откат шага.


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🟢 [Раннер флагов Ohio: код с 05.10 10:22 W3a (prod-2026-10-05-W3a); план W2d_env VERDICT ✅ → N2 ✅ (05.10, без событий) → NORETRY с 05.10 10:33; деплой посреди шага — сперва STOP](project_prod_flag_runner_2026-10-03.md)
