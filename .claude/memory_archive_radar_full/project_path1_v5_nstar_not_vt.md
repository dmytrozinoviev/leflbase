---
name: project-path1-v5-nstar-not-vt
description: "Путь 1 (v5 по таймеру t(N*)−0.30 на KEY_1/KEY_3) НЕ переведён на validity tx — решение 05.11; N* без разлока и хвост закрывает пачка V6 (VT6). Пересмотреть по данным nstar_miss/landed_late"
metadata:
  type: project
---

05.11.2026 решено: выстрелы v5 пути 1 остаются на таймере (t(N*)−0.30, `SVR_NO_UNLOCK_NSTAR=1`), на validity tx не переводим.
Те же цели раунда в N* без разлока и за metacall закрывает пачка V6 (`V6_SKIP_TOP=0`) через VT6: условие разлока с продлением,
за 10 блоков до N* — замена на block ≥ N*, tip 20% призов ([[reference-base-validity-transactions]]).

**Why:** (1) KEY_1/KEY_3 общие с путями 4/5 и Moonwell — условная tx держит nonce до 15 с, отозвать можно только заменой с tip выше;
(2) логика разлока пути 1 (MR meta_reorder, atlas_took, откат сверху вниз) перекладывает nonce — с уже отправленной условной tx так нельзя;
(3) выигрыш мал: таймер и так в N* (`nstar_match` 129/147 на 05.11), порядок в N* решает tip.

**How to apply:** переводить путь 1 на VT только если по данным после Denim растут `nstar_miss` / `landed_late` в `[SVR_SHOT] stats`,
и только с ОТДЕЛЬНОЙ полосой под путь 1 (иначе вернутся пункты 1–2). Капитал полос — главный рычаг в N* (конкуренты 04.11: 4.5–14 gwei).
Связано: [[project-base-denim-2026-11-05]], [[project-base-own-node-n-plus-1]].
