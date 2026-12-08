# Фаза 0 — Реконка OEV/SVR-реестра (слой A)

Дешёвый первый проход: даёт **приор по всем рынкам сразу**, до дорогого трейса.

## Что собрать

1. **SVR-фиды Chainlink** по чейнам Arbitrum / Base / Optimism — какие активы
   имеют SVR-вариант фида (отдельный aggregator). Источник: docs.chain.link/data-feeds/svr-feeds + on-chain.
2. **Atlas EntryPoint адреса** per-chain:
   - Arbitrum: `0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1` (известен)
   - Base: ⬜ найти
   - Optimism: ⬜ (SVR на OP не заявлен — ожидаем отсутствие)
3. **Альт-OEV-системы**: Pyth Express Relay, Redstone OEV — EntryPoint'ы, если есть.

## Выход

`registry.md` (или `.json`) — матрица `<чейн> × <актив/протокол> → есть ли SVR-фид
+ EntryPoint`. Это приор для фаз 2–6: где приор «captured» — трейс подтверждает;
где «свободно» — трейс ищет catchable take.

> Статус: ✅ **готово (2026-06-16)** — результаты в [`registry.md`](./registry.md).
> Кратко: Atlas EntryPoint Base `0x583dcFef0D…9B77` / Arb `0x8ad1aE9D…86C1`;
> на Optimism Atlas НЕТ (структурно вне SVR); второй канал — Pyth Express Relay
> (Base Morpho через Re7). План — `../SVR_EXPANSION_PLAN.md`.
