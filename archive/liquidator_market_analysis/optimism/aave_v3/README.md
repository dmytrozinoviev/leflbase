# Optimism Aave v3 — SVR/OEV-трейс (Фаза 6)

Слой C: измерить долю OEV-рекаптура и реальный catchable take.

- **Вход (tx-лист + gross):** `../../../strategy_expansion/optimism/aave/aave_op_liq.json`
- **Pool:** `0x794a61358D6845594F94dc1DB02A252b5b4814aD`
- **strategy_expansion gross:** $712k/90д ($9.46M/год, ÷6 Base Aave), 130 callers/год.
- **Приор: вероятно НЕ captured** — Atlas/SVR на Optimism **НЕ задеплоен** (Фаза 0,
  `_oev_registry/registry.md`). Бонус ещё у ликвидаторов, но поток мелкий. Проверить
  только альт-канал Pyth Express Relay (низкий приор). Трейс подтвердит.
- **Метод:** код 1:1 с `arbitrum/aave_v3/scripts/`, сменить chain/EntryPoint/RPC на OP.

> Статус: ⬜ не начато. План — `../../SVR_EXPANSION_PLAN.md`.
