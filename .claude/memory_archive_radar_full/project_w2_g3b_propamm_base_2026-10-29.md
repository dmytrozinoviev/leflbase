---
name: project-w2-g3b-propamm-base-2026-10-29
description: "W2 G3b ч.1 (29.10) — prop AMM Base открыты для прямого вызова, но ≈60% объёма = арб 3–4 зрелых операторов (≈$1.5–1.8k/сут); E1 ❌, E2 ❌ до Denim; для W1 — prop AMM-арб ≈40% тела S8"
metadata:
  node_type: memory
  type: project
  originSessionId: 3e6c9fee-ff37-46fa-b5d6-72c06d641628
  modified: 2026-10-29T12:52:47.171Z
---

G3b часть 1 (29.10, с Mac, окно 2 ч): Tessera `0x5555…9E3e`, Metric V1 (фабрика `0x2a53…2f32`, 150 пулов), ElfomoFi `0xf0f0…5f73`, BaiBai `0x98c1…FBa` — все пускают прямой своп без белого списка (проверено `eth_call` со state override; BaiBai — по докам, поправка к g02). $74.7M/сут, ≈60% — арб серчеров (`0xb1c78ef9`/ключи `0x8888…`, `0x72d76b97`/`0x3333…`, `0xf0ee6200`); маржа ≈1 bps, ≈$1.5–1.8k/сут на всех, лидеры платят 10–16k ревёртов/пустых tx в сутки. Контракты новые (25/28.10), операторы — с ≤21.10 (ротация контрактов). E2 пуст: Metric ≈13 обновлений цены/блок (150 ключей), BaiBai ≈3/блок, TTL 8 с. Ключей S7 нет. Отчёт `new_directions/r2_windows/w2_growth/reports/g03b_2026-10-29_propamm_base.md`.

**Why:** закрывает обе якорные зацепки G2 (prop AMM, Robinhood) — W2 остаётся без кандидата; S8 эти арбы уже видит (хопы по `Transfer`), prop AMM-арб ≈40% чистого тела Base 28.10.

**How to apply:** часть 2 (PnL раннером) не запускать — данные есть в S8 `contracts_base.json`. Для W1/С7–С8 prop AMM-арб — первый кандидат на сдвиг после Denim; пометка prop AMM-tx в s8_daily — решение владельца. Дальше W2: G3 газ-сканер или ранний выход (решение владельца). Связано: [[project-w2-growth-propamm-robinhood-2026-10-29]], [[project-s8-atomic-arb-base-arb-2026-10-28]], [[feedback-delta-arb-catches-lp-managers]].
