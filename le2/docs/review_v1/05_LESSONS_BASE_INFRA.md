# Ревью v1 · 05 · Сеть Base, уроки, RPC, инфраструктура, lec как скелет

Срез ревью 08.12.2026. Источники: память (`index_feedback.md`, `index_reference.md`, `index_infra_rpc.md`, feedback_*,
reference_*), `.claude/RPC_MAP.md`, `.claude/ATLAS.md`, `docs/2026-08-14_BASE_MORPHO_LIQUIDATION_GAS_AND_RACE_MODEL.md`,
`docs/2026-09-27_RPC_REVISION.md`, `docs/fixes/2026-11-10_FULL_REVIEW_POUR_READINESS.md`, `docs/fixes/2026-11-13_FULL_REVIEW/`,
`new_directions/r2_windows/w1_denim/reports/`, `liquidation_engine_core/`. Всё, кроме `.claude/` и памяти, — в `archive/`.

## 1. Сеть Base на декабрь 2026

**Тайминги (Denim, mainnet с 05.11.2026 18:00 UTC, блок 53556127):**
- блок каждые 200 мс, флешблоков нет (WS `mainnet.flashblocks.base.org` закрыт 19.11);
- `block.timestamp` в секундах (5 блоков на секунду), миллисекунды — RPC-поле `timestampMs`;
- газ блока ≈40M, на tx ≤16.7M; min base fee 0.005 gwei, denominator 125 → base fee растёт в 10 раз быстрее по времени;
- окно приёма в блок T: [T−0.435; T−0.235] с; заголовок N у быстрейшего публичного узла (publicnode) ≈T(N)−0.025, приём
  в N+1 закрывается в T(N)−0.035 → **реакция через RPC — только N+2, у всех** (`project_base_own_node_n_plus_1.md`,
  `w1_denim/reports/s01, s03, s04b`);
- TWAP UniV3/Slipstream — одно наблюдение в секунду (`reference_univ3_oracle_one_obs_per_second.md`).

**Мемпула нет:** `newPendingTransactions` и `txpool_*` пусты; `pending` = последний блок (`s10` §1). `eth_call@pending`
до Denim — снимок раз в 5 блоков. Правило: решения только по `latest`.

**Порядок:** строго по tip (Sepolia: 16 исключений на 34k блоков). Бэкраны — в тот же блок за целью. Победители вне
Atlas: tip = весь баланс EOA ÷ малый gasLimit (500–1300 gwei при 230–700k). Узел проверяет `gasLimit × maxFee` + L1 data
fee → **потолок ставки обратно пропорционален лимиту газа**; лёгкий контракт поднимает потолок.

**Validity tx (Cobalt):** `base_sendRawTransactionValidity` на `mainnet-sequencer.base.org`; предикаты storage/balance/
nonce/block_number; верхняя граница по блоку обязательна; окно mainnet 15 с (в документации 60). Условие проверяется
внутри блока; 05.11 23/23 сразу за триггером; невключённая бесплатна; страж внутри блока работает (16.11, 2/2). На nonce
одна условная tx; замена — только с большими tip и maxFee. Нестабильно: 22.11 исполнялось 5–10% («ok» при приёме ≠
исполнение); удержание зависело от maxFee (0.75 → 0, ≥1.0 → 16/16); 02.12 решал tip, порог ≈1.6–1.8 gwei и плавает →
**мерить автоматически раз в час**. Бэкранеры стоят сотнями ключей, одна цель на ключ; у части — непубличный вход
(Blink `partialPendingTransactions`). (`reference_base_validity_transactions.md`, `reference_base_validity_pool_maxfee.md`, `s10`, `s11`.)

**Atlas/SVR:** все основные USD-фиды Base — DualAggregator; цена применяется после разлока (`SecondaryRoundIdUpdated` в
metacall, EntryPoint `0x583dcfef…`) или по cutoff. Cutoff поднят 10 → 30 с около 04.11 без события → **мерить по цепи**.
Задержка разлока после transmit: p50 13, p95 25 блоков (до Denim). Доля Atlas 80% → 99.5%; ставки 80–89% премии;
инвентарные перебивают продающих. Moonwell: прокси Dual отдают раунд в T+0; платный разлок с T+0, бесплатно ≈T+50 блоков.

**Как увидеть оракул раньше:** мемпула нет; через RPC — newHeads WS publicnode + getLogs AnswerUpdated/Transmit → N+2.
В блок transmit/разлока — только заранее поставленной условной tx: предикат на `answer(R+1)` = `keccak(R+1, 12)` OCR2, на
бит разлока Dual (слот 0xD, бит 80 ≥ R) или `block ≥ N*`. Свой узел на p2p — шанс на N+1 не доказан, $200–500/мес.

## 2. Топ-30 уроков → правила v2

