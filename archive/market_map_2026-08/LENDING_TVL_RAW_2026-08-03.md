# Lending — RAW TVL по всем протоколам × чейнам (снимок 2026-08-03)

> **Слой 0 воронки поиска рынка** (обсуждение 2026-08-03, после précheck `le-base/docs/PRECHECK_BASE_2026-08-03.md`). Идея: не строить движок "вслепую" под один чейн/протокол (как вышло с Arbitrum Aave — 96% бонуса съедает SVR), а сначала широко и дёшево ранжировать ВСЕ lending-рынки везде, потом уже фильтровать и только для выживших гонять дорогую проверку (census заёмщиков + монополист/OEV — метод из `le-base/research/`).

**Источник:** публичный DefiLlama API `https://api.llama.fi/protocols`, category `"Lending"` — тот же набор, что показывает https://defillama.com/protocols/lending (НЕ HTML-скрейпинг страницы, структурированный JSON). CDP-протоколы (MakerDAO/Sky и т.п.) — **отдельная категория DefiLlama, сюда НЕ входят** (другая модель ликвидации/риска, см. `strategy_expansion`).

**Скрипт:** `scripts/fetch_defillama_lending.py` (реран → обновит эту таблицу). **Сырой кэш:** `data/defillama_lending_raw.json`.

**Это ЕЩЁ НЕ отфильтрованный список.** Здесь нет: (1) отсева permissioned/RWA, soft-liquidation (LlamaLend-подобные), мёртвых/взломанных протоколов — это уже делали вручную для Arbitrum/Base в `strategy_expansion/README.md`, здесь его пока нет системно; (2) census активных заёмщиков; (3) проверки монополиста/OEV-рекаптура. Это **сырой вход воронки** — следующий шаг (Слой 1) наложит структурные фильтры, следующий за ним (Слой 2, дорогой) — census+OEV только для прошедших.

## Сводка

- Протоколов в категории Lending (DefiLlama): **632**
- Из них с ненулевым TVL хотя бы на одном чейне: **630**
- Уникальных чейнов с хоть каким-то lending TVL: **212**
- Строк протокол×чейн ниже: **1283**
- Суммарный TVL (сумма по всем строкам, protocol×chain): **$40.30B**

## Топ чейнов по суммарному lending TVL

| # | Чейн | Lending TVL (сумма по протоколам) |
|---|---|---|
| 1 | Ethereum | $23.85B |
| 2 | Base | $3.74B |
| 3 | Tron | $3.38B |
| 4 | Solana | $2.19B |
| 5 | Binance | $1.85B |
| 6 | Monad | $699.6M |
| 7 | Hyperliquid L1 | $688.8M |
| 8 | Plasma | $659.6M |
| 9 | Arbitrum | $642.8M |
| 10 | Avalanche | $342.2M |
| 11 | Sui | $312.4M |
| 12 | Robinhood Chain | $296.1M |
| 13 | Optimism | $223.2M |
| 14 | Polygon | $144.6M |
| 15 | Stellar | $138.7M |
| 16 | Cronos | $118.4M |
| 17 | X Layer | $84.5M |
| 18 | xDai | $81.0M |
| 19 | Flare | $78.3M |
| 20 | Stacks | $71.8M |
| 21 | Ink | $53.6M |
| 22 | Katana | $53.0M |
| 23 | Stable | $36.9M |
| 24 | Near | $34.8M |
| 25 | Mantle | $33.6M |

## Полная таблица — протокол × чейн, сортировка по chain TVL desc

