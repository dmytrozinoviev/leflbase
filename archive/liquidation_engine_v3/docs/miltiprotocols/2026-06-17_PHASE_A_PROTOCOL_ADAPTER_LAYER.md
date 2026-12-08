# 2026-06-17 — Фаза A: слой ProtocolAdapter (мультипротокольная абстракция)

> **Статус:** ✅ ВЫПОЛНЕНА и задеплоена на Ohio. Aave байт-идентичен, suite зелёный, движок LIVE.
> **Контекст:** пивот на DIRECT-рынки (`liquidator_market_analysis/arbitrum/STRATEGY_DECISION.md`).
> Один движок + слой адаптеров; хот-пасс (sniper/broadcast/wallet/kill-switch/RPC/Timeboost)
> протокол-агностичен и переиспользуется 100%. Протокол-специфика — за 4 швами `ProtocolAdapter`.

---

## Что буквально сделали за сессию

### A0 — скаффолд абстракции (additive, 0 изменений рантайма)
- `core/adapters/base.py` — `ProtocolAdapter` (ABC): швы `make_fetcher` / `fetch_positions` /
  `compute_hf` / `liq_trigger_price` / `build_calldata` / `try_execute`; identity
  (`contract_address`, `operators`, `primary_account`, `pool_operators`); `LiqCalldata` dataclass.
- `core/adapters/aave_adapter.py` — `AaveAdapter` (адаптер №1, strangler-fig): **делегирует** в
  существующий боевой код (`AavePositionsFetcher`, `decision_worker._build_liq_calldata`,
  `sniper_gates._try_execute_aio`), ничего не переписывает. `oracle_gate_kind="aave_svr_apply"`.
- `core/adapters/registry.py` — реестр: `init_adapters()` / `get_adapter(pos.protocol)` /
  `get_adapter_for(pos)` / `assign_operators()`. Ленивый bootstrap в `get_adapter`.
- `cache/position_cache.py` — слот `Position.protocol` (default `"aave"`).
- `config.py` — `SUPPORTED_PROTOCOLS=["aave"]`, `PROTOCOL_CONTRACTS`, `PROTOCOL_OPERATOR_KEYS`
  (per-protocol private keys из env `<PROTO>_OPERATOR_KEY_N`; Aave = `PRIVATE_KEY`+`OPERATOR_KEY_1..4`).

### A1 — routing fetch + calldata через адаптер
- `decision_worker` (3 call-site) + `position_breakdown_worker` (1) → `get_adapter_for(pos).build_calldata(...)`.
- breakdown fetcher-конструкторы (3) → `get_adapter("aave").make_fetcher(w3)` (ротация RPC остаётся в breakdown).
- `main.py` зовёт `registry.init_adapters()` на старте.
- Сигнатура `build_calldata` = 1:1 с `_build_liq_calldata` → Aave байт-идентичен.

### A2 — per-protocol trigger-gate dispatch
- `adapter.try_execute(borrower, pos, *a, **kw)` — «прогнать триггер-гейт протокола и выстрелить».
  AaveAdapter делегирует verbatim в `sniper_gates._try_execute_aio` (fn-ref кэширован).
- `sniper_loop._scan_loop` (4 call-site) → `get_adapter_for(pos).try_execute(...)`.
- **Граница:** `_scan_loop` = протокол-агностичная точка диспетча; `sniper_oracle`
  (pre_event/oracle-poll/CEX-fire, `oracle_confirmed`) оставлен прямым = Aave-Chainlink-домен
  (не-Aave туда не попадает, у каждого протокола свой oracle-воркер). Батч `liquidateManyBalancer` не тронут.
- **Решение:** oracle-гейты 10–16 (≈40 ранних return на общих локалах) НЕ резали физически —
  риск без 2-го протокола; шов на уровне диспетча. Aave-gate остаётся реализацией AaveAdapter.

### A3 — per-protocol fire-lanes (изоляция nonce)
- Адаптер: `primary_account` (shared-`execution_state`, только Aave = `PRIVATE_KEY`) +
  `pool_operators` (op_pool-линии = все кошельки минус primary). `registry.assign_operators`
  детектит primary по адресу `PRIVATE_KEY`.