**Исполнение**
1. Tip от премии по оракулу ($18.6k) при реальном выходе DEX $55 → −0.221 ETH → ставка и minProfit от выхода на состоянии после metacall.
2. Каждая tx цепочки считала ёмкость роутера от нетронутых пулов → ёмкость маршрута общая на блок, вычитать чужие продажи.
3. Наш газ 2.6–2.9M (MW) и 446k–1M (V7) против 1.0–1.8M и 241k → лёгкие контракты, сайзинг в движке.
4. Страж на borrowShares, а не на выход свопа → газ списан → страж на всё, что делает tx убыточной.
5. Одиночки без стража — владелец остановил → любая новая tx по умолчанию со стражем; снять — только решением владельца с ценой в $.
6. Выстрел в N\*−1 → `MorphoSkipped` с газом → для SVR tip не выше нужного, чтобы встать за триггером.
7. Удержание validity-пула меняется за сутки → автозамер порога по исполнению, а не по приёму.
8. Суточный стоп $150 выключал путь посреди пролива → лимиты убытка на событие.

**Nonce и пул**
9. Ложный страж головы держит все nonce за ней → одна цель на EOA, много EOA.
10. Дыра nonce (SVR_SHOT и снайпер на одной полосе) → единый аллокатор nonce на полосу, сверка только с цепью.
11. Пополнение выжженной полосы исполнило застрявшие tx → перед пополнением чистить очередь заменой nonce.
12. Ручной перевод с ключа полосы съел nonce стоящей VT2G → ручные tx только с отдельных ключей; движок ресинкует сам.
13. Повтор той же tx при незакрытом nonce: тот же хеш, «ok», не встаёт → каждая проба с новым ключом/nonce.
14. Tip под 100% баланса без L1 fee → insufficient funds → резерв ≥5% и L1 fee в бюджете.
15. Займ полосы под gov под одним замком с `allocate` (GBL) → образец для v2.