| # | Протокол | Чейн | TVL на чейне | TVL протокола всего | # чейнов у протокола |
|---|---|---|---|---|---|
| 1 | Aave V3 | Ethereum | $11.44B | $13.92B | 22 |
| 2 | SparkLend | Ethereum | $3.62B | $3.62B | 2 |
| 3 | Morpho Blue | Ethereum | $3.52B | $7.54B | 41 |
| 4 | JustLend V1 | Tron | $3.38B | $3.38B | 1 |
| 5 | Morpho Blue | Base | $3.19B | $7.54B | 41 |
| 6 | Maple | Ethereum | $2.27B | $2.27B | 2 |
| 7 | Venus Core Pool | Binance | $1.04B | $1.05B | 8 |
| 8 | Kamino Lend | Solana | $1.04B | $1.04B | 1 |
| 9 | Compound V3 | Ethereum | $1.02B | $1.12B | 9 |
| 10 | Jupiter Lend | Solana | $913.5M | $913.5M | 1 |
| 11 | Lista Lending | Binance | $613.3M | $616.7M | 2 |
| 12 | Aave V3 | Plasma | $585.3M | $13.92B | 22 |
| 13 | Fluid Lending | Ethereum | $458.3M | $664.1M | 5 |
| 14 | HyperLend Pooled | Hyperliquid L1 | $439.7M | $439.7M | 1 |
| 15 | Aave V3 | Base | $416.6M | $13.92B | 22 |
| 16 | Aave V3 | Arbitrum | $409.9M | $13.92B | 22 |
| 17 | Aave V3 | Monad | $308.0M | $13.92B | 22 |
| 18 | Morpho Blue | Robinhood Chain | $295.9M | $7.54B | 41 |
| 19 | cap | Ethereum | $254.3M | $254.3M | 1 |
| 20 | Morpho Blue | Hyperliquid L1 | $236.3M | $7.54B | 41 |
| 21 | Aave V3 | Avalanche | $231.1M | $13.92B | 22 |
| 22 | Cooler Loans | Ethereum | $218.1M | $218.1M | 1 |
| 23 | Aave V4 | Ethereum | $210.9M | $214.8M | 2 |
| 24 | Dolomite | Ethereum | $198.2M | $237.7M | 7 |
| 25 | Euler V2 | Monad | $190.7M | $337.3M | 16 |
| 26 | EtherFi Borrowing Market | Optimism | $159.8M | $159.8M | 2 |
| 27 | Aave V3 | Binance | $156.0M | $13.92B | 22 |
| 28 | Blend Pools V2 | Stellar | $130.2M | $130.2M | 1 |
| 29 | NAVI Lending | Sui | $125.8M | $125.8M | 1 |
| 30 | Tectonic | Cronos | $118.4M | $118.4M | 1 |
| 31 | Aave V3 | Polygon | $117.4M | $13.92B | 22 |
| 32 | Fluid Lending | Arbitrum | $115.8M | $664.1M | 5 |
| 33 | Suilend | Sui | $106.3M | $106.3M | 1 |
| 34 | Euler V2 | Ethereum | $105.8M | $337.3M | 16 |
| 35 | Curvance | Monad | $95.6M | $95.6M | 1 |
| 36 | Compound V2 | Ethereum | $89.3M | $89.3M | 1 |
| 37 | Morpho Blue | Monad | $88.5M | $7.54B | 41 |
| 38 | Aave V2 | Ethereum | $87.9M | $109.2M | 3 |
| 39 | Benqi Lending | Avalanche | $86.6M | $86.6M | 1 |
| 40 | Aave V3 | X Layer | $84.3M | $13.92B | 22 |
| 41 | Loopscale | Solana | $84.2M | $84.2M | 1 |
| 42 | Fluid Lending | Plasma | $67.9M | $664.1M | 5 |
| 43 | Compound V3 | Arbitrum | $65.1M | $1.12B | 9 |
| 44 | Save | Solana | $65.0M | $65.2M | 2 |
| 45 | Zest V2 | Stacks | $62.9M | $62.9M | 1 |
| 46 | Curve LlamaLend | Ethereum | $60.4M | $61.5M | 4 |
| 47 | AlphaFi Lending | Sui | $54.2M | $54.2M | 1 |
| 48 | Tydro | Ink | $53.6M | $53.6M | 1 |
| 49 | Morpho Blue | Katana | $53.0M | $7.54B | 41 |
| 50 | Aave V3 | xDai | $50.6M | $13.92B | 22 |
| 51 | Project 0 | Solana | $49.0M | $49.0M | 1 |
| 52 | Morpho Blue | Flare | $46.1M | $7.54B | 41 |
| 53 | Flux Finance | Ethereum | $44.4M | $44.4M | 1 |
| 54 | Aave V3 | Optimism | $42.8M | $13.92B | 22 |
| 55 | Moonwell Lending | Base | $40.6M | $44.1M | 4 |
| 56 | Morpho Blue | Stable | $36.9M | $7.54B | 41 |
| 57 | Resupply | Ethereum | $35.7M | $35.7M | 1 |
| 58 | Rhea Lend | Near | $34.5M | $34.5M | 1 |
| 59 | Kinetic | Flare | $32.2M | $32.2M | 1 |
| 60 | marginfi Lending | Solana | $32.0M | $32.0M | 1 |
| 61 | TermMax | Ethereum | $30.9M | $32.7M | 9 |
| 62 | RealT RMM Marketplace V2 | xDai | $30.0M | $30.0M | 1 |
| 63 | MetalX Lending | Proton | $29.9M | $29.9M | 1 |
| 64 | Aave V3 | Mantle | $29.5M | $13.92B | 22 |
| 65 | Aave V3 | MegaETH | $28.4M | $13.92B | 22 |
| 66 | Hydration Lending | HydraDX | $27.3M | $27.3M | 1 |
| 67 | Vaulta REX | EOS | $25.3M | $25.3M | 1 |
| 68 | Morpho Blue | World Chain | $25.0M | $7.54B | 41 |
| 69 | Native Credit Pool | Ethereum | $23.7M | $39.7M | 7 |
| 70 | Morpho Blue | Tempo | $22.6M | $7.54B | 41 |
| 71 | Folks Finance Lending | Algorand | $22.3M | $22.3M | 1 |
| 72 | 40 Acres | Base | $22.0M | $25.2M | 3 |
| 73 | Morpho Blue | Arbitrum | $21.7M | $7.54B | 41 |
| 74 | Dolomite | Berachain | $21.4M | $237.7M | 7 |
| 75 | Compound V3 | Base | $19.6M | $1.12B | 9 |
| 76 | Fraxlend | Ethereum | $19.1M | $19.9M | 3 |
| 77 | Fluid Lending | Base | $18.9M | $664.1M | 5 |
| 78 | Euler V2 | Base | $18.1M | $337.3M | 16 |
| 79 | Dolomite | Arbitrum | $18.0M | $237.7M | 7 |
| 80 | Morpho Blue | Sei | $16.1M | $7.54B | 41 |
| 81 | Gearbox | Ethereum | $15.8M | $18.0M | 11 |
| 82 | Neverland | Monad | $15.5M | $15.5M | 1 |
| 83 | Fira | Ethereum | $14.9M | $14.9M | 1 |
| 84 | Twyne | Ethereum | $14.5M | $14.5M | 1 |
| 85 | Aave V2 | Polygon | $14.4M | $109.2M | 3 |
| 86 | Current | Sui | $13.6M | $13.6M | 1 |
| 87 | Vesu | Starknet | $12.9M | $12.9M | 1 |
| 88 | Liqwid | Cardano | $12.7M | $12.7M | 1 |
| 89 | Templar Protocol | Ethereum | $12.4M | $26.3M | 10 |
| 90 | Native Credit Pool | Binance | $11.5M | $39.7M | 7 |
| 91 | Alpaca Finance 2.0 | Binance | $11.1M | $11.1M | 1 |
| 92 | Scallop Lend | Sui | $10.8M | $10.8M | 1 |
| 93 | Aave V3 | Linea | $10.7M | $13.92B | 22 |
| 94 | Flying Tulip Lend | Ethereum | $10.3M | $10.7M | 2 |
| 95 | EVAA Protocol | TON | $10.2M | $10.2M | 1 |
| 96 | Capyfi | Ethereum | $10.1M | $10.1M | 3 |
| 97 | Vena Finance | Fluent | $9.5M | $9.5M | 1 |
| 98 | BEND | Berachain | $8.9M | $8.9M | 1 |
| 99 | Templar Protocol | Stellar | $8.4M | $26.3M | 10 |
| 100 | Compound V3 | Optimism | $8.2M | $1.12B | 9 |
| 101 | Echelon Market | Aptos | $7.7M | $9.3M | 2 |
| 102 | Granite | Stacks | $7.4M | $7.4M | 1 |
| 103 | Morpho Blue | Plume Mainnet | $7.2M | $7.54B | 41 |
| 104 | Pac Finance | Blast | $7.0M | $7.0M | 1 |
| 105 | Aave V2 | Avalanche | $6.9M | $109.2M | 3 |
| 106 | Morpho Blue | Pharos | $6.8M | $7.54B | 41 |
| 107 | Euler V2 | Plasma | $6.3M | $337.3M | 16 |
| 108 | Aave V1 | Ethereum | $6.2M | $6.2M | 1 |
| 109 | Pando Rings | Mixin | $6.1M | $6.1M | 1 |
| 110 | HypurrFi Pooled | Hyperliquid L1 | $5.8M | $5.8M | 1 |
| 111 | Solera | Plume Mainnet | $5.7M | $5.7M | 2 |
| 112 | Mystic Finance Lending | Plume Mainnet | $5.7M | $5.7M | 1 |
| 113 | Vires Finance | Waves | $5.5M | $5.5M | 1 |
| 114 | Kava Lend | Kava | $5.5M | $5.5M | 1 |
| 115 | Aptin Finance V2 | Aptos | $5.3M | $5.3M | 1 |
| 116 | Templar Protocol | Bitcoin | $5.0M | $26.3M | 10 |
| 117 | Euler V2 | BOB | $5.0M | $337.3M | 16 |
| 118 | Hatom Lending | Elrond | $5.0M | $5.0M | 1 |
| 119 | Seamless V2 | Ethereum | $4.9M | $5.0M | 2 |
| 120 | Compound V3 | Polygon | $4.7M | $1.12B | 9 |
| 121 | Aave V3 | Sonic | $4.7M | $13.92B | 22 |
| 122 | BiFi | Bifrost Network | $4.5M | $4.9M | 5 |
| 123 | Euler V2 | Avalanche | $4.5M | $337.3M | 16 |
| 124 | Hydro Lending | Injective | $4.5M | $4.5M | 1 |
| 125 | Unitus | Conflux | $4.4M | $6.0M | 7 |
| 126 | Echo Lending | Aptos | $4.3M | $4.3M | 1 |
| 127 | Wing Finance | Ontology | $4.3M | $4.7M | 5 |
| 128 | Tangent Finance | Ethereum | $4.2M | $4.2M | 1 |
| 129 | Venus Flux | Binance | $4.1M | $4.1M | 1 |
| 130 | Takara Lend | Sei | $4.1M | $4.1M | 1 |
| 131 | Morpho Blue | Citrea | $4.1M | $7.54B | 41 |
| 132 | Folks Finance xChain | Avalanche | $4.1M | $5.3M | 8 |
| 133 | Aave V4 | Avalanche | $3.9M | $214.8M | 2 |
| 134 | YeiLend | Sei | $3.8M | $3.8M | 1 |
| 135 | Morpho Blue | Etherlink | $3.6M | $7.54B | 41 |
| 136 | Liquidium | ICP | $3.4M | $3.4M | 1 |
| 137 | Lista Lending | Ethereum | $3.3M | $616.7M | 2 |
| 138 | Surf Lending | Cardano | $3.3M | $3.3M | 1 |
| 139 | Aave V3 | Celo | $3.3M | $13.92B | 22 |
| 140 | Revert Lend | Arbitrum | $3.3M | $8.3M | 3 |
| 141 | Curve LlamaLend V2 | Optimism | $3.3M | $3.3M | 1 |
| 142 | Fluid Lending | Polygon | $3.3M | $664.1M | 5 |
| 143 | Morpho Blue | Polygon | $3.2M | $7.54B | 41 |
| 144 | Nostra Money Market | Starknet | $3.1M | $3.1M | 1 |
| 145 | MORE Markets | Flow | $3.1M | $3.1M | 1 |
| 146 | Notional V2 | Ethereum | $3.1M | $3.1M | 1 |
| 147 | Kinza Finance | Binance | $3.1M | $3.1M | 4 |
| 148 | Revert Lend | Base | $3.1M | $8.3M | 3 |
| 149 | Chainflip Lending | Chainflip | $2.9M | $2.9M | 1 |
| 150 | Silo V2 | Avalanche | $2.9M | $6.9M | 4 |
| 151 | REX Staking | Telos | $2.8M | $2.8M | 1 |
| 152 | Bonzo Lend | Hedera | $2.8M | $2.8M | 1 |
| 153 | Exactly | Base | $2.7M | $5.2M | 3 |
| 154 | TermFinance Lend | Ethereum | $2.7M | $2.7M | 5 |
| 155 | Affluent | TON | $2.6M | $2.6M | 1 |
| 156 | Exactly | Optimism | $2.5M | $5.2M | 3 |
| 157 | Neptune Finance | Injective | $2.5M | $2.5M | 1 |
| 158 | Compound V1 | Ethereum | $2.4M | $2.4M | 1 |
| 159 | Aries Markets | Aptos | $2.4M | $2.4M | 1 |
| 160 | Permapod | ZIGChain | $2.4M | $2.4M | 1 |
| 161 | FluidTokens | Cardano | $2.4M | $2.4M | 1 |
| 162 | Hyperbeat USD | Hyperliquid L1 | $2.4M | $2.4M | 2 |
| 163 | 40 Acres | Optimism | $2.3M | $25.2M | 3 |
| 164 | Venus Core Pool | Ethereum | $2.2M | $1.05B | 8 |
| 165 | Euler V2 | Hyperliquid L1 | $2.2M | $337.3M | 16 |
| 166 | Native Credit Pool | Morph | $2.0M | $39.7M | 7 |
| 167 | Moonwell Lending | Ethereum | $2.0M | $44.1M | 4 |
| 168 | INIT Capital | Mantle | $1.9M | $2.0M | 2 |
| 169 | Revert Lend | Ethereum | $1.9M | $8.3M | 3 |
| 170 | Phiat Protocol | Pulse | $1.9M | $1.9M | 1 |
| 171 | Euler V2 | Unichain | $1.9M | $337.3M | 16 |
| 172 | Silo V2 | Sonic | $1.9M | $6.9M | 4 |
| 173 | Morpho Midnight | Base | $1.9M | $1.9M | 1 |
| 174 | Morpho Blue | Optimism | $1.8M | $7.54B | 41 |
| 175 | ZeroLend Lending | Linea | $1.8M | $3.2M | 11 |
| 176 | BAMM | Fraxtal | $1.8M | $1.8M | 1 |
| 177 | Compound V3 | Mantle | $1.7M | $1.12B | 9 |
| 178 | Aave V3 | Scroll | $1.7M | $13.92B | 22 |
| 179 | OmniBTC | Sui | $1.7M | $1.7M | 8 |
| 180 | DeFIL | Ethereum | $1.6M | $1.8M | 2 |
| 181 | Silo V2 | Ethereum | $1.6M | $6.9M | 4 |
| 182 | Echelon Market | Echelon Chain | $1.5M | $9.3M | 2 |
| 183 | LayerBank | RSK | $1.5M | $2.2M | 16 |
| 184 | Zest V1 | Stacks | $1.5M | $1.5M | 1 |
| 185 | Gearbox | Etherlink | $1.5M | $18.0M | 11 |
| 186 | Canto Lending | Canto | $1.4M | $1.4M | 1 |
| 187 | Native Credit Pool | Arbitrum | $1.4M | $39.7M | 7 |
| 188 | Moonwell Lending | Optimism | $1.4M | $44.1M | 4 |
| 189 | Rezerve Lending | Ethereum | $1.4M | $1.4M | 1 |
| 190 | JustLend V2 | Tron | $1.4M | $1.4M | 1 |
| 191 | Scream | Fantom | $1.3M | $1.3M | 1 |
| 192 | Euler V2 | Arbitrum | $1.3M | $337.3M | 16 |
| 193 | Venus Core Pool | Arbitrum | $1.2M | $1.05B | 8 |
| 194 | Unitus | Ethereum | $1.2M | $6.0M | 7 |
| 195 | MovePosition | Movement | $1.2M | $1.2M | 1 |
| 196 | TermMax | Base | $1.2M | $32.7M | 9 |
| 197 | Extra Finance Xlend | Base | $1.2M | $1.6M | 2 |
| 198 | Equilibrium Lending | Equilibrium | $1.1M | $1.1M | 1 |
| 199 | Ionic Protocol | Mode | $1.1M | $2.0M | 6 |
| 200 | Morpho Blue | Unichain | $1.1M | $7.54B | 41 |
| 201 | Mendi Finance | Linea | $1.1M | $1.1M | 1 |
| 202 | Kaskad | Igra | $1.1M | $1.1M | 1 |
| 203 | Altitude.Fi | Ethereum | $1.1M | $1.1M | 1 |
| 204 | Silo V3 | Avalanche | $1.1M | $1.9M | 6 |
| 205 | LendFlare | Ethereum | $1.0M | $1.0M | 1 |
| 206 | Curve LlamaLend | Arbitrum | $981.8k | $61.5M | 4 |
| 207 | dForce Lending | Ethereum | $968.4k | $1.0M | 8 |
| 208 | Silo V1 | Arbitrum | $944.1k | $1.2M | 5 |
| 209 | Moola Market | Celo | $939.6k | $939.6k | 1 |
| 210 | 40 Acres | Avalanche | $938.7k | $25.2M | 3 |
| 211 | Flex | Ethereum | $938.4k | $938.4k | 1 |
| 212 | Larix | Solana | $912.9k | $912.9k | 1 |
| 213 | Morpho Blue | MegaETH | $911.4k | $7.54B | 41 |
| 214 | Venus Isolated Pools | Binance | $875.4k | $1.1M | 3 |
| 215 | Sumer.money | Berachain | $838.6k | $1.0M | 13 |
| 216 | Pyron | Fogo | $829.7k | $829.7k | 1 |
| 217 | Morpho Blue | Celo | $803.2k | $7.54B | 41 |
| 218 | SakeFinance | Soneium | $782.4k | $782.4k | 1 |
| 219 | Hyperdrive HL Lending | Hyperliquid L1 | $764.5k | $764.5k | 1 |
| 220 | MortgageFi | Base | $761.4k | $807.1k | 2 |
| 221 | Surge Credit | Bitcoin | $738.0k | $738.0k | 2 |
| 222 | Ionic Protocol | Base | $733.7k | $2.0M | 6 |
| 223 | DefiTuna Lending | Solana | $721.7k | $721.7k | 1 |
| 224 | Native Credit Pool | Base | $719.1k | $39.7M | 7 |
| 225 | Fraxlend | Fraxtal | $692.9k | $19.9M | 3 |
| 226 | Folks Finance xChain | Polygon | $692.0k | $5.3M | 8 |
| 227 | Compound V3 | Unichain | $686.1k | $1.12B | 9 |
| 228 | Bastion | Aurora | $674.8k | $674.8k | 1 |
| 229 | Swaylend | Fuel | $672.1k | $672.1k | 1 |
| 230 | ZeroLend Lending | zkSync Era | $657.0k | $3.2M | 11 |
| 231 | Euler V2 | Sonic | $634.1k | $337.3M | 16 |
| 232 | LayerBank | Manta | $631.0k | $2.2M | 16 |
| 233 | Omnipair | Solana | $613.5k | $613.5k | 1 |
| 234 | Algofi Lend | Algorand | $610.9k | $610.9k | 1 |
| 235 | Aave V3 | zkSync Era | $583.3k | $13.92B | 22 |
| 236 | Vendor V2 | Base | $576.8k | $621.5k | 4 |
| 237 | Silo V3 | Ethereum | $569.1k | $1.9M | 6 |
| 238 | HypurrFi Isolated | Hyperliquid L1 | $559.2k | $559.2k | 1 |
| 239 | Ghost | Kujira | $559.1k | $559.1k | 1 |
| 240 | Silo V2 | Arbitrum | $557.4k | $6.9M | 4 |
| 241 | Gearbox | Monad | $550.7k | $18.0M | 11 |
| 242 | Zentra Finance | Citrea | $542.4k | $542.4k | 1 |
| 243 | TermMax | Binance | $530.9k | $32.7M | 9 |
| 244 | Morpho Blue | TAC | $527.3k | $7.54B | 41 |
| 245 | Compound Blue | Polygon | $520.2k | $520.2k | 1 |
| 246 | Aave Aptos | Aptos | $515.4k | $515.4k | 1 |
| 247 | Sentiment | Hyperliquid L1 | $511.4k | $518.0k | 2 |
| 248 | Seamless V1 | Base | $498.7k | $498.7k | 1 |
| 249 | WePiggy | Ethereum | $485.9k | $680.7k | 12 |
| 250 | Orbit Protocol | Blast | $484.4k | $484.4k | 1 |
| 251 | Jupiter Offerbook | Solana | $479.6k | $479.6k | 1 |
| 252 | Morpho Blue | XDC | $450.3k | $7.54B | 41 |
| 253 | Teller | Base | $444.7k | $892.8k | 9 |
| 254 | Aurigami | Aurora | $439.6k | $439.6k | 1 |
| 255 | Beta Finance V1 | Ethereum | $434.1k | $442.4k | 2 |
| 256 | Ajna V2 | Ethereum | $425.8k | $449.8k | 13 |
| 257 | Flying Tulip Lend | Sonic | $423.5k | $10.7M | 2 |
| 258 | Euler V2 | Binance | $422.9k | $337.3M | 16 |
| 259 | Flamingo Lend | NEO | $421.5k | $421.5k | 1 |
| 260 | TownSquare Lending | Monad | $414.0k | $414.0k | 1 |
| 261 | dTRINITY dLEND | Ethereum | $413.3k | $878.9k | 3 |
| 262 | Colend Protocol | CORE | $412.7k | $412.7k | 1 |
| 263 | Kona Lend | Abstract | $410.2k | $410.2k | 1 |
| 264 | Extra Finance Xlend | Optimism | $409.6k | $1.6M | 2 |
| 265 | Ajna V1 | Ethereum | $405.3k | $405.3k | 1 |
| 266 | MochiFi | Ethereum | $398.6k | $398.6k | 1 |
| 267 | Venus Core Pool | zkSync Era | $396.4k | $1.05B | 8 |
| 268 | SomniaLend | Somnia | $385.8k | $385.8k | 1 |
| 269 | Unitus | Binance | $381.1k | $6.0M | 7 |
| 270 | HyperLend Isolated | Hyperliquid L1 | $378.9k | $378.9k | 1 |
| 271 | ZeroLend Lending | Blast | $367.2k | $3.2M | 11 |
| 272 | Avalon Finance | IoTeX | $365.0k | $1.3M | 22 |
| 273 | Puzzle Lend | Waves | $363.4k | $363.4k | 1 |
| 274 | Moonwell Apollo | Moonriver | $356.1k | $356.1k | 1 |
| 275 | Fathom Lending | XDC | $355.2k | $355.2k | 1 |
| 276 | WanLend | Wanchain | $349.5k | $349.5k | 1 |
| 277 | 88mph | Ethereum | $346.3k | $346.5k | 4 |
| 278 | Increment Lending | Flow | $344.9k | $344.9k | 1 |
| 279 | Euler V2 | Linea | $333.3k | $337.3M | 16 |
| 280 | SparkLend | xDai | $331.6k | $3.62B | 2 |
| 281 | Avalon Finance | Merlin | $307.0k | $1.3M | 22 |
| 282 | ReactorFusion | zkSync Era | $306.2k | $307.6k | 2 |
| 283 | Teller | Ethereum | $303.2k | $892.8k | 9 |
| 284 | Templar Protocol | Near | $301.0k | $26.3M | 10 |
| 285 | Tarot | Base | $299.1k | $499.9k | 13 |
| 286 | Weft V2 | Radix | $296.7k | $296.7k | 1 |
| 287 | Wing Finance | Binance | $292.6k | $4.7M | 5 |
| 288 | dTRINITY dLEND | Fraxtal | $287.1k | $878.9k | 3 |
| 289 | Everything | Arbitrum | $286.4k | $577.9k | 4 |
| 290 | Demeter | Binance | $281.4k | $281.4k | 2 |
| 291 | Morpho Blue | Abstract | $278.6k | $7.54B | 41 |
| 292 | Segment Finance | BOB | $275.4k | $344.1k | 6 |
| 293 | Lendle Pooled Markets | Mantle | $271.7k | $271.7k | 1 |
| 294 | Amply Finance | Cronos zkEVM | $270.7k | $270.7k | 1 |
| 295 | Save | Eclipse | $269.8k | $65.2M | 2 |
| 296 | ShadeLend | Secret | $266.3k | $266.3k | 1 |
| 297 | Aave V3 | Metis | $262.4k | $13.92B | 22 |
| 298 | Avalon Finance | Pharos | $249.9k | $1.3M | 22 |
| 299 | Native Credit Pool | Robinhood Chain | $247.1k | $39.7M | 7 |
| 300 | Silo V3 | XDC | $241.0k | $1.9M | 6 |
| 301 | SiO2 Finance | Astar | $240.8k | $240.8k | 1 |
| 302 | Neku | Moonriver | $238.3k | $357.9k | 3 |
| 303 | BiFi | Ethereum | $237.5k | $4.9M | 5 |
| 304 | Credit | World Chain | $236.6k | $236.6k | 1 |
| 305 | Tender Finance | Arbitrum | $236.3k | $236.3k | 1 |
| 306 | Folks Finance xChain | Monad | $235.2k | $5.3M | 8 |
| 307 | Everything | Ethereum | $229.4k | $577.9k | 4 |
| 308 | ABEL Finance | Aptos | $228.5k | $228.5k | 1 |
| 309 | Radiant V1 | Arbitrum | $227.0k | $227.0k | 1 |
| 310 | Morpho Blue | Klaytn | $221.7k | $7.54B | 41 |
| 311 | ZeroLend Lending | Ethereum | $214.7k | $3.2M | 11 |
| 312 | Shoebill V2 | Manta | $209.9k | $306.9k | 11 |
| 313 | Deepr Finance | IOTA EVM | $209.8k | $209.8k | 2 |
| 314 | Folks Finance xChain | Ethereum | $201.1k | $5.3M | 8 |
| 315 | Mesher | Ethereum | $199.5k | $240.4k | 2 |
| 316 | ApeSwap Lending | Binance | $197.4k | $197.4k | 1 |
| 317 | Avalon Finance | Binance | $196.2k | $1.3M | 22 |
| 318 | Meso Finance | Aptos | $191.6k | $191.6k | 1 |
| 319 | Radiant V2 | Ethereum | $190.2k | $590.0k | 4 |
| 320 | Nolus Protocol | Nolus | $186.4k | $350.0k | 3 |
| 321 | Wing Finance | Ethereum | $186.1k | $4.7M | 5 |
| 322 | Yield Protocol | Arbitrum | $183.4k | $203.4k | 2 |
| 323 | Zodial | Solana | $181.9k | $181.9k | 1 |
| 324 | dTRINITY dLEND | Sonic | $178.4k | $878.9k | 3 |
| 325 | Cat in a Box | Ethereum | $176.7k | $176.7k | 1 |
| 326 | Radiant V2 | Arbitrum | $176.1k | $590.0k | 4 |
| 327 | Euler V2 | Berachain | $175.9k | $337.3M | 16 |
| 328 | Jet Margin | Solana | $173.6k | $173.6k | 1 |
| 329 | Sturdy V2 | Mode | $170.2k | $214.0k | 6 |
| 330 | SmartCredit | Ethereum | $168.5k | $168.5k | 1 |
| 331 | Nolus Protocol | Osmosis | $163.6k | $350.0k | 3 |
| 332 | Radiant V2 | Base | $163.0k | $590.0k | 4 |
| 333 | Ironclad Finance | Mode | $160.9k | $160.9k | 1 |
| 334 | Port Finance | Solana | $155.4k | $155.4k | 1 |
| 335 | Impermax V2 | Polygon | $155.3k | $536.3k | 15 |
| 336 | Cog | Scroll | $154.9k | $154.9k | 1 |
| 337 | Joule Finance | Aptos | $153.3k | $173.9k | 1 |
| 338 | BiFi | Binance | $152.0k | $4.9M | 5 |
| 339 | UwU Lend | Ethereum | $151.7k | $151.7k | 1 |
| 340 | Poppie | Binance | $151.1k | $151.1k | 1 |
| 341 | Omm | Icon | $150.4k | $150.4k | 1 |
| 342 | Curve LlamaLend | Fraxtal | $148.8k | $61.5M | 4 |
| 343 | INERTIA | Inertia | $146.9k | $146.9k | 1 |
| 344 | Superposition | Aptos | $145.9k | $145.9k | 1 |
| 345 | Green Planet | Binance | $143.2k | $143.2k | 1 |
| 346 | Venus Isolated Pools | Ethereum | $141.3k | $1.1M | 3 |
| 347 | Silo V1 | Ethereum | $141.0k | $1.2M | 5 |
| 348 | BFly Finance | Starcoin | $140.6k | $140.6k | 1 |
| 349 | Nostra Money Market Alpha | Starknet | $139.9k | $139.9k | 1 |
| 350 | DeFIL | Binance | $138.9k | $1.8M | 2 |
| 351 | UntitledBank | Soneium | $136.7k | $136.7k | 1 |
| 352 | ParaSpace Lending V1 | Ethereum | $132.3k | $178.0k | 5 |
| 353 | SYNO Finance | Arbitrum | $131.0k | $202.3k | 5 |
| 354 | Starlay Finance | Astar | $130.7k | $130.7k | 1 |
| 355 | Lenfi | Cardano | $128.0k | $128.0k | 1 |
| 356 | Fuji V1 | Ethereum | $125.6k | $157.6k | 5 |
| 357 | Fraxlend | Arbitrum | $123.9k | $19.9M | 3 |
| 358 | SiennaLend | Secret | $119.7k | $119.7k | 1 |
| 359 | Morpho Optimizer AaveV2 | Ethereum | $119.2k | $119.2k | 1 |
| 360 | Neku | Arbitrum | $118.8k | $357.9k | 3 |
| 361 | ZebraDAO | Base | $118.7k | $118.7k | 1 |
| 362 | Geist Finance | Fantom | $117.0k | $117.0k | 1 |
| 363 | Secured Finance Lending | Ethereum | $116.4k | $234.0k | 5 |
| 364 | DorkFi | Algorand | $115.2k | $211.2k | 2 |
| 365 | Impermax V2 | Ethereum | $114.9k | $536.3k | 15 |
| 366 | Tarot | Optimism | $114.5k | $499.9k | 13 |
| 367 | Ultraswap | Algorand | $113.8k | $113.8k | 1 |
| 368 | Fungify | Ethereum | $112.6k | $112.6k | 1 |
| 369 | Aave V3 | Soneium | $112.2k | $13.92B | 22 |
| 370 | Jet V1 | Solana | $110.6k | $110.6k | 1 |
| 371 | Enclabs | Sonic | $109.1k | $115.1k | 2 |
| 372 | Tropykus RSK | RSK | $108.9k | $108.9k | 1 |
| 373 | Secured Finance Lending | Filecoin | $108.8k | $234.0k | 5 |
| 374 | Moonwell Lending | Moonbeam | $107.4k | $44.1M | 4 |
| 375 | Compound V3 | Scroll | $103.4k | $1.12B | 9 |
| 376 | Midas Capital | Binance | $103.2k | $103.5k | 4 |
| 377 | INIT Capital | Blast | $102.4k | $2.0M | 2 |
| 378 | Fountain Protocol | Oasis | $102.2k | $102.2k | 1 |
| 379 | Basilisk | zkSync Era | $101.1k | $101.1k | 1 |
| 380 | CREAM Lending | Binance | $99.4k | $128.5k | 5 |
| 381 | Compound V3 | Ronin | $99.0k | $1.12B | 9 |
| 382 | Impermax V3 | Base | $97.3k | $98.2k | 4 |
| 383 | DorkFi | Voi Network | $96.0k | $211.2k | 2 |
| 384 | Ionic Protocol | Lisk | $94.0k | $2.0M | 6 |
| 385 | Vigor | EOS | $92.7k | $92.7k | 1 |
| 386 | Native Credit Pool | X Layer | $90.9k | $39.7M | 7 |
| 387 | Granary Finance | Optimism | $90.5k | $152.1k | 8 |
| 388 | Sumer.money | Meter | $89.1k | $1.0M | 13 |
| 389 | TermMax | Berachain | $88.6k | $32.7M | 9 |
| 390 | Sonne Finance | Base | $88.2k | $88.2k | 2 |
| 391 | StockFi | Binance | $88.1k | $88.1k | 1 |
| 392 | Linx App | Alephium | $83.5k | $83.5k | 1 |
| 393 | Astaria V2 | Base | $81.9k | $81.9k | 2 |
| 394 | Avalon Finance | Bitlayer | $80.2k | $1.3M | 22 |
| 395 | Templar Protocol | Zcash | $79.7k | $26.3M | 10 |
| 396 | Agave | xDai | $78.7k | $78.7k | 1 |
| 397 | Prime Protocol | Moonbeam | $78.1k | $353.1k | 9 |
| 398 | Sturdy V1 | Ethereum | $76.7k | $76.7k | 2 |
| 399 | Iron Bank | Optimism | $76.0k | $185.8k | 4 |
| 400 | Prime Protocol | Arbitrum | $75.8k | $353.1k | 9 |
| 401 | Impermax V2 | Base | $75.4k | $536.3k | 15 |
| 402 | Minterest | Mantle | $73.5k | $86.9k | 4 |
| 403 | WePiggy | Arbitrum | $72.6k | $680.7k | 12 |
| 404 | Ammalgam Lending | Ethereum | $72.5k | $72.5k | 1 |
| 405 | Silo V1 | Optimism | $72.3k | $1.2M | 5 |
| 406 | 246Club | Plasma | $72.1k | $72.1k | 1 |
| 407 | Timeswap V2 | Hyperliquid L1 | $71.0k | $294.8k | 10 |
| 408 | Percent Finance | Ethereum | $70.6k | $70.6k | 1 |
| 409 | ZeroLend Lending | Base | $70.1k | $3.2M | 11 |
| 410 | Impermax V2 | Avalanche | $70.0k | $536.3k | 15 |
| 411 | USDFI Lending | Binance | $68.6k | $68.6k | 1 |
| 412 | Accumulated Finance Lending | Bitkub | $68.4k | $162.5k | 5 |
| 413 | ZeroLend Lending | Manta | $67.3k | $3.2M | 11 |
| 414 | Segment Finance | Binance | $66.6k | $344.1k | 6 |
| 415 | Carrot Lend | Solana | $66.1k | $66.1k | 1 |
| 416 | WePiggy | Optimism | $65.9k | $680.7k | 12 |
| 417 | Gearbox | Plasma | $65.0k | $18.0M | 11 |
| 418 | Ambit Finance | Binance | $63.5k | $63.5k | 1 |
| 419 | Iron Bank | Ethereum | $63.5k | $185.8k | 4 |
| 420 | Parallel Lending | Ethereum | $63.1k | $63.1k | 1 |
| 421 | Timeswap V2 | Base | $62.2k | $294.8k | 10 |
| 422 | Ionic Protocol | Optimism | $61.9k | $2.0M | 6 |
| 423 | Dolomite | Mantle | $61.8k | $237.7M | 7 |
| 424 | Radiant V2 | Binance | $60.7k | $590.0k | 4 |
| 425 | Trava Finance | Binance | $60.6k | $60.6k | 2 |
| 426 | Timeswap V2 | Arbitrum | $60.4k | $294.8k | 10 |
| 427 | Folks Finance xChain | Arbitrum | $59.0k | $5.3M | 8 |
| 428 | Basic | IoTeX | $58.3k | $58.3k | 1 |
| 429 | Unilend Protocol | UNIT0 | $57.9k | $57.9k | 1 |
| 430 | Aave Arc | Ethereum | $57.3k | $57.3k | 1 |
| 431 | Prime Protocol | Base | $56.8k | $353.1k | 9 |
| 432 | Shoebill V2 | BSquared | $56.1k | $306.9k | 11 |
| 433 | Impermax V2 | Optimism | $56.0k | $536.3k | 15 |
| 434 | Oxygen | Solana | $55.9k | $55.9k | 1 |
| 435 | Teller | Arbitrum | $55.6k | $892.8k | 9 |
| 436 | duckpools | Ergo | $55.3k | $55.3k | 1 |
| 437 | Ape Finance | Ethereum | $55.2k | $55.2k | 1 |
| 438 | Tarot | Fantom | $55.1k | $499.9k | 13 |
| 439 | Accumulated Finance Lending | Coti | $54.0k | $162.5k | 5 |
| 440 | Supralend | Supra | $52.9k | $52.9k | 1 |
| 441 | Templar Protocol | Ripple | $51.8k | $26.3M | 10 |
| 442 | Yamfore | Cardano | $51.6k | $51.6k | 1 |
| 443 | dForce Lending | Binance | $51.1k | $1.0M | 8 |
| 444 | Sumer.money | CORE | $50.8k | $1.0M | 13 |
| 445 | Aptin Finance V1 | Aptos | $50.4k | $50.4k | 1 |
| 446 | Avalon USDaLend | IoTeX | $49.7k | $51.8k | 6 |
| 447 | Blend Pools | Stellar | $49.6k | $49.6k | 1 |
| 448 | Prime Protocol | Binance | $48.9k | $353.1k | 9 |
| 449 | DAOLama | TON | $48.7k | $48.7k | 1 |
| 450 | Nereus Finance | Avalanche | $48.6k | $48.6k | 1 |
| 451 | w3bank | Pego | $47.7k | $47.7k | 1 |
| 452 | Orchai Money Market | Orai | $47.1k | $47.1k | 1 |
| 453 | WePiggy | Binance | $46.2k | $680.7k | 12 |
| 454 | Granary Finance | Metis | $45.8k | $152.1k | 8 |
| 455 | MortgageFi | Arbitrum | $45.7k | $807.1k | 2 |
| 456 | Lodestar V1 | Arbitrum | $44.8k | $44.8k | 1 |
| 457 | Capyfi | LaChain Network | $44.5k | $10.1M | 3 |
| 458 | Venus Isolated Pools | Arbitrum | $44.1k | $1.1M | 3 |
| 459 | Timeswap V1 | Polygon | $43.9k | $43.9k | 1 |
| 460 | BiFi | Klaytn | $43.9k | $4.9M | 5 |
| 461 | Tranquil Finance | Harmony | $43.2k | $43.2k | 1 |
| 462 | YLDR | Arbitrum | $42.6k | $64.8k | 4 |
| 463 | Seamless V2 | Base | $41.4k | $5.0M | 2 |
| 464 | Mesher | Klaytn | $40.9k | $240.4k | 2 |
| 465 | Zarban | Arbitrum | $40.1k | $40.1k | 1 |
| 466 | Teller | XDC | $40.0k | $892.8k | 9 |
| 467 | Vendor V2 | Arbitrum | $39.7k | $621.5k | 4 |
| 468 | Warp Protocol | Ethereum | $39.2k | $39.2k | 1 |
| 469 | Unitus | Arbitrum | $38.6k | $6.0M | 7 |
| 470 | EtherFi Borrowing Market | Scroll | $38.3k | $159.8M | 2 |
| 471 | Timeswap V2 | Ethereum | $38.2k | $294.8k | 10 |
| 472 | Credit Guild | Arbitrum | $37.4k | $37.4k | 1 |
| 473 | Everything | Base | $37.1k | $577.9k | 4 |
| 474 | Iron Bank | Avalanche | $37.1k | $185.8k | 4 |
| 475 | K613 | Monad | $36.8k | $36.8k | 1 |
| 476 | Yusan | ICP | $36.7k | $60.8k | 6 |
| 477 | Impermax V2 | Arbitrum | $36.3k | $536.3k | 15 |
| 478 | Hundred Finance | Arbitrum | $36.1k | $68.8k | 8 |
| 479 | Sendit | Solana | $35.4k | $35.4k | 1 |
| 480 | Avalon Finance | Klaytn | $34.9k | $1.3M | 22 |
| 481 | Zona | Pharos | $34.1k | $34.1k | 1 |
| 482 | ParaSpace Lending V1 | zkSync Era | $33.7k | $178.0k | 5 |
| 483 | Accumulated Finance Lending | ZetaChain | $33.1k | $162.5k | 5 |
| 484 | Sturdy V2 | Ethereum | $32.4k | $214.0k | 6 |
| 485 | Venus Core Pool | Base | $32.2k | $1.05B | 8 |
| 486 | Timeswap V2 | Polygon | $31.9k | $294.8k | 10 |
| 487 | Avalon Finance | Arbitrum | $31.5k | $1.3M | 22 |
| 488 | Kinza Finance | Op_Bnb | $31.1k | $3.1M | 4 |
| 489 | Prime Protocol | Avalanche | $31.0k | $353.1k | 9 |
| 490 | TermMax | X Layer | $30.7k | $32.7M | 9 |
| 491 | SYNO Finance | Scroll | $30.1k | $202.3k | 5 |
| 492 | wefi | Boba | $29.7k | $54.6k | 4 |
| 493 | Hundred Finance | Fantom | $29.7k | $68.8k | 8 |
| 494 | Paladin Vote | Ethereum | $29.5k | $29.5k | 1 |
| 495 | HyperYield | Hyperliquid L1 | $29.1k | $29.1k | 1 |
| 496 | Multiplier | Binance | $28.9k | $34.1k | 2 |
| 497 | Prime Protocol | Optimism | $28.5k | $353.1k | 9 |
| 498 | RociFi V1 | Polygon | $28.5k | $28.5k | 1 |
| 499 | Folks Finance xChain | Base | $28.3k | $5.3M | 8 |
| 500 | Aloe | Arbitrum | $27.1k | $64.6k | 5 |
| 501 | Ion Protocol | Ethereum | $27.0k | $27.0k | 1 |
| 502 | Gloop | Arbitrum | $26.9k | $26.9k | 1 |
| 503 | LiquidOps | AO | $26.5k | $26.5k | 1 |
| 504 | Morpho Optimizer CompoundV2 | Ethereum | $26.4k | $26.4k | 1 |
| 505 | Euler V1 | Ethereum | $26.3k | $26.3k | 1 |
| 506 | MultichainZ | Plume Mainnet | $26.3k | $31.9k | 5 |
| 507 | Gearbox | Hemi | $26.2k | $18.0M | 11 |
| 508 | Mimas Finance | Cronos | $25.6k | $25.6k | 1 |
| 509 | Fuji V1 | Arbitrum | $25.5k | $157.6k | 5 |
| 510 | Ram Protocol | ThunderCore | $25.5k | $25.5k | 1 |
| 511 | Timeswap V2 | Optimism | $25.1k | $294.8k | 10 |
| 512 | Poof Cash | Celo | $25.1k | $25.1k | 1 |
| 513 | zkFinance | zkSync Era | $25.0k | $25.0k | 1 |
| 514 | Friendly Market | Nibiru | $25.0k | $25.0k | 1 |
| 515 | Everything | Binance | $24.9k | $577.9k | 4 |
| 516 | Mars Lend | Neutron | $24.4k | $24.4k | 3 |
| 517 | ILoop | Solana | $24.3k | $24.3k | 1 |
| 518 | Morpho Blue | Soneium | $24.2k | $7.54B | 41 |
| 519 | Teller | Katana | $24.0k | $892.8k | 9 |
| 520 | ZeroLend Lending | Abstract | $23.8k | $3.2M | 11 |
| 521 | Ooki | Ethereum | $23.6k | $27.5k | 5 |
| 522 | Sirio Finance | Hedera | $23.3k | $23.3k | 1 |
| 523 | SYNO Finance | Ethereum | $23.2k | $202.3k | 5 |
| 524 | BNPL Pay | Ethereum | $23.2k | $23.2k | 1 |
| 525 | CREAM Lending | Polygon | $23.2k | $128.5k | 5 |
| 526 | Impermax V2 | Sonic | $23.0k | $536.3k | 15 |
| 527 | Avalon Finance | BOB | $23.0k | $1.3M | 22 |
| 528 | Morpho Optimizer AaveV3 | Ethereum | $22.8k | $22.8k | 1 |
| 529 | lendOS | Neon | $22.7k | $23.2k | 2 |
| 530 | Alkemi | Ethereum | $22.7k | $22.7k | 1 |
| 531 | PWN | Polygon | $22.6k | $23.6k | 12 |
| 532 | ApeBank | ApeChain | $22.4k | $22.4k | 1 |
| 533 | Levvy for Tokens | Cardano | $21.9k | $21.9k | 1 |
| 534 | Sumer.money | Arbitrum | $21.9k | $1.0M | 13 |
| 535 | Shoebill V2 | BOB | $21.7k | $306.9k | 11 |
| 536 | Onyx Protocol | Ethereum | $21.3k | $21.3k | 1 |
| 537 | Yusan | Ethereum | $21.1k | $60.8k | 6 |
| 538 | Capyfi | World Chain | $20.8k | $10.1M | 3 |
| 539 | Prime Protocol | Polygon | $20.6k | $353.1k | 9 |
| 540 | Gearbox | Arbitrum | $20.0k | $18.0M | 11 |
| 541 | Yield Protocol | Ethereum | $19.9k | $203.4k | 2 |
| 542 | Aloe | Optimism | $19.9k | $64.6k | 5 |
| 543 | ShadeX | Secret | $18.9k | $18.9k | 1 |
| 544 | KlayBank | Klaytn | $18.9k | $18.9k | 1 |
| 545 | CHFRY Finance | Ethereum | $18.7k | $18.7k | 1 |
| 546 | Shoebill V2 | zkLink | $18.1k | $306.9k | 11 |
| 547 | Covenant | Monad | $18.0k | $18.0k | 1 |
| 548 | Aquarius Loan | Arbitrum | $18.0k | $20.2k | 2 |
| 549 | BetterLend | Pulse | $17.8k | $17.8k | 1 |
| 550 | ENZO Finance | Bitlayer | $17.7k | $17.7k | 1 |
| 551 | Venus Core Pool | Unichain | $17.4k | $1.05B | 8 |
| 552 | MYSO V2 | Arbitrum | $17.3k | $19.4k | 7 |
| 553 | Torches | Kucoin | $17.3k | $17.3k | 1 |
| 554 | Blume | Blast | $17.2k | $17.2k | 1 |
| 555 | Peridot | Stellar | $17.2k | $18.2k | 3 |
| 556 | Aloe | Base | $17.1k | $64.6k | 5 |
| 557 | SYNO Finance | Optimism | $16.8k | $202.3k | 5 |
| 558 | Beta Finance V2 | Ethereum | $16.7k | $34.7k | 3 |
| 559 | Coupon Finance | Arbitrum | $16.6k | $16.6k | 1 |
| 560 | Vicuna Lending | Sonic | $16.4k | $16.4k | 1 |
| 561 | Avalon Finance | Base | $16.3k | $1.3M | 22 |
| 562 | Rheo | Base | $16.2k | $29.6k | 2 |
| 563 | Tonpound | Ethereum | $16.2k | $16.2k | 1 |
| 564 | Silo V1 | Base | $16.2k | $1.2M | 5 |
| 565 | FilDA | IoTeX | $16.0k | $30.8k | 9 |
| 566 | Copra Finance | Arbitrum | $16.0k | $16.0k | 1 |
| 567 | Umee | Ethereum | $16.0k | $16.0k | 2 |
| 568 | Mage Finance | Merlin | $16.0k | $16.0k | 1 |
| 569 | Yupana | Tezos | $15.9k | $15.9k | 1 |
| 570 | Teller | ApeChain | $15.1k | $892.8k | 9 |
| 571 | Meridian Lend | Telos | $14.7k | $17.7k | 5 |
| 572 | wefi | Polygon | $14.6k | $54.6k | 4 |
| 573 | Kinza Finance | Ethereum | $14.3k | $3.1M | 4 |
| 574 | Fringe V1 | Ethereum | $14.2k | $14.2k | 1 |
| 575 | Beta Finance V2 | Binance | $14.2k | $34.7k | 3 |
| 576 | Hana Finance | Taiko | $13.9k | $13.9k | 1 |
| 577 | Ionic Protocol | BOB | $13.7k | $2.0M | 6 |
| 578 | FilDA | Bittorrent | $13.5k | $30.8k | 9 |
| 579 | Shroomy Protocol Lending | Ink | $13.4k | $13.4k | 1 |
| 580 | Rheo | Ethereum | $13.4k | $29.6k | 2 |
| 581 | Vee Finance | Avalanche | $13.0k | $13.0k | 2 |
| 582 | Zoro Protocol | zkSync Era | $12.9k | $12.9k | 1 |
| 583 | Sumer.money | Goat | $12.5k | $1.0M | 13 |
| 584 | Palmy Finance | Oasys | $12.3k | $12.3k | 1 |
| 585 | Interlay Lending | Interlay | $12.2k | $12.2k | 1 |
| 586 | PrimeFi | Hyperliquid L1 | $12.1k | $15.2k | 3 |
| 587 | ParaSpace Lending V1 | Arbitrum | $12.0k | $178.0k | 5 |
| 588 | Qubit | Binance | $11.9k | $15.2k | 2 |
| 589 | Prime Protocol | Ethereum | $11.6k | $353.1k | 9 |
| 590 | Minterest | Ethereum | $11.3k | $86.9k | 4 |
| 591 | Voltage Lending | Fuse | $11.3k | $11.3k | 1 |
| 592 | YLDR | Polygon | $11.0k | $64.8k | 4 |
| 593 | Sumer.money | Ethereum | $10.6k | $1.0M | 13 |
| 594 | NoRekt | Arbitrum | $10.5k | $10.5k | 1 |
| 595 | Morpho Blue | Scroll | $10.5k | $7.54B | 41 |
| 596 | Milk Finance | Base | $10.4k | $10.4k | 1 |
| 597 | Euler V2 | TAC | $10.3k | $337.3M | 16 |
| 598 | OCP Finance | Binance | $10.2k | $10.2k | 1 |
| 599 | Elara | Zircuit | $9.9k | $9.9k | 1 |
| 600 | MetaLend | Ronin | $9.9k | $9.9k | 1 |
| 601 | MYSO V1 | Ethereum | $9.7k | $9.7k | 2 |
| 602 | Sumer.money | Base | $9.5k | $1.0M | 13 |
| 603 | KnightSwap Lending | Binance | $9.5k | $9.5k | 1 |
| 604 | RociFi V2 | zkSync Era | $9.4k | $15.6k | 2 |
| 605 | Juris Protocol | Terra | $9.4k | $9.4k | 1 |
| 606 | Morpho Blue | Lisk | $9.3k | $7.54B | 41 |
| 607 | Gearbox | Optimism | $9.2k | $18.0M | 11 |
| 608 | Iron Bank | Fantom | $9.2k | $185.8k | 4 |
| 609 | Channels Finance | Heco | $8.9k | $14.1k | 3 |
| 610 | WePiggy | Polygon | $8.8k | $680.7k | 12 |
| 611 | Secured Finance Lending | Arbitrum | $8.7k | $234.0k | 5 |
| 612 | OrcaDAO | Avalanche | $8.6k | $8.6k | 1 |
| 613 | Ajna V2 | Arbitrum | $8.6k | $449.8k | 13 |
| 614 | Granary Finance | Arbitrum | $8.5k | $152.1k | 8 |
| 615 | Tarot | Binance | $8.5k | $499.9k | 13 |
| 616 | Beta Finance V1 | Avalanche | $8.3k | $442.4k | 2 |
| 617 | Avalon Finance | Sonic | $8.3k | $1.3M | 22 |
| 618 | Folks Finance xChain | Sei | $8.0k | $5.3M | 8 |
| 619 | Lander | Binance | $7.8k | $7.8k | 1 |
| 620 | Hector Lending | Fantom | $7.7k | $7.7k | 1 |
| 621 | Gearbox | Somnia | $7.7k | $18.0M | 11 |
| 622 | CherryLend | Cardano | $7.6k | $7.6k | 1 |
| 623 | Fringe V2 | Optimism | $7.6k | $12.0k | 6 |
| 624 | Huckleberry Lending | Moonriver | $7.5k | $7.5k | 1 |
| 625 | Moremoney | Avalanche | $7.5k | $7.5k | 1 |
| 626 | Shoebill V1 | Klaytn | $7.5k | $7.7k | 2 |
| 627 | Chee Finance | Celo | $7.4k | $9.1k | 3 |
| 628 | Ajna V2 | Base | $7.4k | $449.8k | 13 |
| 629 | Curve LlamaLend | Optimism | $7.3k | $61.5M | 4 |
| 630 | LendeXe Finance | Ethereum | $7.2k | $7.2k | 1 |
| 631 | Loanshark Core | Scroll | $7.2k | $7.2k | 1 |
| 632 | Unlockd V1 | Ethereum | $7.1k | $7.1k | 1 |
| 633 | Teller | Hyperliquid L1 | $6.9k | $892.8k | 9 |
| 634 | YLDR | Base | $6.9k | $64.8k | 4 |
| 635 | Folks Finance xChain | Binance | $6.9k | $5.3M | 8 |
| 636 | Accumulated Finance Lending | Velas | $6.8k | $162.5k | 5 |
| 637 | NxFi Protocol | Solana | $6.8k | $6.8k | 1 |
| 638 | Q Borrowing | Q Protocol | $6.7k | $6.7k | 1 |
| 639 | Superlend | Etherlink | $6.7k | $6.7k | 1 |
| 640 | ZeroLend Lending | X Layer | $6.7k | $3.2M | 11 |
| 641 | Sentiment | Arbitrum | $6.6k | $518.0k | 2 |
| 642 | Tarot | Linea | $6.6k | $499.9k | 13 |
| 643 | TakoTako | Taiko | $6.4k | $6.4k | 1 |
| 644 | TermMax | Arbitrum | $6.4k | $32.7M | 9 |
| 645 | Tarot | Avalanche | $6.2k | $499.9k | 13 |
| 646 | SolidLizard Lending | Arbitrum | $6.2k | $6.2k | 1 |
| 647 | Unitus | Polygon | $6.2k | $6.0M | 7 |
| 648 | RociFi V2 | Polygon | $6.2k | $15.6k | 2 |
| 649 | Ionic Protocol | Fraxtal | $6.2k | $2.0M | 6 |
| 650 | Wild Credit | Ethereum | $6.1k | $6.1k | 1 |
| 651 | Amphora | Ethereum | $6.1k | $6.1k | 1 |
| 652 | Enclabs | Plasma | $6.0k | $115.1k | 2 |
| 653 | Polter Finance | Fantom | $5.9k | $8.1k | 3 |
| 654 | Timeswap V2 | Mantle | $5.9k | $294.8k | 10 |
| 655 | Sturdy V2 | Linea | $5.7k | $214.0k | 6 |
| 656 | Ripe Protocol | Base | $5.6k | $5.6k | 1 |
| 657 | MultichainZ | Ethereum | $5.6k | $31.9k | 5 |
| 658 | Agora | Metis | $5.5k | $5.5k | 1 |
| 659 | Tarot | Arbitrum | $5.5k | $499.9k | 13 |
| 660 | wefi | Linea | $5.4k | $54.6k | 4 |
| 661 | MonoLend | Polygon | $5.3k | $5.3k | 1 |
| 662 | Channels Finance | Binance | $5.2k | $14.1k | 3 |
| 663 | Multiplier | Ethereum | $5.2k | $34.1k | 2 |
| 664 | MethLab | Mantle | $5.2k | $5.2k | 1 |
| 665 | Commodo | Comdex | $5.0k | $5.0k | 1 |
| 666 | Vendor V2 | Berachain | $4.9k | $621.5k | 4 |
| 667 | Weft V1 | Radix | $4.9k | $4.9k | 1 |
| 668 | Fuji V1 | Polygon | $4.8k | $157.6k | 5 |
| 669 | wefi | XDC | $4.8k | $54.6k | 4 |
| 670 | TermFinance Lend | Arbitrum | $4.7k | $2.7M | 5 |
| 671 | Avalon Finance | Plume Mainnet | $4.7k | $1.3M | 22 |
| 672 | SMARDEX P2P Lending | Ethereum | $4.7k | $4.7k | 5 |
| 673 | IOLEND | IOTA EVM | $4.5k | $4.5k | 1 |
| 674 | Lodestar V0 | Arbitrum | $4.4k | $4.4k | 1 |
| 675 | Lore Finance | Scroll | $4.4k | $4.4k | 1 |
| 676 | Sumer.money | Binance | $4.4k | $1.0M | 13 |
| 677 | Pike V2 | Base | $4.3k | $4.3k | 1 |
| 678 | Blend Finance | EDU Chain | $4.3k | $4.3k | 4 |
| 679 | YLDR | Ethereum | $4.3k | $64.8k | 4 |
| 680 | Unilend V1 | Polygon | $4.3k | $7.9k | 3 |
| 681 | BitFire | Mezo | $4.2k | $4.2k | 1 |
| 682 | Sturdy V2 | Optimism | $4.1k | $214.0k | 6 |
| 683 | Seismic | Blast | $4.1k | $4.1k | 1 |
| 684 | Avalon Finance | Goat | $4.0k | $1.3M | 22 |
| 685 | Sculptor Finance | Binance | $4.0k | $4.0k | 1 |
| 686 | AquaLoan | Binance | $4.0k | $4.0k | 1 |
| 687 | Beta Finance V2 | Arbitrum | $3.8k | $34.7k | 3 |
| 688 | CREAM Lending | Arbitrum | $3.7k | $128.5k | 5 |
| 689 | Unilend V1 | Ethereum | $3.6k | $7.9k | 3 |
| 690 | Ajna V2 | Rari | $3.6k | $449.8k | 13 |
| 691 | Tarot | Kava | $3.5k | $499.9k | 13 |
| 692 | Edge Protocol | Terra | $3.4k | $3.4k | 1 |
| 693 | Ooki | Binance | $3.4k | $27.5k | 5 |
| 694 | Qubit | Klaytn | $3.3k | $15.2k | 2 |
| 695 | Teller | Polygon | $3.3k | $892.8k | 9 |
| 696 | Ajna V2 | Optimism | $3.2k | $449.8k | 13 |
| 697 | Venus Core Pool | Optimism | $3.2k | $1.05B | 8 |
| 698 | Granary Finance | Binance | $3.1k | $152.1k | 8 |
| 699 | Avalon Finance | Ethereum | $3.1k | $1.3M | 22 |
| 700 | Lumen Money | Neon | $3.1k | $3.1k | 1 |
| 701 | Dahlia | Berachain | $3.0k | $3.0k | 1 |
| 702 | Renec Lend | RENEC | $2.9k | $5.0k | 2 |
| 703 | ZeroLend Lending | Hemi | $2.8k | $3.2M | 11 |
| 704 | Atlantis Loans | Avalanche | $2.8k | $2.9k | 4 |
| 705 | Templar Protocol | Cardano | $2.8k | $26.3M | 10 |
| 706 | Impermax V2 | zkSync Era | $2.7k | $536.3k | 15 |
| 707 | Annex | Cronos | $2.6k | $3.7k | 3 |
| 708 | SigmaFi | Ergo | $2.6k | $2.6k | 1 |
| 709 | Kinza Finance | Mantle | $2.5k | $3.1M | 4 |
| 710 | Quickswap Lend | Polygon | $2.5k | $2.5k | 1 |
| 711 | BencuFi | Metis | $2.4k | $2.4k | 1 |
| 712 | Hundred Finance | Polygon | $2.4k | $68.8k | 8 |
| 713 | MANTRA DAO | Ethereum | $2.4k | $2.4k | 3 |
| 714 | Rain.fi | Solana | $2.4k | $2.4k | 1 |
| 715 | MachFi | Sonic | $2.4k | $2.4k | 1 |
| 716 | QIELend | QIE | $2.3k | $2.3k | 1 |
| 717 | Grace | Base | $2.3k | $4.0k | 2 |
| 718 | Granary Finance | Avalanche | $2.3k | $152.1k | 8 |
| 719 | LayerBank | BOB | $2.3k | $2.2M | 16 |
| 720 | Polter Finance | Base | $2.3k | $8.1k | 3 |
| 721 | PrimeFi | XDC | $2.2k | $15.2k | 3 |
| 722 | Aquarius Loan | CORE | $2.2k | $20.2k | 2 |
| 723 | Unitus | Optimism | $2.2k | $6.0M | 7 |
| 724 | Aso Finance | Blast | $2.2k | $2.2k | 1 |
| 725 | Meridian Lend | Meter | $2.1k | $17.7k | 5 |
| 726 | C14 | Astar zkEVM | $2.1k | $2.1k | 1 |
| 727 | Renec Lend | Solana | $2.1k | $5.0k | 2 |
| 728 | Minterest | Taiko | $2.0k | $86.9k | 4 |
| 729 | Aave V3 | Fantom | $2.0k | $13.92B | 22 |
| 730 | Surge | Arbitrum | $2.0k | $2.0k | 1 |
| 731 | LayerBank | Plume Mainnet | $2.0k | $2.2M | 16 |
| 732 | U235 | Scroll | $2.0k | $2.0k | 1 |
| 733 | MYSO V2 | Mantle | $1.9k | $19.4k | 7 |
| 734 | Molend | Mode | $1.9k | $1.9k | 1 |
| 735 | Granary Finance | Fantom | $1.9k | $152.1k | 8 |
| 736 | Unitus | Base | $1.8k | $6.0M | 7 |
| 737 | CREAM Lending | Ethereum | $1.8k | $128.5k | 5 |
| 738 | VMEX Finance | Optimism | $1.8k | $2.0k | 2 |
| 739 | Yusan | Bitcoin | $1.8k | $60.8k | 6 |
| 740 | Prime Protocol | Celo | $1.7k | $353.1k | 9 |
| 741 | forlend | Findora | $1.7k | $1.7k | 1 |
| 742 | BiFi | Avalanche | $1.7k | $4.9M | 5 |
| 743 | Chee Finance | Binance | $1.7k | $9.1k | 3 |
| 744 | Pike V1 | Base | $1.7k | $1.7k | 4 |
| 745 | Grace | Ethereum | $1.7k | $4.0k | 2 |
| 746 | Nexion Lending | Pulse | $1.6k | $1.6k | 1 |
| 747 | Hodltree | Ethereum | $1.6k | $1.8k | 2 |
| 748 | Sturdy V2 | Flow | $1.6k | $214.0k | 6 |
| 749 | Dough Finance | Ethereum | $1.6k | $1.6k | 1 |
| 750 | Morpho Blue | Hemi | $1.6k | $7.54B | 41 |
| 751 | LayerBank | Taiko | $1.6k | $2.2M | 16 |
| 752 | Unlockd V2 | Ethereum | $1.6k | $1.6k | 1 |
| 753 | Fringe V2 | Polygon | $1.5k | $12.0k | 6 |
| 754 | KLend | OKExChain | $1.4k | $1.4k | 2 |
| 755 | Lendle Isolated Markets | Mantle | $1.4k | $1.4k | 1 |
| 756 | Impermax V2 | Moonriver | $1.4k | $536.3k | 15 |
| 757 | Votre | Base | $1.4k | $1.4k | 1 |
| 758 | Fuji V1 | Fantom | $1.4k | $157.6k | 5 |
| 759 | Hover | Kava | $1.4k | $1.4k | 1 |
| 760 | Orbiter One | Moonbeam | $1.4k | $1.4k | 1 |
| 761 | ZenoLend | ApeChain | $1.4k | $2.2k | 5 |
| 762 | Fuji V2 | xDai | $1.3k | $1.7k | 5 |
| 763 | Sumer.money | Hemi | $1.3k | $1.0M | 13 |
| 764 | ReactorFusion | Telos | $1.3k | $307.6k | 2 |
| 765 | Root Finance | Radix | $1.3k | $1.3k | 1 |
| 766 | Lending Pond | Cardano | $1.2k | $1.2k | 1 |
| 767 | Ionise | Zilliqa | $1.2k | $1.2k | 1 |
| 768 | Fortress Loans | Binance | $1.2k | $1.2k | 1 |
| 769 | Illuminate | Ethereum | $1.2k | $1.2k | 1 |
| 770 | Solera | Hemi | $1.2k | $5.7M | 2 |
| 771 | Yusan | Doge | $1.2k | $60.8k | 6 |
| 772 | Avalon USDaLend | Sonic | $1.1k | $51.8k | 6 |
| 773 | SYNO Finance | Base | $1.1k | $202.3k | 5 |
| 774 | Fringe V2 | Ethereum | $1.1k | $12.0k | 6 |
| 775 | TezFin | Tezos | $1.1k | $1.1k | 1 |
| 776 | Annex | Binance | $1.1k | $3.7k | 3 |
| 777 | Whitehole Finance | Arbitrum | $1.1k | $1.1k | 1 |
| 778 | Rhombus Protocol | Klaytn | $1.1k | $1.1k | 1 |
| 779 | Fringe V2 | zkSync Era | $1.1k | $12.0k | 6 |
| 780 | LayerBank | BSquared | $1.1k | $2.2M | 16 |
| 781 | LayerBank | Morph | $1.0k | $2.2M | 16 |
| 782 | Shoebill V2 | Mode | $1.0k | $306.9k | 11 |
| 783 | Segment Finance | BSquared | $1.0k | $344.1k | 6 |
| 784 | Gearbox | Lisk | $1.0k | $18.0M | 11 |
| 785 | Lendao | Solana | $1.0k | $1.0k | 1 |
| 786 | Avalon USDaLend | Sei | $975 | $51.8k | 6 |
| 787 | unFederalReserve | Ethereum | $948 | $948 | 1 |
| 788 | Ajna V2 | Polygon | $934 | $449.8k | 13 |
| 789 | Trustin Finance | Bitlayer | $897 | $897 | 1 |
| 790 | Spreads Finance Leverage | Ink | $882 | $882 | 1 |
| 791 | Rebalance Finance | Arbitrum | $879 | $882 | 3 |
| 792 | Glyph | Fraxtal | $859 | $859 | 1 |
| 793 | PrimeFi | Base | $853 | $15.2k | 3 |
| 794 | Mooncake Finance | Base | $848 | $1.1k | 2 |
| 795 | Edel | Ethereum | $843 | $843 | 1 |
| 796 | Avalon Finance | Taiko | $838 | $1.3M | 22 |
| 797 | Notional V3 | Arbitrum | $795 | $843 | 2 |
| 798 | Neku | Binance | $790 | $357.9k | 3 |
| 799 | Templar Protocol | Doge | $774 | $26.3M | 10 |
| 800 | Chedda Finance | Base | $770 | $770 | 1 |
| 801 | LayerBank | Hemi | $753 | $2.2M | 16 |
| 802 | FilDA | Arbitrum | $746 | $30.8k | 9 |
| 803 | Dolomite | X Layer | $713 | $237.7M | 7 |
| 804 | Peridot | Monad | $693 | $18.2k | 3 |
| 805 | Hakura Protocol | Optimism | $680 | $680 | 1 |
| 806 | LendLord | Manta | $660 | $660 | 1 |
| 807 | Fringe V2 | Arbitrum | $647 | $12.0k | 6 |
| 808 | LayerBank | Linea | $637 | $2.2M | 16 |
| 809 | Sumer.money | Monad | $631 | $1.0M | 13 |
| 810 | UdonFi Lending | Chromia | $628 | $628 | 1 |
| 811 | Metapoly | Ethereum | $621 | $621 | 2 |
| 812 | LayerBank | Scroll | $616 | $2.2M | 16 |
| 813 | Marinus | Harmony | $615 | $615 | 1 |
| 814 | Avalon Finance | BSquared | $606 | $1.3M | 22 |
| 815 | WePiggy | Aurora | $593 | $680.7k | 12 |
| 816 | PWN | Ethereum | $585 | $23.6k | 12 |
| 817 | 0xLend | Blast | $581 | $698 | 3 |
| 818 | Impermax V2 | Fantom | $575 | $536.3k | 15 |
| 819 | Evolve | Cronos | $554 | $554 | 1 |
| 820 | Meridian Lend | Taiko | $542 | $17.7k | 5 |
| 821 | Tarot | zkSync Era | $539 | $499.9k | 13 |
| 822 | Aloe | Linea | $537 | $64.6k | 5 |
| 823 | JIBLEND | JBC | $528 | $528 | 1 |
| 824 | Hundred Finance | xDai | $518 | $68.8k | 8 |
| 825 | Nebula Lending | Nibiru | $493 | $493 | 1 |
| 826 | Segment Finance | Op_Bnb | $484 | $344.1k | 6 |
| 827 | Silo V3 | Arbitrum | $480 | $1.9M | 6 |
| 828 | TermFinance Lend | Plasma | $478 | $2.7M | 5 |
| 829 | lendOS | Hemi | $471 | $23.2k | 2 |
| 830 | Impermax V3 | Unichain | $462 | $98.2k | 4 |
| 831 | Purrlend | Hyperliquid L1 | $452 | $452 | 2 |
| 832 | Bitlend | Bittorrent | $448 | $448 | 1 |
| 833 | BAO Markets | Ethereum | $445 | $445 | 1 |
| 834 | Ploutos Money | Plasma | $442 | $480 | 9 |
| 835 | YieldLend | Base | $439 | $439 | 1 |
| 836 | Venus Core Pool | Op_Bnb | $439 | $1.05B | 8 |
| 837 | ZenoLend | Unichain | $427 | $2.2k | 5 |
| 838 | CREAM Lending | Base | $417 | $128.5k | 5 |
| 839 | FilDA | Binance | $413 | $30.8k | 9 |
| 840 | L2FINANCE | Arbitrum | $392 | $392 | 1 |
| 841 | ZenoLend | Hemi | $389 | $2.2k | 5 |
| 842 | fMoney | Fantom | $387 | $392 | 2 |
| 843 | MahaLend | Arbitrum | $381 | $412 | 2 |
| 844 | SpiritSwap Lending | Fantom | $376 | $376 | 1 |
| 845 | WePiggy | Moonbeam | $356 | $680.7k | 12 |
| 846 | Impermax V2 | Scroll | $355 | $536.3k | 15 |
| 847 | PWN | Arbitrum | $346 | $23.6k | 12 |
| 848 | BonqDAO | Polygon | $334 | $334 | 1 |
| 849 | Peridot | Binance | $324 | $18.2k | 3 |
| 850 | Impermax V3 | Hyperliquid L1 | $323 | $98.2k | 4 |
| 851 | Moono Protocol | Solana | $313 | $313 | 1 |
| 852 | Segment Finance | CORE | $313 | $344.1k | 6 |
| 853 | Lila Finance | Arbitrum | $312 | $312 | 1 |
| 854 | Gearbox | Sonic | $310 | $18.0M | 11 |
| 855 | LayerBank | Bitlayer | $309 | $2.2M | 16 |
| 856 | Ooki | Arbitrum | $304 | $27.5k | 5 |
| 857 | Cerra | Cardano | $301 | $301 | 1 |
| 858 | Morpho Blue | Fraxtal | $291 | $7.54B | 41 |
| 859 | Kawa Finance | Sei | $285 | $285 | 1 |
| 860 | WePiggy | Oasis | $284 | $680.7k | 12 |
| 861 | Templar Protocol | Solana | $277 | $26.3M | 10 |
| 862 | SRWA Lending | Radix | $273 | $273 | 1 |
| 863 | Shoebill V1 | Kava | $270 | $7.7k | 2 |
| 864 | Evoq Finance | Binance | $269 | $269 | 1 |
| 865 | Meridian Lend | Fuse | $268 | $17.7k | 5 |
| 866 | Bank of Cronos Loans | Cronos | $262 | $262 | 1 |
| 867 | Avalon Finance | CORE | $257 | $1.3M | 22 |
| 868 | Jet Fixed Term | Solana | $256 | $256 | 1 |
| 869 | Mooncake Finance | Linea | $253 | $1.1k | 2 |
| 870 | Fuji V1 | Optimism | $243 | $157.6k | 5 |
| 871 | Avalon Finance | Mode | $240 | $1.3M | 22 |
| 872 | Impermax V2 | Linea | $230 | $536.3k | 15 |
| 873 | Hodltree | Polygon | $227 | $1.8k | 2 |
| 874 | Haven1 hLend | Haven1 | $218 | $218 | 1 |
| 875 | Elys Earn | Elys | $217 | $217 | 1 |
| 876 | Tarot | Scroll | $210 | $499.9k | 13 |
| 877 | Lava | Base | $208 | $380 | 2 |
| 878 | VMEX Finance | Base | $206 | $2.0k | 2 |
| 879 | Ajna V2 | Hemi | $202 | $449.8k | 13 |
| 880 | Ooki | Optimism | $197 | $27.5k | 5 |
| 881 | Liqee | Binance | $197 | $247 | 2 |
| 882 | Segment Finance | RSK | $187 | $344.1k | 6 |
| 883 | LayerBank | Nibiru | $185 | $2.2M | 16 |
| 884 | BaksDAO | Binance | $181 | $181 | 1 |
| 885 | Avalon Finance | ZetaChain | $181 | $1.3M | 22 |
| 886 | Fuji V2 | Arbitrum | $178 | $1.7k | 5 |
| 887 | Klap | Klaytn | $173 | $173 | 1 |
| 888 | Fuji V2 | Ethereum | $173 | $1.7k | 5 |
| 889 | DeerFi | Ethereum | $172 | $172 | 1 |
| 890 | Lava | Arbitrum | $172 | $380 | 2 |
| 891 | Jax Finance | Taiko | $167 | $167 | 1 |
| 892 | Augmented Finance | Avalanche | $165 | $327 | 4 |
| 893 | Midas Capital | Arbitrum | $165 | $103.5k | 4 |
| 894 | Tarot | Canto | $160 | $499.9k | 13 |
| 895 | Velkonix | MegaETH | $159 | $159 | 1 |
| 896 | DeFiner | Ethereum | $159 | $256 | 3 |
| 897 | HOPE Lend | Ethereum | $158 | $158 | 1 |
| 898 | Magnify Cash | World Chain | $157 | $157 | 1 |
| 899 | PolyLend | Polygon zkEVM | $156 | $156 | 1 |
| 900 | Augmented Finance | Ethereum | $151 | $327 | 4 |
| 901 | Roe Finance | Polygon | $139 | $218 | 3 |
| 902 | Avalon Finance | Scroll | $137 | $1.3M | 22 |
| 903 | Secured Finance Lending | Avalanche | $136 | $234.0k | 5 |
| 904 | Owna | Polygon zkEVM | $134 | $134 | 2 |
| 905 | Avalon Finance | Sei | $130 | $1.3M | 22 |
| 906 | Atlantis Loans | Dogechain | $127 | $2.9k | 4 |
| 907 | Bodh Finance | Boba | $125 | $125 | 1 |
| 908 | Goledo | Conflux | $121 | $121 | 1 |
| 909 | Sumer.money | Bitlayer | $117 | $1.0M | 13 |
| 910 | 0xLend | zkSync Era | $116 | $698 | 3 |
| 911 | Lucky Peaches | Hyperliquid L1 | $110 | $176 | 2 |
| 912 | Accumulated Finance Lending | Sapphire | $107 | $162.5k | 5 |
| 913 | FilDA | Polygon | $104 | $30.8k | 9 |
| 914 | Ajna V2 | Avalanche | $101 | $449.8k | 13 |
| 915 | Unilend V1 | Binance | $100 | $7.9k | 3 |
| 916 | Eden Finance | Asset Chain | $100 | $100 | 1 |
| 917 | DeFiner | Polygon | $97 | $256 | 3 |
| 918 | Tarot | Ethereum | $97 | $499.9k | 13 |
| 919 | Morpho Blue | Binance | $96 | $7.54B | 41 |
| 920 | AImstrong | Binance | $92 | $156 | 4 |
| 921 | LayerBank | zkLink | $92 | $2.2M | 16 |
| 922 | Slender | Stellar | $89 | $89 | 1 |
| 923 | Hundred Finance | Harmony | $86 | $68.8k | 8 |
| 924 | Midas Capital | Moonbeam | $86 | $103.5k | 4 |
| 925 | 88mph | Fantom | $84 | $346.5k | 4 |
| 926 | Morpho Blue | Sonic | $84 | $7.54B | 41 |
| 927 | Roe Finance | Ethereum | $78 | $218 | 3 |
| 928 | Magsinio | Sonic | $71 | $71 | 1 |
| 929 | Impermax V3 | Arbitrum | $68 | $98.2k | 4 |
| 930 | Lucky Peaches | Hemi | $66 | $176 | 2 |
| 931 | Dorian | CORE | $64 | $64 | 1 |
| 932 | Avalon Finance | DuckChain | $64 | $1.3M | 22 |
| 933 | Minterest | Morph | $64 | $86.9k | 4 |
| 934 | Tarot | Polygon | $62 | $499.9k | 13 |
| 935 | Fisclend Finance | World Chain | $56 | $59 | 3 |
| 936 | Channels Finance | Arbitrum | $54 | $14.1k | 3 |
| 937 | TermFinance Lend | Base | $54 | $2.7M | 5 |
| 938 | Jolt | Optimism | $52 | $52 | 1 |
| 939 | MYSO V2 | Ethereum | $51 | $19.4k | 7 |
| 940 | Liqee | Ethereum | $50 | $247 | 2 |
| 941 | Notional V3 | Ethereum | $49 | $843 | 2 |
| 942 | Impermax V2 | Blast | $48 | $536.3k | 15 |
| 943 | AImstrong | Base | $48 | $156 | 4 |
| 944 | 88mph | Avalanche | $46 | $346.5k | 4 |
| 945 | Flux Protocol | OKExChain | $45 | $72 | 6 |
| 946 | Exactly | Ethereum | $45 | $5.2M | 3 |
| 947 | Glori Finance | Arbitrum | $42 | $42 | 1 |
| 948 | FilDA | Elastos | $41 | $30.8k | 9 |
| 949 | dForce Lending | Optimism | $41 | $1.0M | 8 |
| 950 | Impermax V2 | Canto | $40 | $536.3k | 15 |
| 951 | LayerBank | Binance | $40 | $2.2M | 16 |
| 952 | Meow Protocol | Scroll | $38 | $38 | 2 |
| 953 | 88mph | Polygon | $37 | $346.5k | 4 |
| 954 | EraLend | Telos | $36 | $36 | 2 |
| 955 | Midas Capital | Polygon | $32 | $103.5k | 4 |
| 956 | Morpho Blue | 0G | $31 | $7.54B | 41 |
| 957 | MahaLend | Ethereum | $31 | $412 | 2 |
| 958 | Shoebill V2 | Klaytn | $30 | $306.9k | 11 |
| 959 | Ajna V2 | Filecoin | $30 | $449.8k | 13 |
| 960 | CygnusDAO | Polygon | $30 | $48 | 3 |
| 961 | Fuji V2 | Polygon | $29 | $1.7k | 5 |
| 962 | Flux Protocol | Binance | $26 | $72 | 6 |
| 963 | Silo V3 | Sonic | $26 | $1.9M | 6 |
| 964 | Omni Protocol | Ethereum | $25 | $25 | 1 |
| 965 | Keom Protocol | Polygon | $25 | $39 | 4 |
| 966 | PhoLend | CrossFi | $24 | $24 | 1 |
| 967 | Fuji V2 | Optimism | $24 | $1.7k | 5 |
| 968 | Wise Lending V2 | Ethereum | $24 | $27 | 2 |
| 969 | Sonne Finance | Optimism | $24 | $88.2k | 2 |
| 970 | KiloLend | Bitkub | $24 | $27 | 2 |
| 971 | Astrol | Eclipse | $23 | $23 | 1 |
| 972 | QuokkaLend | Morph | $23 | $23 | 1 |
| 973 | Strike | Ethereum | $21 | $21 | 1 |
| 974 | MYSO V2 | Telos | $21 | $19.4k | 7 |
| 975 | MultichainZ | Base | $21 | $31.9k | 5 |
| 976 | ELMA | Fantom | $20 | $20 | 1 |
| 977 | TermFinance Lend | Avalanche | $20 | $2.7M | 5 |
| 978 | PWN | Unichain | $20 | $23.6k | 12 |
| 979 | CygnusDAO | Arbitrum | $19 | $48 | 3 |
| 980 | dForce Lending | Arbitrum | $18 | $1.0M | 8 |
| 981 | VinuFinance | VinuChain | $18 | $18 | 1 |
| 982 | Onyx V2 | Ethereum | $17 | $17 | 1 |
| 983 | Ooki | Polygon | $17 | $27.5k | 5 |
| 984 | PWN | Optimism | $17 | $23.6k | 12 |
| 985 | ParaSpace Lending V1 | Polygon | $16 | $178.0k | 5 |
| 986 | AImstrong | Arbitrum | $16 | $156 | 4 |
| 987 | Ploutos Money | Polygon | $16 | $480 | 9 |
| 988 | Keom Protocol | Manta | $14 | $39 | 4 |
| 989 | Morpho Blue | Ink | $13 | $7.54B | 41 |
| 990 | PWN | Base | $13 | $23.6k | 12 |
| 991 | Fringe V2 | Base | $13 | $12.0k | 6 |
| 992 | Harbor Market | Binance | $12 | $12 | 1 |
| 993 | Wise Lending V1 | Ethereum | $12 | $12 | 1 |
| 994 | StackFi | Base | $12 | $12 | 2 |
| 995 | Nearlend DAO | Near | $11 | $11 | 1 |
| 996 | Novation | Blast | $11 | $11 | 1 |
| 997 | Ploutos Money | Katana | $11 | $480 | 9 |
| 998 | Augmented Finance | Binance | $11 | $327 | 4 |
| 999 | Vendor V2 | Superposition | $10 | $621.5k | 4 |
| 1000 | SMARDEX P2P Lending | Polygon | $10 | $4.7k | 5 |
| 1001 | AvoLend | Blast | $10 | $10 | 1 |
| 1002 | Blend Finance | Arbitrum | $8 | $4.3k | 4 |
| 1003 | ZenoLend | Soneium | $8 | $2.2k | 5 |
| 1004 | MultichainZ | Arbitrum | $8 | $31.9k | 5 |
| 1005 | Ploutos Money | Base | $8 | $480 | 9 |
| 1006 | Impermax V2 | Mantle | $8 | $536.3k | 15 |
| 1007 | EcoDeFi | Binance | $7 | $7 | 1 |
| 1008 | iLend V2 | Injective | $7 | $7 | 1 |
| 1009 | Xpert | Base | $7 | $8 | 2 |
| 1010 | Size Lending | Base | $6 | $6 | 1 |
| 1011 | OmniBTC | Base | $6 | $1.7M | 8 |
| 1012 | Shoebill V2 | Fuse | $5 | $306.9k | 11 |
| 1013 | OmniBTC | Arbitrum | $5 | $1.7M | 8 |
| 1014 | Teller | Binance | $5 | $892.8k | 9 |
| 1015 | fMoney | Sonic | $5 | $392 | 2 |
| 1016 | Rho Markets | Scroll | $5 | $5 | 1 |
| 1017 | ZenoLend | Story | $4 | $2.2k | 5 |
| 1018 | HyperLoan | BESC Hyperchain | $4 | $4 | 1 |
| 1019 | Arbor Finance | Ethereum | $4 | $4 | 1 |
| 1020 | Gearbox | Binance | $4 | $18.0M | 11 |
| 1021 | Unilend V2 | Ethereum | $4 | $4 | 1 |
| 1022 | Granary Finance | Ethereum | $4 | $152.1k | 8 |
| 1023 | KiloLend | Klaytn | $3 | $27 | 2 |
| 1024 | LayerBank | Mode | $3 | $2.2M | 16 |
| 1025 | Ploutos Money | Avalanche | $3 | $480 | 9 |
| 1026 | iLend V1 | Injective | $3 | $3 | 1 |
| 1027 | AntiHero Finance | Arbitrum | $3 | $3 | 1 |
| 1028 | Wise Lending V2 | Arbitrum | $3 | $27 | 2 |
| 1029 | Bitlen Finance | BSquared | $3 | $3 | 2 |
| 1030 | Nusa | Lisk | $3 | $3 | 2 |
| 1031 | Rebalance Finance | Binance | $2 | $882 | 3 |
| 1032 | Themis Protocol | Arbitrum | $2 | $2 | 1 |
| 1033 | Blend Finance | Base | $2 | $4.3k | 4 |
| 1034 | Ajna V2 | Blast | $2 | $449.8k | 13 |
| 1035 | Hundred Finance | Optimism | $2 | $68.8k | 8 |
| 1036 | Fisclend Finance | Sonic | $2 | $59 | 3 |
| 1037 | Snail Finance | Base | $2 | $2 | 1 |
| 1038 | Floe Labs | Base | $2 | $2 | 1 |
| 1039 | LND | Sonic | $2 | $2 | 2 |
| 1040 | Yusan | Base | $2 | $60.8k | 6 |
| 1041 | OmniBTC | Ethereum | $2 | $1.7M | 8 |
| 1042 | Hundred Finance | Moonriver | $2 | $68.8k | 8 |
| 1043 | ZenyDex | Base | $1 | $1 | 1 |
| 1044 | PWN | xDai | $1 | $23.6k | 12 |
| 1045 | Rebalance Finance | Base | $1 | $882 | 3 |
| 1046 | Rikkei Finance | Binance | $1 | $1 | 1 |
| 1047 | Xpert | Ink | $1 | $8 | 2 |
| 1048 | Ajna V2 | Binance | $1 | $449.8k | 13 |
| 1049 | Fisclend Finance | ApeChain | $1 | $59 | 3 |
| 1050 | Vendor V1 | Arbitrum | $1 | $1 | 2 |
| 1051 | Avalon USDaLend | Zircuit | $1 | $51.8k | 6 |
| 1052 | Tempest Capital | Optimism | $1 | $1 | 2 |
| 1053 | Yusan | Arbitrum | $1 | $60.8k | 6 |
| 1054 | KLend | Binance | $1 | $1.4k | 2 |
| 1055 | BetterBank | Pulse | $1 | $1 | 1 |
| 1056 | FilDA | REI | $1 | $30.8k | 9 |
| 1057 | Usury Finance | Mantle | $1 | $1 | 2 |
| 1058 | Shoebill V2 | ZetaChain | $1 | $306.9k | 11 |
| 1059 | Chee Finance | Meter | $1 | $9.1k | 3 |
| 1060 | xBank Finance | zkSync Era | $0 | $0 | 1 |
| 1061 | Fusefi Lending | Fuse | $0 | $0 | 1 |
| 1062 | Quantus Lend | MegaETH | $0 | $0 | 2 |
| 1063 | OmniBTC | Polygon | $0 | $1.7M | 8 |
| 1064 | Avalon USDaLend | Taiko | $0 | $51.8k | 6 |
| 1065 | Usury Finance | Sonic | $0 | $1 | 2 |
| 1066 | Leaper Finance | Blast | $0 | $0 | 1 |
| 1067 | PWN | Cronos | $0 | $23.6k | 12 |
| 1068 | Granary Finance | Base | $0 | $152.1k | 8 |
| 1069 | AImstrong | ZetaChain | $0 | $156 | 4 |
| 1070 | StackFi | Avalanche | $0 | $12 | 2 |
| 1071 | Ploutos Money | Hemi | $0 | $480 | 9 |
| 1072 | SwirlLend | Base | $0 | $0 | 2 |
| 1073 | PaperDAO | EthereumPoW | $0 | $0 | 1 |
| 1074 | OmniBTC | Optimism | $0 | $1.7M | 8 |
| 1075 | Apricot Finance | Solana | $0 | $0 | 1 |
| 1076 | CashCow Finance | Binance | $0 | $0 | 1 |
| 1077 | Mare Finance V2 | Kava | $0 | $0 | 1 |
| 1078 | Sumer.money | zkLink | $0 | $1.0M | 13 |
| 1079 | Soda Protocol | Solana | $0 | $0 | 1 |
| 1080 | Ploutos Money | Hyperliquid L1 | $0 | $480 | 9 |
| 1081 | Reax Lending | Mantle | $0 | $0 | 1 |
| 1082 | DeFiner | OKExChain | $0 | $256 | 3 |
| 1083 | Hashstack | Starknet | $0 | $0 | 1 |
| 1084 | WePiggy | Moonriver | $0 | $680.7k | 12 |
| 1085 | Timeswap V2 | X Layer | $0 | $294.8k | 10 |
| 1086 | Trava Finance | Fantom | $0 | $60.6k | 2 |
| 1087 | PWN | Linea | $0 | $23.6k | 12 |
| 1088 | MilkyWay Protocol Milkomeda | Milkomeda | $0 | $0 | 1 |
| 1089 | 0xLend | Kucoin | $0 | $698 | 3 |
| 1090 | UncleSam Protocol | Base | $0 | $0 | 1 |
| 1091 | FilDA | Kava | $0 | $30.8k | 9 |
| 1092 | OmniBTC | Avalanche | $0 | $1.7M | 8 |
| 1093 | Bitlen Finance | CORE | $0 | $3 | 2 |
| 1094 | EraLend | zkSync Era | $0 | $36 | 2 |
| 1095 | Nyke Finance | EthereumClassic | $0 | $0 | 1 |
| 1096 | Omnidex Lend | Telos | $0 | $0 | 1 |
| 1097 | Stake1 | Fantom | $0 | $0 | 1 |
| 1098 | Promethium | Arbitrum | $0 | $0 | 1 |
| 1099 | ForTube | Ethereum | $0 | $0 | 5 |
| 1100 | Hundred Finance | Ethereum | $0 | $68.8k | 8 |
| 1101 | PWN | Binance | $0 | $23.6k | 12 |
| 1102 | Aurum old | Sonic | $0 | $0 | 1 |
| 1103 | Fenrir Finance | Binance | $0 | $0 | 1 |
| 1104 | OmniBTC | Binance | $0 | $1.7M | 8 |
| 1105 | Merchant Finance | Merlin | $0 | $0 | 2 |
| 1106 | Mars Lend | Osmosis | $0 | $24.4k | 3 |
| 1107 | Sohei | Arbitrum | $0 | $0 | 1 |
| 1108 | Kokomo Finance | Arbitrum | $0 | $0 | 2 |
| 1109 | WePiggy | Harmony | $0 | $680.7k | 12 |
| 1110 | Mare Finance V1 | Kava | $0 | $0 | 1 |
| 1111 | WePiggy | OKExChain | $0 | $680.7k | 12 |
| 1112 | Toreus | Kava | $0 | $0 | 1 |
| 1113 | Shoebill V2 | Metis | $0 | $306.9k | 11 |
| 1114 | Annex | Kava | $0 | $3.7k | 3 |
| 1115 | Aave V3 | Harmony | $0 | $13.92B | 22 |
| 1116 | Morpho Blue | Mode | $0 | $7.54B | 41 |
| 1117 | Morpho Blue | xDai | $0 | $7.54B | 41 |
| 1118 | Morpho Blue | Botanix | $0 | $7.54B | 41 |
| 1119 | Morpho Blue | Corn | $0 | $7.54B | 41 |
| 1120 | Morpho Blue | Zircuit | $0 | $7.54B | 41 |
| 1121 | Morpho Blue | Bitlayer | $0 | $7.54B | 41 |
| 1122 | Morpho Blue | Linea | $0 | $7.54B | 41 |
| 1123 | Maple | Solana | $0 | $2.27B | 2 |
| 1124 | Euler V2 | Mantle | $0 | $337.3M | 16 |
| 1125 | Euler V2 | Swellchain | $0 | $337.3M | 16 |
| 1126 | Dolomite | Polygon zkEVM | $0 | $237.7M | 7 |
| 1127 | Dolomite | Botanix | $0 | $237.7M | 7 |
| 1128 | TermMax | BSquared | $0 | $32.7M | 9 |
| 1129 | TermMax | Robinhood Chain | $0 | $32.7M | 9 |
| 1130 | TermMax | Hyperliquid L1 | $0 | $32.7M | 9 |
| 1131 | Templar Protocol | Litecoin | $0 | $26.3M | 10 |
| 1132 | Wing Finance | OKExChain | $0 | $4.7M | 5 |
| 1133 | Wing Finance | OntologyEVM | $0 | $4.7M | 5 |
| 1134 | ZeroLend Lending | Zircuit | $0 | $3.2M | 11 |
| 1135 | ZeroLend Lending | Corn | $0 | $3.2M | 11 |
| 1136 | Hyperbeat USD | Ethereum | $0 | $2.4M | 2 |
| 1137 | LayerBank | Mint | $0 | $2.2M | 16 |
| 1138 | Silo V3 | MegaETH | $0 | $1.9M | 6 |
| 1139 | Avalon Finance | Corn | $0 | $1.3M | 22 |
| 1140 | Silo V1 | Sonic | $0 | $1.2M | 5 |
| 1141 | Sumer.money | BSquared | $0 | $1.0M | 13 |
| 1142 | dForce Lending | Polygon | $0 | $1.0M | 8 |
| 1143 | dForce Lending | Kava | $0 | $1.0M | 8 |
| 1144 | dForce Lending | Avalanche | $0 | $1.0M | 8 |
| 1145 | dForce Lending | Conflux | $0 | $1.0M | 8 |
| 1146 | WePiggy | Heco | $0 | $680.7k | 12 |
| 1147 | Ajna V2 | Mode | $0 | $449.8k | 13 |
| 1148 | Ajna V2 | Linea | $0 | $449.8k | 13 |
| 1149 | Nolus Protocol | Neutron | $0 | $350.0k | 3 |
| 1150 | Shoebill V2 | WEMIX | $0 | $306.9k | 11 |
| 1151 | Shoebill V2 | Kroma | $0 | $306.9k | 11 |
| 1152 | Timeswap V2 | Polygon zkEVM | $0 | $294.8k | 10 |
| 1153 | Timeswap V2 | inEVM | $0 | $294.8k | 10 |
| 1154 | Demeter | Heco | $0 | $281.4k | 2 |
| 1155 | Secured Finance Lending | Polygon zkEVM | $0 | $234.0k | 5 |
| 1156 | Sturdy V2 | Sei | $0 | $214.0k | 6 |
| 1157 | Deepr Finance | ShimmerEVM | $0 | $209.8k | 2 |
| 1158 | ParaSpace Lending V1 | Moonbeam | $0 | $178.0k | 5 |
| 1159 | Astaria V2 | Ethereum | $0 | $81.9k | 2 |
| 1160 | Sturdy V1 | Fantom | $0 | $76.7k | 2 |
| 1161 | Aloe | Ethereum | $0 | $64.6k | 5 |
| 1162 | Avalon USDaLend | Corn | $0 | $51.8k | 6 |
| 1163 | MultichainZ | Plume | $0 | $31.9k | 5 |
| 1164 | FilDA | Heco | $0 | $30.8k | 9 |
| 1165 | Mars Lend | Terra | $0 | $24.4k | 3 |
| 1166 | PWN | Mantle | $0 | $23.6k | 12 |
| 1167 | PWN | World Chain | $0 | $23.6k | 12 |
| 1168 | MYSO V2 | Evmos | $0 | $19.4k | 7 |
| 1169 | MYSO V2 | Base | $0 | $19.4k | 7 |
| 1170 | MYSO V2 | Linea | $0 | $19.4k | 7 |
| 1171 | Meridian Lend | Taraxa | $0 | $17.7k | 5 |
| 1172 | Umee | Umee | $0 | $16.0k | 2 |
| 1173 | Vee Finance | Heco | $0 | $13.0k | 2 |
| 1174 | MYSO V1 | Arbitrum | $0 | $9.7k | 2 |
| 1175 | Polter Finance | Sonic | $0 | $8.1k | 3 |
| 1176 | SMARDEX P2P Lending | Binance | $0 | $4.7k | 5 |
| 1177 | SMARDEX P2P Lending | Base | $0 | $4.7k | 5 |
| 1178 | SMARDEX P2P Lending | Arbitrum | $0 | $4.7k | 5 |
| 1179 | Blend Finance | BEVM | $0 | $4.3k | 4 |
| 1180 | Atlantis Loans | Polygon | $0 | $2.9k | 4 |
| 1181 | Atlantis Loans | Binance | $0 | $2.9k | 4 |
| 1182 | MANTRA DAO | Polygon | $0 | $2.4k | 3 |
| 1183 | MANTRA DAO | Binance | $0 | $2.4k | 3 |
| 1184 | Pike V1 | Ethereum | $0 | $1.7k | 4 |
| 1185 | Pike V1 | Arbitrum | $0 | $1.7k | 4 |
| 1186 | Pike V1 | Optimism | $0 | $1.7k | 4 |
| 1187 | Metapoly | Kava | $0 | $621 | 2 |
| 1188 | Ploutos Money | Ethereum | $0 | $480 | 9 |
| 1189 | Ploutos Money | Arbitrum | $0 | $480 | 9 |
| 1190 | Purrlend | MegaETH | $0 | $452 | 2 |
| 1191 | Augmented Finance | xDai | $0 | $327 | 4 |
| 1192 | Roe Finance | Arbitrum | $0 | $218 | 3 |
| 1193 | Owna | Polygon | $0 | $134 | 2 |
| 1194 | Flux Protocol | Ethereum | $0 | $72 | 6 |
| 1195 | Flux Protocol | Polygon | $0 | $72 | 6 |
| 1196 | Flux Protocol | Arbitrum | $0 | $72 | 6 |
| 1197 | Flux Protocol | Conflux | $0 | $72 | 6 |
| 1198 | CygnusDAO | Polygon zkEVM | $0 | $48 | 3 |
| 1199 | Keom Protocol | Astar zkEVM | $0 | $39 | 4 |
| 1200 | Keom Protocol | Polygon zkEVM | $0 | $39 | 4 |
| 1201 | Meow Protocol | Ethereum | $0 | $38 | 2 |
| 1202 | LND | Hyperliquid L1 | $0 | $2 | 2 |
| 1203 | Vendor V1 | Ethereum | $0 | $1 | 2 |
| 1204 | Tempest Capital | Base | $0 | $1 | 2 |
| 1205 | Quantus Lend | Monad | $0 | $0 | 2 |
| 1206 | SwirlLend | Linea | $0 | $0 | 2 |
| 1207 | ForTube | Binance | $0 | $0 | 5 |
| 1208 | ForTube | IoTeX | $0 | $0 | 5 |
| 1209 | ForTube | OKExChain | $0 | $0 | 5 |
| 1210 | ForTube | Polygon | $0 | $0 | 5 |
| 1211 | Merchant Finance | Linea | $0 | $0 | 2 |
| 1212 | Kokomo Finance | Optimism | $0 | $0 | 2 |
| 1213 | Anchor | Avalanche | $0 | $0 | 2 |
| 1214 | Anchor | Terra | $0 | $0 | 2 |
| 1215 | BondAppetit | Ethereum | $0 | $0 | 1 |
| 1216 | Ruler | Ethereum | $0 | $0 | 1 |
| 1217 | Rabbit Finance | Binance | $0 | $0 | 1 |
| 1218 | LendHub | Heco | $0 | $0 | 1 |
| 1219 | Acumen | Solana | $0 | $0 | 1 |
| 1220 | Karura Dollar (kUSD) | Karura | $0 | $0 | 1 |
| 1221 | Mensa Protocol | Fantom | $0 | $0 | 1 |
| 1222 | Pilot Protocol | Heco | $0 | $0 | 1 |
| 1223 | Pizza | EOS | $0 | $0 | 1 |
| 1224 | Genshiro | Genshiro | $0 | $0 | 1 |
| 1225 | Amy Finance | Arbitrum | $0 | $0 | 1 |
| 1226 | Blizz Finance | Avalanche | $0 | $0 | 1 |
| 1227 | Xensa | OKExChain | $0 | $0 | 1 |
| 1228 | FreeLiquid | Ethereum | $0 | $0 | 1 |
| 1229 | WaterLoan | CSC | $0 | $0 | 2 |
| 1230 | WaterLoan | smartBCH | $0 | $0 | 2 |
| 1231 | Agile Finance | Cronos | $0 | $0 | 1 |
| 1232 | Meld | Cardano | $0 | $0 | 1 |
| 1233 | Valas Finance | Binance | $0 | $0 | 1 |
| 1234 | 0vix | Polygon | $0 | $0 | 2 |
| 1235 | 0vix | Polygon zkEVM | $0 | $0 | 2 |
| 1236 | Coslend | Evmos | $0 | $0 | 1 |
| 1237 | Everlend | Solana | $0 | $0 | 1 |
| 1238 | Sushi Kashi | Ethereum | $0 | $0 | 5 |
| 1239 | Sushi Kashi | Binance | $0 | $0 | 5 |
| 1240 | Sushi Kashi | Polygon | $0 | $0 | 5 |
| 1241 | Sushi Kashi | Avalanche | $0 | $0 | 5 |
| 1242 | Sushi Kashi | Arbitrum | $0 | $0 | 5 |
| 1243 | Parallel Polkadot Lending | Parallel | $0 | $0 | 2 |
| 1244 | Parallel Polkadot Lending | Heiko | $0 | $0 | 2 |
| 1245 | SSAP | Oasis | $0 | $0 | 2 |
| 1246 | SSAP | CLV | $0 | $0 | 2 |
| 1247 | Brainiac Finance | GodwokenV1 | $0 | $0 | 1 |
| 1248 | Joe Lend | Avalanche | $0 | $0 | 1 |
| 1249 | CroLend Finance | Cronos | $0 | $0 | 1 |
| 1250 | RealT RMM Marketplace | xDai | $0 | $0 | 1 |
| 1251 | Lenen | Vision | $0 | $0 | 1 |
| 1252 | WEMIX.FI Lend | WEMIX | $0 | $0 | 1 |
| 1253 | Hadouken Lend | GodwokenV1 | $0 | $0 | 1 |
| 1254 | Sovryn Lend | RSK | $0 | $0 | 1 |
| 1255 | DebtDAO | Ethereum | $0 | $0 | 1 |
| 1256 | Goldbank Finance | Arbitrum | $0 | $0 | 1 |
| 1257 | Paribus | Arbitrum | $0 | $0 | 1 |
| 1258 | Tropykus zkEVM | Polygon zkEVM | $0 | $0 | 1 |
| 1259 | zkLend | Starknet | $0 | $0 | 1 |
| 1260 | Tashi | Evmos | $0 | $0 | 1 |
| 1261 | Magnate Finance | Base | $0 | $0 | 1 |
| 1262 | Lendora Protocol | Scroll | $0 | $0 | 1 |
| 1263 | Chimeradex Lend | Arbitrum | $0 | $0 | 2 |
| 1264 | Chimeradex Lend | Scroll | $0 | $0 | 2 |
| 1265 | Yuzu Market | Horizen EON | $0 | $0 | 1 |
| 1266 | Alien Finance | Blast | $0 | $0 | 1 |
| 1267 | Altr Lend | Polygon | $0 | $0 | 1 |
| 1268 | Lumin Finance | Arbitrum | $0 | $0 | 1 |
| 1269 | Nimbora Lending | Starknet | $0 | $0 | 1 |
| 1270 | Joltify Lend | Joltify | $0 | $0 | 1 |
| 1271 | Percentme | Bahamut | $0 | $0 | 1 |
| 1272 | NetWeave Lending | Mode | $0 | $0 | 1 |
| 1273 | Pu239 | Map | $0 | $0 | 1 |
| 1274 | Sorta Finance | Arbitrum | $0 | $0 | 1 |
| 1275 | Firoza Finance | HAQQ | $0 | $0 | 1 |
| 1276 | Unleash Protocol | Story | $0 | $0 | 1 |
| 1277 | AlphaLend | Sui | $0 | $0 | 1 |
| 1278 | Teralend | Flare | $0 | $0 | 1 |
| 1279 | Palomino Finance | Saga | $0 | $0 | 1 |
| 1280 | AurumSwap | Binance | $0 | $0 | 1 |
| 1281 | Market | Fantom | $0 | $-1,329 | 2 |
| 1282 | Market | Polygon | $-1,329 | $-1,329 | 2 |
| 1283 | Pinjam Labs | Kava | $-1,655 | $-1,655 | 1 |
