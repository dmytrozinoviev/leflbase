---
name: project-mw-gov-lane-manual
description: Путь 8 Moonwell governance — 20.11 GBL (полоса взаймы за 45 с до ETA из всех свободных операторов V2, COST_PCT 0.8 дефолт) ✅ LIVE 20.11 12:08 cbc592cd; ручной scripts/mw_gov_lane.sh — запасной (MOONWELL_GOV_BORROW=0)
metadata:
  node_type: memory
  type: project
  originSessionId: baa45385-7655-470c-be53-3c771b9810a0
  modified: 2026-11-09T18:43:47.688Z
---

С 09.11 у `MW_GOV_FIRE` нет полос: KEY_1/KEY_3 в `OP_POOL_EXCLUDE`, KEY_2 = `MW_VT_LANE` (MVT, не governance), KEY_4 = `V6_LANE`. Без вмешательства — `[MW_GOV_FIRE] skip: нет полос`.

Решение владельца 09.11: на каждое событие governance вручную отдаём KEY_4 (выключаем V6) и поднимаем `MOONWELL_GOV_FIRE_COST_PCT` 0.5→0.8, после «✅ Исполнено» — откат.

**Why:** governance — крупнейший класс Moonwell (≈$87–180 за событие); владелец хочет выигрывать, а не пропускать; конкурент голова блока ~2.6 gwei.

**How to apply:** при пуше «🏛 В очереди / ⏰ Скоро governance» с тенью ✓ и флешем > $0 — напомнить владельцу и запустить `scripts/mw_gov_lane.sh on` не позже ETA−4 мин; после «✅ Исполнено» — `scripts/mw_gov_lane.sh off` (сначала `status`: нет ли ещё близкого ETA). COST_PCT > 0.9 не ставить (пачка может опустеть). Процедура и журнал событий — `.claude/MW_GOV_LANE.md`. Замена кодом — отдельная `MOONWELL_GOV_LANE`. Первое событие 09.11 18:45: исполнили сами #2 блока ETA, пачка 3/24, ≈$84.9 − газ $38.1 = нетто ≈ +$47; конкурент с tip 3.7 gwei встал #3 → выиграли временем; коммит e47b2d2b. Код 9224c4bb (MGT хвост nonce+1 tip 0.3 gwei, MGL лог выпавших, MGA V2=наш) — ✅ LIVE 09.11 19:01:37 (бэкап backups/pre_MGT_20261109_190057/); приёмка — `tail signed` на следующем событии. Календарь 400 сут (09.11): постановки Вс/Пн вечером UTC → исполнение Пн/Вт 16–24 UTC; денежных 6/61 (с 28.09 каждые 1–3 нед. $80–170, 15.02 фид $185k); конкуренты tip 2.6–2.95, бот Moonwell 0xa000881b 1.5 — `.claude/MW_GOV_LANE.md` § Календарь. Связано: [[project-key1-off-mvt-margin-2026-11-09]], [[project-disabled-until-capital-2026-11-09]].

**20.11 GBL (решение владельца: кошелёк под governance не морозить):** движок сам занимает самую богатую свободную полосу-оператора V2 за 45 с до ETA (только при жертвах), nonce — только пути 8 до ETA+30 с, потом возврат; пуши «🏛/⏰» с готовностью полосы. На 20.11 с 10:00 без займа полосы НЕТ (MOONWELL_OWN_LANES пуст) → событие ушло бы в skip. Операторы V2 — только KEY_1–4. ✅ LIVE 12:08:27 cbc592cd, бэкап backups/pre_GBL_20261120_120806/; приёмка по событию: `[MW_GOV_FIRE] borrow … lane=` → signed → release. Детали — `.claude/MW_GOV_LANE.md` § GBL.