**RPC**
16. Разовый 429 навсегда пометил фид «не SVR» → три исхода OK/NEG/FAIL; FAIL — не вердикт.
17. `receipt_timeout` до ротации узла → фолбэк до вердикта.
18. Новый ключ сгорал тем же потоком (Chainstack #2 за 48 ч, Infura за полдня) → суточный потолок и счётчик на ключ.
19. Свой «daily cap» не узнан классификаторами, тик Moonwell падал 58 мин → общий тип «квота», тест на все классификаторы.
20. Tenderly WS отдал головы чужой цепи, oracle-луп стоял 40 мин → `eth_chainId` на каждом WS, отбрасывать скачки головы.
21. Пустой «успешный» ответ (Tenderly getLogs, батчи Chainstack/Infura, dRPC ≈3% логов) → полнота по эталону, недостача = исключение.
22. blastapi — getLogs ≤10 блоков, publicnode — ≤10 адресов → потолки диапазона и адресов на узел в конфиге.

**Данные**
23. Confirm на `latest`/`pending` до transmit отсекал живые цели (30.08: $4.9k) → confirm по цене выстрела: state override агрегатора (как в lec).
24. «Блок = 2 с» зашито → время блока только через base_time с якорем от цепи.

**Деплой и эксплуатация**
25. `rsync --delete` сносил `backups/` и `data/`; деплой исключал пакет `cache/` → сухой прогон, exclude `.env*`/`backups/`/`data/`, деплой из тега.
26. systemd `EnvironmentFile` не срезает `# коммент` → `.env` без хвостовых комментариев, один парсер.
27. Стоп/рестарт в пролив (44 с + 90 с) — мимо $7.8k + $15.9k; unattended-upgrades рестартили → тёплый старт за секунды, needrestart в blacklist.
28. Deadlock пула `morpho_confirm` (вложенные запросы), web3 на Ohio висел 4 суток → без вложенных ожиданий, сторож exit 3 → systemd.
29. GIL: подпись ждала 89 мс за перебором 5124 кандидатов; без coincurve 6.5–31 мс; web3 ABI и TLS на запрос → coincurve с проверкой, без web3, keep-alive, тяжёлое вне hot-потока.

**Деньги и безопасность**
30. Owner `0x567E…` — EIP-7702 (ETH с gas 21000 откатывается); кошельки извне не пополняются; перед tx называть сумму → прибыль owner'у отправляет контракт; на сервере только ключи операторов.

## 3. RPC

Правило владельца (02.11): горячий путь — лучшие узлы, ключи законны; холодный — бесключевые первыми, ключевые запасом
по остатку бюджета, без «прилипания». Ankr — нигде (с 22.11). Платный Alchemy — нет (Flashblocks WS сжёг 27–31M CU/сут).

| узел | роль / ограничения |
|---|---|
| publicnode | лучший newHeads/logs WS (первый в 99%); HTTP требует User-Agent; ≤10 адресов в getLogs; 403 под нагрузкой |
| blastapi | getLogs ≤10 блоков |
| Tenderly | бывает на блок позади; была чужая цепь в WS |
| `mainnet.base.org` | общий лимит на IP; тяжёлые — 2 подряд, потом 429 |
| `mainnet-sequencer.base.org` | только отправка |
| dRPC public | хвост бесключевых |
| Chainstack | ключ, ≈90k вызовов/сут, без архивных логов |
| Infura ×3 | ≈25k/сут на ключ |
| dRPC-key | free plan выгорает за минуты |
| Zan | ≈1 с на вызов, только хвост |

Мёртвые: Lava, 1rpc, Nodereal, BlockPI, BlockReq, Thirdweb, Dwellir, AllThatNode, Tatum, GetBlock. Архивное состояние
бесплатно: drpc, base.org, blastapi, Tenderly.

Бюджет: прод ≈15 HTTP/с; на ключах после оптимизаций ≈1.2/с (до — ≈5/с, ключи сгорали за 48 ч). 4-Гц поллер = 345k
вызовов/сут; «на каждый блок» ×10 после Denim. Для v2: одна голова из newHeads; один объединённый getLogs по всем
оракулам; счётчик «узел × поток × метод» с первого дня; newHeads не на ключевых/кредитных WS (Zan выжгли 430k сообщений/сут).

Свой узел — пока нет: N+1 не доказан, $200–500/мес; пересмотреть, если по цепи кто-то стабильно садится в N+1 без
условных tx. Тот же блок даёт validity tx.

## 4. Инфраструктура

- Секвенсер и bootnode'ы Base — AWS us-east-1: TCP <1 мс; Ohio 9.4–10 мс; Ashburn 1–2.3 мс; Hetzner EU +117 мс.
  Перед Cloudflare один вход — `mainnet-sequencer`.
- История: EC2 t3.micro → Lightsail small → `large_3_0` (2 vCPU burstable, база 30%, $44). При нуле кредитов CPU
  режется до 30%, steal 13–50%, циклы ×4, скан 4.5 с (−$26.7k 21.11). Все планы Lightsail burstable, кроме `c_large_1_0`.
- Выключение 29.11: CPU отдали арбу; тот на `c_large_1_0` (c5.large, $42, 5 ТБ). c5.large в 1.6 раза быстрее `large_3_0`;
  EC2 c8g.large в 2.7 раза, но трафик $80–110/мес.
- **Минимум v2:** не-burstable 2 vCPU в us-east-1 (`c_large_1_0` $42 или `c_xlarge_1_0` $84 на двоих с арбом);
  Python 3.12 + coincurve; без Postgres (журнал + снимок, как lec); TG только IPv4 (по v6 висло 8%); needrestart выкл;
  трафик 7–25 ГБ/сут.

## 5. lec как скелет

lec ≈6.8k строк без тестов и tools, тесты 2.0k, контракт `AaveLiquidatorV5.sol` 546 (le-base ≈86k, 50 воркеров,
62 сервиса, 847 ENV).

| часть | строк | что |
|---|---|---|
| `core/` | ≈1.27k | config 226, rpc 252, sender 76, wallet 89, codec 67, multicall 41, journal 53, tg 156 + tg_bot 135, smoke 178 |
| `main.py` + `commands.py` | ≈970 | Engine, 16 TG-команд |
| `triggers/chainlink_ocr` | ≈785 | pending, decode, override, detect, feeds |
| `adapters/aave_v3` | ≈1.8k | book, hf, shot, liquidator, canary, preflight |
| реплеи и форк-стенды | ≈1.3k | приёмочные прогоны |

Архитектура: один процесс на сеть, `networks/<net>/network.toml`; без web3 (сырой JSON-RPC + `eth_abi`); без БД (книга
в памяти + `book.json.gz`, `journal.jsonl`). Потоки: книга по блокам · голова + pending · обнаружение → выстрел (один
исполнитель) · аудит каждого блока (полнота transmit, «почему не мы») · трекер квитанций с отменой застрявших nonce ·
сторож exit(3) · heartbeat-полнота · TG. Kill — `/pause` или `data/STOP`. Деплой `deploy.sh` (сухой, `--go`, `--tag`).
LIVE на Hetzner `pylnist`.

**Переносится почти как есть:** `core/rpc.py` (OK/NEG/FAIL, фолбэк до вердикта, карантин 429, spread); sender, wallet
(nonce + coincurve), codec, multicall, journal, tg, tg_bot, smoke; сторож, heartbeat, канарейка, сверка с рынком, deploy;
`triggers/chainlink_ocr/decode.py` и `override.py` (цена из calldata transmit, HF под подменой агрегатора одним
`eth_call` — правильный confirm, урок 23); `local_check` (HF за 1 мс), `feeds.py` (фиды с цепи).

**Переписать под Base:** триггер (на Gnosis transmit виден в pending, на Base мемпула нет → newHeads + getLogs (N+2) и
главный путь — validity tx со стоящими условными tx, продление ≈13 с, страж, одна цель на EOA); модель SVR/Dual (N\*,
cutoff по цепи, разлок — из le-base `validity_tx.py`, `base_time.py`, `v6_batch.py`); адаптеры Morpho и Moonwell; лёгкие
контракты; модель выхода DEX после metacall; аллокатор EOA-полос с автозамером порога validity-пула.