- `sniper_loop._pick_protocol_lane(pos, idx)`: Aave idx0→None(primary)/idx>0→KEY1..4 RR
  (**байт-идентично** legacy `_pick_lane`, проверено idx 0..6); не-Aave → только свои op_pool кошельки
  (никогда не Aave primary). `hot_main` регистрирует non-aave `pool_operators` в op_pool.

### Провижининг Compound/Morpho (on-chain + env)
- 8 кошельков (Compound-1..4, Morpho-1..4) — приватные ключи сверены с адресами.
- `addOperator()` на `0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70` (FlashLiquidatorProtocol,
  owner=Ohio) — выполнено owner-tx с паузой движка (safe nonce), verified `operators()=True`.
- Ключи дописаны в **серверный** `.env` append-блоком (НЕ scp — scp затёр бы server-only
  `ARB_RPC_RECEIPT`; бэкап `/opt/radar/.env.bak-20260617`). Затем серверный `.env` стянут локально → local==server.

---

## Контракты (проверено on-chain)
| Контракт | Адрес | Назначение |
|---|---|---|
| FlashLiquidator **v19** | `0x4bb56F8D05fF653c630838505BCB093f06be853d` | Aave (main, ACTIVE). Compound/Morpho в нём НЕТ. |
| FlashLiquidatorProtocol | `0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70` | Compound OP=6/13, Morpho OP=8, Euler OP=7. owner=Ohio. |
| (старый протокол-деплой) | `0xc0f5EB89DAd55c7560424bDEc1Ed335423F4FFaE` | более ранний, тоже наш — не используется |

`abi/FlashLiquidator.json` (6 мая) УСТАРЕЛ, но hot-path кодирует хардкод-keccak-селекторами
(`analysis/calldata_encoder.py`), а json грузит только `tg/bot.py` для `withdrawETH` → безвредно.

## Проверка
- Локальный venv (`liquidation_engine_v3/venv`, исключён из деплоя): `import main` ОК, pytest **223 passed / 2 failed**.
- 2 fail = pre-existing `TestHappyPath::test_live_mode_*` (фикстура `gates_open` локально не пробрасывает `SNIPER_DRY_RUN`); доказано stash-ем на чистом HEAD. Baseline.
- На сервере (prod-venv): `import main` ОК, pytest 223/2 идентично, `[ADAPTERS] registered 'aave' pool_lanes=[KEY1..4]` в логе после рестарта.

## Грабли / уроки
- **`systemctl start` на уже-активном сервисе = no-op** → крутился старый `main.py` без `init_adapters`.
  Нужен **`restart`**; проверять строку `[ADAPTERS]` в логе как маркер нового кода.
- **`.env` исключён из деплоя** (`--exclude='.env'`) — менять на сервере отдельно; scp всего файла
  опасен (server-only `ARB_RPC_RECEIPT`) → дописывать блоком.

---

## Что дальше — Фаза B (Compound)

Перед реальным firing не-Aave в `_scan_loop` нужно:
1. **per-protocol `contract_addr`** — сейчас в `_scan_loop` глобальный Aave-контракт; TX не-Aave
   должна идти на `adapter.contract_address` (+ presign/`to` per-protocol).
2. **protocol-tagged discovery** — тег протокола в `borrowers_queue` → breakdown зовёт
   `get_adapter(borrower.protocol).make_fetcher` (сейчас хардкод `"aave"`).
3. **CompoundAdapter** — fetch (Comet getUserData), gate (Comet price feed), calldata
   (absorb+buyCollateral, OP=6/13), фабрика в `registry._FACTORIES`, добавить `"compound"` в `SUPPORTED_PROTOCOLS`.
4. **Газ** на 8 кошельков (сейчас ≈0 ETH).

Далее: Фаза C (Morpho, OP=8, пилот для Base Morpho), D (Fluid feasibility-спайк), E (Fluid-адаптер).
