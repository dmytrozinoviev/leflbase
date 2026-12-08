---
name: reference-univ3-oracle-one-obs-per-second
description: "UniV3/Slipstream Oracle.write — не чаще 1 наблюдения на секунду block.timestamp: при суб-секундных блоках (Base Denim 200 мс) буфер TWAP сжимается ≤×2, не ×10; Aerodrome dynamic fee при OLD → надбавка 0"
metadata:
  type: reference
---

`Oracle.write` выходит без записи, если `last.blockTimestamp == block.timestamp` — ключ по секунде, не по блоку. На цепях с блоками короче секунды (Base после Denim 05.11.2026, 200 мс) наблюдений не больше 1/с → покрытие буфера падает максимум ×2 против 2-секундных блоков; окна TWAP в секундах не меняются. Проверено 29.10 на Base Sepolia (пул 0x9226…26ce: два свапа в одну секунду — одна запись).

Aerodrome Slipstream `DynamicSwapFeeModule` / `DynamicSwapFeeHook` (главные потребители `observe()` на Base) — `try/catch`, при ошибке динамическая надбавка 0, свап не ломается.

Связано: [[project-r2-windows-2026-10-28]], [[project-base-denim-2026-11-05]].
