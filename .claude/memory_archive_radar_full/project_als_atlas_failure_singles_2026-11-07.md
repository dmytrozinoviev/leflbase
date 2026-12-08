---
name: project-als-atlas-failure-singles-2026-11-07
description: ALS 10 сут — деньги вне Atlas только в раундах «провала» Atlas (после Denim 1 из 26, 2325 $8.4k); одиночные по долевой ставке без условия — минус, с условием на borrowShares — бесплатный опцион
metadata:
  type: project
---
Проба ALS 07.11 (`liquidator_market_analysis/base/morpho_blue/ALS_atlas_leftovers_singles_2026-11-07.md`, сервер `~/probes/als10_20261107_0619/`): 10 сут Morpho Base — Atlas $834k, за metacall $96.8k (почти всё до Denim), после Denim за metacall $12.9k, из них 2325 $8.4k. Победители за metacall ставят 60–193 gwei.

**Why:** одиночные VT6 без условия после Denim дают ≤ $0 без 2325 (пустые посадки по 60–100 gwei); с условием validity tx «borrowShares ≥ гасимой доли» (слот keccak(borrower·keccak(id·2))+1, младшие 128 бит, сверено 8/8) невзятая tx не включается — газа 0. Ликвидации частичные — условие «> 0» не работает.
**How to apply:** одиночные вернуть только как VTS2 с условием на долг, по 1 tx на полосу в раунд (nonce-цепочка: невключённая голова блокирует хвост), баланс полосы ≥ лимит × maxFee — капитал по лестнице [[feedback-no-1000-capital-new-directions]]. Блок Base после Denim ≈ 0.2 с — окна в пробах считать по timestamp, не «дни × 86400/2».

**VTS2 LIVE 07.11 07:53 (`6c2b99be`, `V6_VTS2_ENABLED=1`):** пачка V6 топ-5 последней tx VT6, условие на долг цели №2; цель V6 в SWEEP_TARGETS 0.25 (владелец: новых денег не будет). Выигрыш начинается с баланса V6 ≥ 0.2 ETH; приёмка — `vt placed … vts2:` и `vt result landed` с её nonce.
