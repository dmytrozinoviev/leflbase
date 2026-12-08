# le-base — движок ликвидаций для Base (в разработке)

> ⚠ **11.10.2026: история.** Precheck рынка Base (август). Движок с 14.08 — `liquidation_engine_base/`, прод —
> `.claude/VIRGINIA.md`. Фраза «самого движка ещё нет» ниже — на 04.08.

> **Статус: précheck пройден (2026-08-03), самого движка ещё нет.** Эта папка
> будет домом для боевого движка под Base — по аналогии с
> `liquidation_engine_v3/` для Arbitrum. Прежде чем писать код исполнения,
> сделали то, что НЕ сделали перед Arbitrum: факт-проверку рынка (объём
> заёмщиков + захвачен ли бонус монополистом/OEV) для каждого протокола.

## Почему это отдельная фаза

На Arbitrum мы построили движок под Aave, опираясь в основном на gross-поток
ликвидаций — и только потом (см. `liquidator_market_analysis/arbitrum/aave_v3/
FINDINGS.md`) обнаружили, что **96–99% бонуса забирает в казну Atlas/SVR**,
а серчерам достаётся единицы процентов. Для Base решили не повторять это:
сначала измерить (1) сколько реально активных заёмщиков на каждом протоколе
прямо сейчас, (2) захватывает ли похожий монополист-релей бонус так же
жёстко — и только потом браться за код.

## Что сделано

📄 **[`docs/PRECHECK_BASE_2026-08-03.md`](docs/PRECHECK_BASE_2026-08-03.md)**
— главный документ: census заёмщиков (Aave RAW **92,746** / Morpho **31,516** /
Compound **1,570**), **on-chain liveness re-check** (§1.3, 2026-08-04 — Aave
**66.4% живых** (61,624, zombie-доля — артефакт монотонного счётчика в
Aave-субграфе), Compound/Morpho **~100% живых**, обе census-схемы уже отдают
live-состояние) + Layer C проверка захвата (Aave Base captured лишь на
**8.6%** бида vs 96% на Arbitrum; Morpho Base практически НЕ captured —
**0.1%** Atlas-маркеров на 7,668 tx). **Вывод: тезис "строить под Base"
подтверждён фактически, причём для Aave даже сильнее** — подтверждённых живых
заёмщиков (61,624) в ×2.4 больше, чем подтверждённых активных на Arbitrum
(25,953). Morpho — приоритет (крупнейший пирог, ~100% живой, чистый от OEV),
Aave — почти бесплатный add-on на той же инфре, Compound — самый мелкий из
трёх (единственный, где Arbitrum больше Base), но без единого зомби в census.

## Структура

```
le-base/
├── README.md                          ← этот файл
├── docs/
│   └── PRECHECK_BASE_2026-08-03.md    ← главные выводы précheck
└── research/                          ← скрипты и сырые данные précheck (read-only анализ, не движок)
    ├── census/                        ← перепись активных заёмщиков (subgraph/blue-api) + on-chain liveness re-check
    │   ├── aave_base_census.py
    │   ├── morpho_base_census.py
    │   ├── compound_base_census.py
    │   ├── liveness_check.py          ← §1.3: Multicall3 debt>0 чек (zombie-prune метод из liquidation_engine_v3)
    │   └── rpc_pool.py                ← ротация бесплатных Base RPC + Alchemy fallback
    ├── oev_capture/                   ← детект монополиста/OEV-рекаптура (Layer C)
    │   ├── aave_base_bid_scan.py
    │   └── morpho_base_route_scan.py
    └── data/                          ← кэш снимков (в .gitignore имеет смысл добавить, если много весит)
```

## Смежные документы (контекст, откуда мы пришли)

- `../strategy_expansion/README.md` — исходный gross-поток research по всем
  сетям/протоколам, включая Base (раздел 7).
- `../liquidator_market_analysis/base/{aave_v3,morpho_blue,compound_v3}/
  README.md` — методология Layer C (SVR_EXPANSION_PLAN Фазы 4-6), обновлены
  по итогам précheck.
- `../archive/market_map_2026-08/` — **более широкий, многочейновый слой 0**: TVL-ранжирование
  ВСЕХ lending-протоколов на ВСЕХ чейнах (не только Base) — воронка для поиска
  следующего рынка после Base, тем же методом (дёшево ранжируем → дорого
  проверяем только лучших кандидатов).

## Дальше

1. Закрыть Compound Base census (застрял на нестабильных индексаторах
   community-субграфа — см. п.1 "открытые хвосты" в précheck).
2. Решить архитектуру движка: с нуля под Base или форк `liquidation_engine_v3`
   с новым `ProtocolAdapter`-слоем под Base RPC/EntryPoint/контракты (тот же
   паттерн, что `AaveAdapter`/`CompoundAdapter`/`MorphoAdapter` на Arbitrum).
3. Инфраструктура: сервер у Base-секвенсера (flashblocks 200ms — другая модель
   latency, чем Timeboost/Kairos на Arbitrum), деплой FlashLiquidator на Base,
   RPC-карта.
