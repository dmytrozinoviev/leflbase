"""B5b (2026-09-28): пулы, в которые контракт v5 (MorphoLiquidatorV5) свопает напрямую.

v5 вызывает `pool.swap` сам, без роутера, поэтому годится любой UniV3-совместимый пул:
Uniswap V3, Aerodrome SlipStream (старая фабрика 0x5e7BB104 и SlipStream-3 0xf8f2eB49),
PancakeSwap V3. Роутер v4 видел только старую фабрику SlipStream — 4 из 5 пулов победителя
15.09 (cbXRP, $9 032 прибыли) были ему недоступны.

Таблица — СОСТАВ, а не состояние: адрес, площадка, пара. Живые L / sqrtP / fee() / балансы
читает services/v5_pool_state (раз в MORPHO_V5_POOL_REFRESH_SEC), а без свежего состояния
пул в маршрут не попадает. `res*_usd` и `fee_ppm` ниже — снимок в момент генерации, только для
чтения человеком и порядка пулов внутри пары.

Сгенерировано scripts/b5b_discover_pools.py (getPool() четырёх фабрик × пары периметра,
порог — резерв ≥ $5k на каждой стороне):
    # generated 2026-09-28 07:15 UTC via https://base-rpc.publicnode.com; prices: AAVE 149, EURC 1.137, KTA 0.0783, LBTC 8.326e+04, SOL 118.6, USDC 1, USDe 1, WETH 2648, cbADA 0.2454, cbBTC 8.305e+04, cbDOGE 0.0938, cbETH 3020, cbXRP 1.487, ezETH 2871, tBTC 8.301e+04, weETH 2925, wrsETH 2841, wstETH 3297
"""
from __future__ import annotations

# Газ — по квитанциям форка 15.09 (B5 scripts/v5/receipt_gas_replay.sh и B5b forge-тест):
#   1 нога  SlipStream-3 → Uni                          =   485 641 (модель 510k)
#   3 ноги  5 × SlipStream-3 + 1 × Uni (победитель)     = 1 287 908 (модель 1 350k)
#   4 ноги  3 × SS-3 + 3 × Uni + SS + Pancake (движок)  ≈ 1 475 000 (модель 1 480k)
# База ≈ 200k (21k tx + calldata + Morpho.liquidate ~100k + предпроверка), нога ≈ 20k (обвязка,
# balanceOf), хоп SlipStream ≈ 200k (динамическая комиссия: TWAP observe() внутри пула — и у
# SlipStream-3, и у старой фабрики), Uniswap V3 ≈ 90k, Pancake ≈ 130k. Модель в ±5%, сверху —
# MORPHO_V5_GAS_LIMIT_MULT.
V5_GAS_BASE: int = 200_000
V5_GAS_PER_LEG: int = 20_000
V5_GAS_PER_HOP: dict[str, int] = {
    "slipstream3": 200_000,
    "slipstream":  200_000,
    "slipstreamN": 200_000,   # NF 05.11: фабрика Aerodrome CL 0x9cb22058 (тот же код пула, что SlipStream)
    "slipstream2": 200_000,   # NF 05.11: фабрика Aerodrome CL 0xade65c38
    "pancake":     130_000,
    "uniswap":      90_000,
}
# MP4 (27.10): газ на пересечение инициализированного тика (модель тиков роутера). Калибровка — реплей 24.10.
V5_GAS_PER_TICK_CROSS: int = 13_000   # 24.10 cbETH 4 ноги: 31 тик, tx ≈1.705M против 1.30M модели
# BR6 (2026-10-05): надбавка газа по залогу, когда модель «хоп = константа» не держит. cbZEC: eth_call
# на архиве (scripts/br6_zec_callsim.py, приз 28.09) — 1 нога SS-3 cbZEC/USDC на 30.41 cbZEC = 719k
# исполнения против 420k модели, план движка (3 ноги) — 914k против 730k; перевод самого нативного
# cbZEC — 42k, как USDC, т.е. лишнее — пересечения тиков концентрированного пула. +330k покрывает оба
# (с MORPHO_V5_GAS_LIMIT_MULT 1.3: 975k / 1.38M лимита против ~750k / ~955k с базой tx).
V5_GAS_EXTRA_BY_COLLATERAL: dict[str, int] = {
    "cbZEC": 330_000,
    # PERIMETER_EXTRA (22.10): cbHYPE — тот же нативный токен Base и одна нога SlipStream-3 к USDC, что у cbZEC;
    # замера нет — надбавка cbZEC с запасом (лимит, не расход: на Base платим за израсходованный газ).
    "cbHYPE": 330_000,
}

V5_POOLS: list[dict] = [
    {"pool": "0xC562998555779318B85284b7af71BEBb2ada3461", "venue": "uniswap", "t0": "AAVE", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 498321, "res0_usd": 34135, "res1_usd": 35877},
    {"pool": "0xE846373C1a92B167b4E9cd5d8E4d6B1Db9E90EC7", "venue": "slipstream", "t0": "EURC", "t1": "USDC", "fee_ppm": 73, "vdepth_usd": 110699933, "res0_usd": 1038282, "res1_usd": 226624},
    {"pool": "0xf39B7c34BE147F5DC1bC374f27AF2E9f03AD3113", "venue": "slipstream3", "t0": "EURC", "t1": "USDC", "fee_ppm": 73, "vdepth_usd": 330739582, "res0_usd": 392660, "res1_usd": 91627},
    {"pool": "0xc5E51044eB7318950B1aFb044FccFb25782C48c1", "venue": "slipstream", "t0": "EURC", "t1": "USDC", "fee_ppm": 73, "vdepth_usd": 182694538, "res0_usd": 146879, "res1_usd": 25847},
    {"pool": "0x1Ca42C7219F0cB1B67927e26502320cB98F725bd", "venue": "pancake", "t0": "EURC", "t1": "USDC", "fee_ppm": 100, "vdepth_usd": 834930, "res0_usd": 128101, "res1_usd": 6017},
    {"pool": "0x7279c08A36333e12c3Fc81747963264c100D66fB", "venue": "uniswap", "t0": "EURC", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 4172848, "res0_usd": 50803, "res1_usd": 20547},
    {"pool": "0x03d8219070e54a55a9CE60889EAD2ffD18eB6aa9", "venue": "uniswap", "t0": "EURC", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 238685, "res0_usd": 14873, "res1_usd": 13476},
    {"pool": "0xb07d7EeCe8866E549601AF5C7622D8cdbEdC914e", "venue": "slipstream", "t0": "EURC", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 9314042, "res0_usd": 137077, "res1_usd": 169130},
    {"pool": "0x1cCA8388E671e83010843a1A0535B04F2D7E946B", "venue": "uniswap", "t0": "SOL", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 555424, "res0_usd": 20049, "res1_usd": 36770},
    {"pool": "0x04d25d8f94A2018F8DdDe1E7941c625FA1a2c7cE", "venue": "pancake", "t0": "SOL", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 785619, "res0_usd": 25255, "res1_usd": 17565},
    {"pool": "0xab07dE353E15b80fa3B4224D5C8fDF3Ac9F50670", "venue": "pancake", "t0": "SOL", "t1": "WETH", "fee_ppm": 500, "vdepth_usd": 12879279, "res0_usd": 111945, "res1_usd": 241069},
    {"pool": "0x8Df6dd38D718bD726374521c2DcFE90Eb9CB7d43", "venue": "pancake", "t0": "SOL", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 6008339, "res0_usd": 228929, "res1_usd": 245257},
    {"pool": "0x415c88A05B75d1a65822d899f4A78b4C0D7CbefD", "venue": "pancake", "t0": "SOL", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 544178, "res0_usd": 7072, "res1_usd": 10105},
    {"pool": "0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef", "venue": "uniswap", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 61837434, "res0_usd": 5137805, "res1_usd": 3385858},
    {"pool": "0x3e66e55e97ce60096f74b7C475e8249f2D31a9fb", "venue": "slipstream", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 344, "vdepth_usd": 36119842, "res0_usd": 4788585, "res1_usd": 2588192},
    {"pool": "0x4e962BB3889Bf030368F56810A9c96B83CB3E778", "venue": "slipstream", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 472, "vdepth_usd": 154581688, "res0_usd": 2152430, "res1_usd": 2866755},
    {"pool": "0x160D7E9d948B16c163332a277b393c288408eb12", "venue": "slipstream3", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 176, "vdepth_usd": 155921227, "res0_usd": 2457463, "res1_usd": 2484586},
    {"pool": "0xeC558e484cC9f2210714E345298fdc53B253c27D", "venue": "uniswap", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 3000, "vdepth_usd": 13838938, "res0_usd": 1138162, "res1_usd": 643733},
    {"pool": "0xb94b22332ABf5f89877A14Cc88f2aBC48c34B3Df", "venue": "pancake", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 14887238, "res0_usd": 743044, "res1_usd": 999882},
    {"pool": "0x26e263efdc91f0d3279E2Ec2Bd58A7Ca5C2fCE62", "venue": "pancake", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 1893093, "res0_usd": 78270, "res1_usd": 147242},
    {"pool": "0x9D14ff91AE2c6e3D1A760542248B6c7F206894b0", "venue": "slipstream3", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 172, "vdepth_usd": 6829510, "res0_usd": 139293, "res1_usd": 71158},
    {"pool": "0x748Bb91Fc5F4200302D9A79185bC161260a1B461", "venue": "pancake", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 69577, "res0_usd": 13385, "res1_usd": 16001},
    {"pool": "0x3733cbB1402C788900A0A152e61c9aA31888FB95", "venue": "uniswap", "t0": "USDC", "t1": "cbXRP", "fee_ppm": 10000, "vdepth_usd": 119300, "res0_usd": 47133, "res1_usd": 22524},
    {"pool": "0xedAf6Ca46FB852D4AB0A2e9449d267cf03213F05", "venue": "uniswap", "t0": "USDe", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 415187729, "res0_usd": 214526, "res1_usd": 785959},
    {"pool": "0x4a79B0168296c0eF7b8F314973B82aD406a29f1B", "venue": "slipstream", "t0": "WETH", "t1": "AAVE", "fee_ppm": 3000, "vdepth_usd": 10707832, "res0_usd": 404765, "res1_usd": 1101987},
    {"pool": "0x2e86514CFd61Fb19c5cf2b879d536D273d6E693d", "venue": "uniswap", "t0": "WETH", "t1": "AAVE", "fee_ppm": 3000, "vdepth_usd": 1691285, "res0_usd": 206251, "res1_usd": 85256},
    {"pool": "0xaa5fE7dCC07DCB8B7AFCd1B93874e7Cb1e0Ab50b", "venue": "slipstream3", "t0": "WETH", "t1": "EURC", "fee_ppm": 500, "vdepth_usd": 62424436, "res0_usd": 507636, "res1_usd": 349707},
    {"pool": "0xb4a43D89B5d356065646389fD677cA762EFcD780", "venue": "pancake", "t0": "WETH", "t1": "EURC", "fee_ppm": 500, "vdepth_usd": 243078, "res0_usd": 19499, "res1_usd": 31438},
    {"pool": "0x5d4e504EB4c526995E0cC7A6E327FDa75D8B52b5", "venue": "slipstream", "t0": "WETH", "t1": "EURC", "fee_ppm": 150, "vdepth_usd": 127066, "res0_usd": 15585, "res1_usd": 5343},
    {"pool": "0x8d421B0D641193D67Dd1aa024DAb17fcdE0BfC89", "venue": "uniswap", "t0": "WETH", "t1": "KTA", "fee_ppm": 10000, "vdepth_usd": 113558, "res0_usd": 15063, "res1_usd": 56458},
    {"pool": "0x46D710c35BdfB800a18A820712310048Ef8B5256", "venue": "slipstream", "t0": "WETH", "t1": "KTA", "fee_ppm": 2500, "vdepth_usd": 538566, "res0_usd": 13843, "res1_usd": 46588},
    {"pool": "0x6c561B446416E1A00E8E93E221854d6eA4171372", "venue": "uniswap", "t0": "WETH", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 2157804548, "res0_usd": 93332676, "res1_usd": 62092849},
    {"pool": "0x3FE04A59Ebd38cF06080a6F60a98D124eb59392A", "venue": "slipstream3", "t0": "WETH", "t1": "USDC", "fee_ppm": 525, "vdepth_usd": 911314326, "res0_usd": 5266982, "res1_usd": 5501839},
    {"pool": "0xd0b53D9277642d899DF5C87A3966A349A798F224", "venue": "uniswap", "t0": "WETH", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 67473716, "res0_usd": 5581386, "res1_usd": 4082512},
    {"pool": "0xb2cc224c1c9feE385f8ad6a55b4d94E92359DC59", "venue": "slipstream", "t0": "WETH", "t1": "USDC", "fee_ppm": 654, "vdepth_usd": 250070628, "res0_usd": 4658578, "res1_usd": 3585401},
    {"pool": "0x72AB388E2E2F6FaceF59E3C3FA2C4E29011c2D38", "venue": "pancake", "t0": "WETH", "t1": "USDC", "fee_ppm": 100, "vdepth_usd": 45560882, "res0_usd": 3096615, "res1_usd": 1776409},
    {"pool": "0xB775272E537cc670C65DC852908aD47015244EaF", "venue": "pancake", "t0": "WETH", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 10302938, "res0_usd": 627357, "res1_usd": 662141},
    {"pool": "0x0b1C2DCbBfA744ebD3fC17fF1A96A1E1Eb4B2d69", "venue": "uniswap", "t0": "WETH", "t1": "USDC", "fee_ppm": 10000, "vdepth_usd": 2835385, "res0_usd": 205255, "res1_usd": 559857},
    {"pool": "0xb4CB800910B228ED3d0834cF79D697127BBB00e5", "venue": "uniswap", "t0": "WETH", "t1": "USDC", "fee_ppm": 100, "vdepth_usd": 2599942, "res0_usd": 170260, "res1_usd": 195097},
    {"pool": "0xdbc6998296caA1652A810dc8D3BaF4A8294330f1", "venue": "slipstream", "t0": "WETH", "t1": "USDC", "fee_ppm": 80, "vdepth_usd": 93105, "res0_usd": 126583, "res1_usd": 13114},
    {"pool": "0x4e392fBfE4D0557C82D2F97F02ec39daA31516dd", "venue": "slipstream3", "t0": "WETH", "t1": "USDC", "fee_ppm": 80, "vdepth_usd": 1672465, "res0_usd": 45788, "res1_usd": 72175},
    {"pool": "0xb862F23ba38c8C65e256782B31E8C08C9aefd612", "venue": "slipstream", "t0": "WETH", "t1": "cbADA", "fee_ppm": 2500, "vdepth_usd": 740469, "res0_usd": 21980, "res1_usd": 40654},
    {"pool": "0x70aCDF2Ad0bf2402C957154f944c19Ef4e1cbAE1", "venue": "slipstream", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 1041145589, "res0_usd": 6305188, "res1_usd": 11223384},
    {"pool": "0x8c7080564B5A792A33Ef2FD473fbA6364d5495e5", "venue": "uniswap", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 3000, "vdepth_usd": 153390694, "res0_usd": 5591472, "res1_usd": 6225196},
    {"pool": "0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1", "venue": "uniswap", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 305285181, "res0_usd": 6898098, "res1_usd": 4438722},
    {"pool": "0xC211e1f853A898Bd1302385CCdE55f33a8C4B3f3", "venue": "pancake", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 151743080, "res0_usd": 2892941, "res1_usd": 3099089},
    {"pool": "0x7C7420DD105E2779316423Ba3E973f434315EFA9", "venue": "slipstream3", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 85, "vdepth_usd": 250911712, "res0_usd": 1166601, "res1_usd": 655062},
    {"pool": "0xd974D59e30054cf1aBedeD0C9947B0D8Baf90029", "venue": "pancake", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 500, "vdepth_usd": 3864611, "res0_usd": 106291, "res1_usd": 269669},
    {"pool": "0x22AEe3699b6A0fEd71490C103Bd4E5f3309891D5", "venue": "slipstream", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 85, "vdepth_usd": 1125282, "res0_usd": 45136, "res1_usd": 134826},
    {"pool": "0x233571eAE953D9d59eEFc0769F71Dc19287DDCCB", "venue": "uniswap", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 10000, "vdepth_usd": 3585294, "res0_usd": 74036, "res1_usd": 95950},
    {"pool": "0x5b3613ef9a535b48e82e2800aCb77053DFeC93b1", "venue": "pancake", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 706738, "res0_usd": 11946, "res1_usd": 98730},
    {"pool": "0xfb338cb462c9e44cAE9f442fEb09e8E904fFed47", "venue": "slipstream", "t0": "WETH", "t1": "cbDOGE", "fee_ppm": 10000, "vdepth_usd": 331286, "res0_usd": 65662, "res1_usd": 24369},
    {"pool": "0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6", "venue": "slipstream3", "t0": "WETH", "t1": "cbXRP", "fee_ppm": 500, "vdepth_usd": 5128573, "res0_usd": 165779, "res1_usd": 447423},
    {"pool": "0x170b6bFc071426aaB7C81AE12383219facBb6B6A", "venue": "pancake", "t0": "WETH", "t1": "cbXRP", "fee_ppm": 500, "vdepth_usd": 839693, "res0_usd": 17088, "res1_usd": 53519},
    {"pool": "0xA6da283cf7D06b2279626E787c329d6aCF7e2994", "venue": "slipstream", "t0": "WETH", "t1": "cbXRP", "fee_ppm": 2500, "vdepth_usd": 160902, "res0_usd": 22381, "res1_usd": 47896},
    {"pool": "0x6ceFe2a691b1734042c10958B8E0EC19D81b2850", "venue": "uniswap", "t0": "WETH", "t1": "cbXRP", "fee_ppm": 10000, "vdepth_usd": 266602, "res0_usd": 9943, "res1_usd": 9661},
    {"pool": "0x861A2922bE165a5Bd41b1E482B49216b465e1B5F", "venue": "slipstream", "t0": "WETH", "t1": "wstETH", "fee_ppm": 90, "vdepth_usd": 58695815938, "res0_usd": 1576833, "res1_usd": 1686707},
    {"pool": "0x20E068D76f9E90b90604500B84c7e19dCB923e7e", "venue": "uniswap", "t0": "WETH", "t1": "wstETH", "fee_ppm": 100, "vdepth_usd": 596837557, "res0_usd": 43428, "res1_usd": 56915},
    {"pool": "0x8782d97C8b25B4d17dBFbaa03f25dC18e51e909D", "venue": "slipstream", "t0": "cbADA", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 1329120, "res0_usd": 44171, "res1_usd": 65139},
    {"pool": "0xA44D3Bb767d953711EA4Bce8C0F01f4d7D299aF6", "venue": "slipstream", "t0": "cbBTC", "t1": "LBTC", "fee_ppm": 200, "vdepth_usd": 2838614214, "res0_usd": 4448438, "res1_usd": 170556},
    {"pool": "0x363d1607b8DA83d6B6EA76D017CeEcf1316BB08A", "venue": "slipstream", "t0": "cbBTC", "t1": "cbDOGE", "fee_ppm": 2500, "vdepth_usd": 85041, "res0_usd": 8634, "res1_usd": 16069},
    {"pool": "0xde201C571eA87D8769F088ad0766C61ba1D6ccb3", "venue": "slipstream3", "t0": "cbBTC", "t1": "cbDOGE", "fee_ppm": 500, "vdepth_usd": 142321, "res0_usd": 5219, "res1_usd": 6766},
    {"pool": "0x47cA96Ea59C13F72745928887f84C9F52C3D7348", "venue": "slipstream", "t0": "cbETH", "t1": "WETH", "fee_ppm": 60, "vdepth_usd": 25999029987, "res0_usd": 289901, "res1_usd": 2142537},
    {"pool": "0x257FCbAE4Ac6B26A02E4FC5e1a11e4174B5ce395", "venue": "pancake", "t0": "cbETH", "t1": "WETH", "fee_ppm": 100, "vdepth_usd": 3415385, "res0_usd": 8536, "res1_usd": 78395},
    {"pool": "0x10648BA41B8565907Cfa1496765fA4D95390aa0d", "venue": "uniswap", "t0": "cbETH", "t1": "WETH", "fee_ppm": 500, "vdepth_usd": 850959, "res0_usd": 12478, "res1_usd": 52218},
    {"pool": "0xA9DaFa443a02FBc907Cb0093276B3E6F4ef02A46", "venue": "uniswap", "t0": "cbETH", "t1": "WETH", "fee_ppm": 100, "vdepth_usd": 88569014, "res0_usd": 14073, "res1_usd": 32632},
    {"pool": "0x62916B911F2B64d0e3A3b72472D6f8C08c75DcAA", "venue": "slipstream3", "t0": "cbXRP", "t1": "cbBTC", "fee_ppm": 2000, "vdepth_usd": 6297636, "res0_usd": 161168, "res1_usd": 138695},
    {"pool": "0x13c9C9196f05989E28284F9Ba5a97f24e87D3072", "venue": "pancake", "t0": "cbXRP", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 329181, "res0_usd": 14224, "res1_usd": 8546},
    {"pool": "0xf81e1a62cBfA487E807044618661bFD4802B4982", "venue": "slipstream", "t0": "tBTC", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 4383754, "res0_usd": 279274, "res1_usd": 107995},
    {"pool": "0xA33f162da19C7273BA1205BFD9D4340dA2446E3a", "venue": "slipstream", "t0": "tBTC", "t1": "WETH", "fee_ppm": 3000, "vdepth_usd": 4265213, "res0_usd": 134149, "res1_usd": 165202},
    {"pool": "0x138aceE5573fA09e7F215965ff60898cc33c6330", "venue": "slipstream", "t0": "tBTC", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 2053342616, "res0_usd": 114177, "res1_usd": 308273},
    {"pool": "0x720651DE0fE574916fE9846004f3ad7f7E7D4ac4", "venue": "uniswap", "t0": "tBTC", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 861469038, "res0_usd": 43670, "res1_usd": 193060},
    {"pool": "0x953F8b29049520eBE5c406ba255e3A9EcD36aDfC", "venue": "pancake", "t0": "tBTC", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 47653443, "res0_usd": 8658, "res1_usd": 61525},
    {"pool": "0xbD3cd0D9d429b41F0a2e1C026552Bd598294d5E0", "venue": "slipstream", "t0": "weETH", "t1": "WETH", "fee_ppm": 85, "vdepth_usd": 9153027214, "res0_usd": 99209, "res1_usd": 1233508},
    {"pool": "0xB1419a7f9e8c6e434B1D05377e0Dbc4154E3DE78", "venue": "uniswap", "t0": "weETH", "t1": "WETH", "fee_ppm": 100, "vdepth_usd": 802197, "res0_usd": 9983, "res1_usd": 17230},
]

# BR6 (2026-10-05): cbZEC — только при config.PERIMETER_CBZEC (off: состав и число опрашиваемых
# v5_pool_state пулов как было). Тот же скрипт, PERIMETER_CBZEC=1:
#   # generated 2026-10-05 07:19 UTC via https://base-rpc.publicnode.com; cbZEC 1324 (оракул рынка 1333.6)
# Глубина — у SlipStream-3 cbZEC/USDC (USDC $262k на стороне выхода): каскад рынка (крупнейший приз
# 28.09 — repaid $39.5k) проходит одной ногой; Uniswap cbZEC/WETH — вторая нога налива через WETH→USDC.
V5_POOLS_CBZEC: list[dict] = [
    {"pool": "0x0Fc47C17AF86078d809358db1b4db2DeBC988566", "venue": "slipstream3", "t0": "USDC", "t1": "cbZEC", "fee_ppm": 2000, "vdepth_usd": 71286796, "res0_usd": 261625, "res1_usd": 693675},
    {"pool": "0x824eD9D2f9ca65636ebA5A89D3BC3c9FE7cc3F9a", "venue": "uniswap", "t0": "USDC", "t1": "cbZEC", "fee_ppm": 10000, "vdepth_usd": 296302, "res0_usd": 7290, "res1_usd": 16476},
    {"pool": "0x00278697f1264852eF465b6CAC9183639db22AA7", "venue": "uniswap", "t0": "WETH", "t1": "cbZEC", "fee_ppm": 10000, "vdepth_usd": 1227140, "res0_usd": 31841, "res1_usd": 80610},
]
# MW-FIX R4 (15.10.2026, docs/2026-10_MOONWELL/2026-10-15_MW_REVIEW.md §5): залоги Moonwell вне периметра Morpho —
# AERO / VVV / MORPHO / VIRTUAL / MAMO / rETH (у WELL и USDS пулов с резервом ≥ $5k с WETH/cbBTC/USDC/EURC нет).
# Тот же скрипт, B5B_EXTRA=<символ=адрес,…> (адреса — config.V5_EXTRA_TOKENS); на пару — топ-3 по резерву
# (_paths берёт не больше MORPHO_V5_POOLS_PER_PAIR=3). Morpho их не видит: промежуточные токены — только мид'ы,
# а эти символы не залоги периметра. Флаг config.MOONWELL_V5_POOLS (0 — состав как был).
#   # generated 2026-10-15 12:44 UTC via https://base-rpc.publicnode.com; AERO 0.8384, MAMO 0.007224, MORPHO 2.294,
#   # VIRTUAL 0.6444, VVV 22.43, rETH 2757, WETH 2356, cbBTC 8.084e+04
V5_POOLS_MOONWELL: list[dict] = [
    {"pool": "0xdFe5F275020def30993f042174Fc2D335678b626", "venue": "slipstream", "t0": "AERO", "t1": "cbBTC", "fee_ppm": 2700, "vdepth_usd": 19537628, "res0_usd": 1511158, "res1_usd": 873241},
    {"pool": "0xCDBe19a6EF1B633BE744920C93eE40521d5cf2A6", "venue": "slipstream3", "t0": "AERO", "t1": "cbBTC", "fee_ppm": 3000, "vdepth_usd": 36246364, "res0_usd": 285077, "res1_usd": 400798},
    {"pool": "0x714f049CaC863036F207a8BD6b283f822f61D079", "venue": "uniswap", "t0": "AERO", "t1": "cbBTC", "fee_ppm": 3000, "vdepth_usd": 215285, "res0_usd": 18045, "res1_usd": 16348},
    {"pool": "0x678F431DA2aBb9B5726bbf5CCDbaEEBB60dA9813", "venue": "slipstream", "t0": "MAMO", "t1": "USDC", "fee_ppm": 2800, "vdepth_usd": 195838, "res0_usd": 47630, "res1_usd": 44132},
    {"pool": "0xE2B3aA806e56603a244bFc111c9474F7DeDD03db", "venue": "slipstream", "t0": "MAMO", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 326289, "res0_usd": 185038, "res1_usd": 182474},
    {"pool": "0xBE00fF35AF70E8415D0eB605a286D8A45466A4c1", "venue": "slipstream", "t0": "USDC", "t1": "AERO", "fee_ppm": 10000, "vdepth_usd": 28000134, "res0_usd": 2711404, "res1_usd": 1053694},
    {"pool": "0xa4FDd479eda160671636e2eCF8f993Cbf86258a8", "venue": "slipstream", "t0": "USDC", "t1": "AERO", "fee_ppm": 500, "vdepth_usd": 1223506, "res0_usd": 359101, "res1_usd": 439048},
    {"pool": "0xCCd9cC53b63662088c738B8BC06E9078Fb8D9ad4", "venue": "slipstream", "t0": "USDC", "t1": "AERO", "fee_ppm": 3000, "vdepth_usd": 5790460, "res0_usd": 143496, "res1_usd": 192601},
    {"pool": "0x2043B296fFC6b2d3bf4A3F3167d2Afb3B0FBdbEE", "venue": "uniswap", "t0": "USDC", "t1": "MORPHO", "fee_ppm": 10000, "vdepth_usd": 1477947, "res0_usd": 210172, "res1_usd": 223580},
    {"pool": "0x67A11022B7B6ed66f81233F6C8Ed6e48F7826530", "venue": "uniswap", "t0": "USDC", "t1": "VVV", "fee_ppm": 3000, "vdepth_usd": 1096466, "res0_usd": 100852, "res1_usd": 254456},
    {"pool": "0x529d2863a1521d0b57db028168fdE2E97120017C", "venue": "uniswap", "t0": "VIRTUAL", "t1": "USDC", "fee_ppm": 3000, "vdepth_usd": 2306490, "res0_usd": 577113, "res1_usd": 207075},
    {"pool": "0x7CB770D0513c30e0CB45E4899e4a2CbEEd6F9830", "venue": "pancake", "t0": "VIRTUAL", "t1": "USDC", "fee_ppm": 500, "vdepth_usd": 382133, "res0_usd": 137660, "res1_usd": 35786},
    {"pool": "0xC200F21EfE67c7F41B81A854c26F9cdA80593065", "venue": "slipstream", "t0": "VIRTUAL", "t1": "WETH", "fee_ppm": 600, "vdepth_usd": 6098157, "res0_usd": 385455, "res1_usd": 147313},
    {"pool": "0x9c087Eb773291e50CF6c6a90ef0F4500e349B903", "venue": "uniswap", "t0": "VIRTUAL", "t1": "WETH", "fee_ppm": 500, "vdepth_usd": 2803568, "res0_usd": 381177, "res1_usd": 125590},
    {"pool": "0x3f0296BF652e19bca772EC3dF08b32732F93014A", "venue": "slipstream", "t0": "VIRTUAL", "t1": "WETH", "fee_ppm": 406, "vdepth_usd": 1169219, "res0_usd": 202516, "res1_usd": 55266},
    {"pool": "0x4e506648d493C8870f55e870480f92f2F33ecE51", "venue": "slipstream3", "t0": "WETH", "t1": "AERO", "fee_ppm": 2175, "vdepth_usd": 191201284, "res0_usd": 2868769, "res1_usd": 1184084},
    {"pool": "0x3d5D143381916280ff91407FeBEB52f2b60f33Cf", "venue": "uniswap", "t0": "WETH", "t1": "AERO", "fee_ppm": 3000, "vdepth_usd": 2181930, "res0_usd": 975638, "res1_usd": 491020},
    {"pool": "0x82321f3BEB69f503380D6B233857d5C43562e2D0", "venue": "slipstream", "t0": "WETH", "t1": "AERO", "fee_ppm": 3028, "vdepth_usd": 16698945, "res0_usd": 518795, "res1_usd": 793763},
    {"pool": "0xAa067F08FeF60420d050A92E7800E588748B7d67", "venue": "slipstream", "t0": "WETH", "t1": "MAMO", "fee_ppm": 2500, "vdepth_usd": 74331, "res0_usd": 18661, "res1_usd": 18693},
    {"pool": "0xB5F0b4aE66C14F7EFaA9aA1468E8FC536A3E288c", "venue": "slipstream", "t0": "WETH", "t1": "MORPHO", "fee_ppm": 2703, "vdepth_usd": 112617136, "res0_usd": 415333, "res1_usd": 1398114},
    {"pool": "0x2F42Df4aF5312B492E9d7F7b2110D9c7bf2D9e4F", "venue": "uniswap", "t0": "WETH", "t1": "MORPHO", "fee_ppm": 3000, "vdepth_usd": 11379594, "res0_usd": 421877, "res1_usd": 459783},
    {"pool": "0x3444bF60B93BD30f701601356Ac136aD6a9b7A79", "venue": "uniswap", "t0": "WETH", "t1": "MORPHO", "fee_ppm": 10000, "vdepth_usd": 206519, "res0_usd": 16881, "res1_usd": 16460},
    {"pool": "0x7eC6C9D993D9832Aa654593f2Dbc21303650Bc6c", "venue": "slipstream", "t0": "WETH", "t1": "VVV", "fee_ppm": 2724, "vdepth_usd": 11171621, "res0_usd": 1257752, "res1_usd": 1271788},
    {"pool": "0xA135B59Fe221C0c8D441294f97f96Fbc37Bc9fbE", "venue": "slipstream3", "t0": "WETH", "t1": "VVV", "fee_ppm": 2724, "vdepth_usd": 56036585, "res0_usd": 550407, "res1_usd": 1368087},
    {"pool": "0x46D398A5b33709877f50c8918A7eE96F1Be1d7dd", "venue": "slipstream", "t0": "WETH", "t1": "VVV", "fee_ppm": 8000, "vdepth_usd": 26614697, "res0_usd": 122220, "res1_usd": 551023},
    {"pool": "0x9e13996A9f5a9870C105D7e3C311848273740e98", "venue": "uniswap", "t0": "WETH", "t1": "rETH", "fee_ppm": 500, "vdepth_usd": 13018309, "res0_usd": 40924, "res1_usd": 42401},
]
# NR (30.10.2026): no_route Moonwell в пролив 30.10 — WELL ×6 (repay ≤ $31) и wrsETH $442 (премия $30). Ниже
# порога $5k, но выход ноги — WETH: Uni WELL/WETH 0.19 WETH ≈ $430, SlipStream ≈ $210, Uni wrsETH/WETH 0.75 WETH
# ≈ $1.66k — хватает на размеры этих ликвидаций; объём режет роутер по живому L. Основная ликвидность WELL —
# Aerodrome v2 (≈205 WETH), v5 её не свопает. B5B_EXTRA="WELL=0xA885…,wrsETH=0xEDfa…" B5B_MIN_RESERVE=500
# (у WELL нет глубокой пары для цены — строки WELL вручную: fee()/балансы с цепи, WELL ≈ $0.0018 по Aerodrome v2).
#   # 2026-10-30 08:40 UTC via https://base.gateway.tenderly.co; WETH 2229, wrsETH 2387, WELL 0.0018
V5_POOLS_MOONWELL_THIN: list[dict] = [
    {"pool": "0x722BcF6c16dAdcC29914E4E64290C46aa1406DE8", "venue": "uniswap", "t0": "WETH", "t1": "WELL", "fee_ppm": 10000, "vdepth_usd": 0, "res0_usd": 428, "res1_usd": 4002},
    {"pool": "0x3Ba9ce0f19cF3CcB631b973c83712C7E6E9585ae", "venue": "slipstream", "t0": "WETH", "t1": "WELL", "fee_ppm": 9000, "vdepth_usd": 0, "res0_usd": 212, "res1_usd": 1092},
    {"pool": "0x16e25fAcBA67a40dA3436ab9E2E00C30daB0dD97", "venue": "uniswap", "t0": "WETH", "t1": "wrsETH", "fee_ppm": 3000, "vdepth_usd": 334296, "res0_usd": 1662, "res1_usd": 3450},
]
import config as _config  # noqa: E402 — config не импортирует этот модуль, цикла нет
if getattr(_config, "PERIMETER_CBZEC", False):
    V5_POOLS = V5_POOLS + V5_POOLS_CBZEC
if getattr(_config, "MOONWELL_V5_POOLS", False):
    V5_POOLS = V5_POOLS + V5_POOLS_MOONWELL
if getattr(_config, "MOONWELL_V5_POOLS_THIN", False):
    V5_POOLS = V5_POOLS + V5_POOLS_MOONWELL_THIN

# PERIMETER_EXTRA (22.10.2026, config.PERIMETER_EXTRA): залоги Morpho вне периметра с рынком на DEX — только при флаге.
# Тот же скрипт: B5B_EXTRA="JitoSOL=0x97be…,cbLTC=0xcb17…,cbHYPE=0xb200…479e,uXRP=0x2615…" (порог $5k).
#   # generated 2026-10-22 16:49 UTC via https://base.gateway.tenderly.co; prices: AAVE 165, EURC 1.122, JitoSOL 135.2, KTA 0.06881, LBTC 8.111e+04, SOL 103.7, USDC 1, USDe 0.9999, WETH 2373, cbADA 0.2115, cbBTC 8.111e+04, cbDOGE 0.07836, cbETH 2711, cbHYPE 77.2, cbLTC 58.36, cbXRP 1.326, ezETH 2577, tBTC 8.129e+04, uXRP 1.311, weETH 2625, wrsETH 2547, wstETH 2958
# Маршруты (≤2 хопа): JitoSOL→cbBTC→USDC, cbLTC→WETH|cbBTC→USDC, uXRP→WETH→USDC, cbHYPE→USDC.
V5_POOLS_EXTRA: list[dict] = [
    {"pool": "0xe2B8c33AE97658ceaD06AfD47c7F3857e5851871", "venue": "uniswap", "t0": "JitoSOL", "t1": "cbBTC", "fee_ppm": 100, "vdepth_usd": 7112885, "res0_usd": 7117372, "res1_usd": 7117485},
    {"pool": "0xD5Eaea9da564217EA101D1E369fDA168A3025686", "venue": "slipstream3", "t0": "USDC", "t1": "cbHYPE", "fee_ppm": 2000, "vdepth_usd": 116519, "res0_usd": 7939, "res1_usd": 14818},
    # HYP (05.11.2026): глубокий cbHYPE/USDC Aerodrome Slipstream (фабрика 0x9cb22058…, создан 21.10, tickSpacing 100,
    # fee 2151 ppm, slot0 — 6 полей): на 05.11 16:30 ≈$37.8k USDC + 876 cbHYPE, оборот ≈$0.9M/сут. Без него V6 на
    # cbHYPE/USDC $21k (05.11 15:12, Atlas $2.7k) писал «нет маршрута». v5/V6 принимают пул любой фабрики (T_EXPECTED_POOL).
    {"pool": "0xd80F5C0c76818cC52F0056d51713faCC12311BC2", "venue": "slipstreamN", "t0": "USDC", "t1": "cbHYPE", "fee_ppm": 2151, "vdepth_usd": 600000, "res0_usd": 37841, "res1_usd": 69000},
    {"pool": "0x200681425b0C8D78C6a467512C5D49FA56BaC88A", "venue": "slipstream", "t0": "WETH", "t1": "cbLTC", "fee_ppm": 2500, "vdepth_usd": 380294, "res0_usd": 20756, "res1_usd": 27272},
    {"pool": "0x6044c817e55A03DAdc5F6b8B7045aF1985aE90fA", "venue": "slipstream", "t0": "cbLTC", "t1": "cbBTC", "fee_ppm": 2500, "vdepth_usd": 266558, "res0_usd": 16168, "res1_usd": 6440},
    {"pool": "0xc8da14d7467814A91384796Db3cA2c273b30B361", "venue": "uniswap", "t0": "uXRP", "t1": "WETH", "fee_ppm": 3000, "vdepth_usd": 2056578, "res0_usd": 453885, "res1_usd": 454720},
    {"pool": "0x61C6e9E93592e535Efc1BEE07f491A517e98f6d0", "venue": "slipstream", "t0": "uXRP", "t1": "WETH", "fee_ppm": 3000, "vdepth_usd": 232137, "res0_usd": 27828, "res1_usd": 11070},
]
if getattr(_config, "PERIMETER_EXTRA", False):
    V5_POOLS = V5_POOLS + V5_POOLS_EXTRA

# NF (05.11.2026, config.V5_POOLS_NEW_FACTORY): пулы фабрик Aerodrome CL 0x9cb22058 («slipstreamN») и 0xade65c38
# («slipstream2») + SlipStream-3 c tickSpacing 10 — до 05.11 скрипт b5b их не видел (4 фабрики, без spacing 10). Код пула —
# SlipStream (slot0 6 полей, getPool(address,address,int24)); v5/V6 принимают пул любой фабрики (T_EXPECTED_POOL).
# Повод: cbHYPE/USDC $21k 05.11 15:12 — V6 «нет маршрута» (у нас был только пул $10k). Глубина/резервы — справочно
# (роутер читает состояние с цепи). Порог min(резерв) ≥ $20k; токены Moonwell (AERO/VIRTUAL/VVV/MORPHO/MAMO) не берём —
# у них свои таблицы и правило ≤3 пулов на пару (MW-FIX R4). Откат: V5_POOLS_NEW_FACTORY=0 + restart.
#   B5B_NEW_ONLY=1 B5B_MIN_RESERVE=20000 PERIMETER_EXTRA=1 PYTHONPATH=. venv/bin/python scripts/b5b_discover_pools.py
#   generated 2026-11-05 16:24 UTC via https://base-rpc.publicnode.com; prices: AAVE 165, AERO 0.5994, EURC 1.122, JitoSOL 119.7, KTA 0.05459, LBTC 7.688e+04, MAMO 0.005356, MORPHO 2.086, SOL 91.39, USDC 1, USDe 1, VIRTUAL 0.5638, VVV 20.69, WETH 2274, cbADA 0.1854, cbBTC 7.678e+04, cbDOGE 0.07267, cbETH 4412, cbHYPE 79.94, cbLTC 52.46, cbXRP 1.25, ezETH 2467, rETH 2671, tBTC 7.65e+04, uXRP 1.25, weETH 2518, wrsETH 2443, wstETH 2838
V5_POOLS_NF: list[dict] = [
    {"pool": "0x6eaEc4F69c92BD16a4B018Ceb6FE7A446A113598", "venue": "slipstreamN", "t0": "EURC", "t1": "USDC", "fee_ppm": 79, "vdepth_usd": 270333310, "res0_usd": 393710, "res1_usd": 332004},
    {"pool": "0xdc65a7a69E1d647b12E87de6C1C7a84Db80C0703", "venue": "slipstreamN", "t0": "EURC", "t1": "USDC", "fee_ppm": 79, "vdepth_usd": 63846719, "res0_usd": 251320, "res1_usd": 207247},
    {"pool": "0xCc8C6092fB6Aeddad8D55B95655A91c6c4CDC90C", "venue": "slipstreamN", "t0": "EURC", "t1": "cbBTC", "fee_ppm": 790, "vdepth_usd": 1028165, "res0_usd": 38746, "res1_usd": 61740},
    {"pool": "0x868Eed6BAD4bD368cd053b766F84CC727697589A", "venue": "slipstreamN", "t0": "SOL", "t1": "USDC", "fee_ppm": 853, "vdepth_usd": 3931245, "res0_usd": 342413, "res1_usd": 63204},
    {"pool": "0xf6C259eB2aC81E4269Eb6159e921faebCaF0F4f0", "venue": "slipstreamN", "t0": "SOL", "t1": "WETH", "fee_ppm": 279, "vdepth_usd": 8068378, "res0_usd": 75182, "res1_usd": 68159},
    {"pool": "0xc01c2800186207270BA5386532a8173C5b7dD194", "venue": "slipstreamN", "t0": "SOL", "t1": "cbBTC", "fee_ppm": 339, "vdepth_usd": 68690577, "res0_usd": 318693, "res1_usd": 103517},
    {"pool": "0x42609aA1E58C5dD7E5a012DC74118fFf975F0Eac", "venue": "slipstreamN", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 659, "vdepth_usd": 66224670, "res0_usd": 1234104, "res1_usd": 3018510},
    {"pool": "0x784E539F15Ca2D19449a6311c5dAb6cF37d8f1ba", "venue": "slipstreamN", "t0": "USDC", "t1": "cbBTC", "fee_ppm": 880, "vdepth_usd": 28384852, "res0_usd": 926240, "res1_usd": 2204431},
    {"pool": "0x52C53a3232C84cB17b05349d68c9fd75df549e03", "venue": "slipstreamN", "t0": "WETH", "t1": "AAVE", "fee_ppm": 1808, "vdepth_usd": 18868730, "res0_usd": 345591, "res1_usd": 782351},
    {"pool": "0x4dbdcB087992404Ea9B14fA83cc695b02797F39a", "venue": "slipstreamN", "t0": "WETH", "t1": "EURC", "fee_ppm": 1220, "vdepth_usd": 17780666, "res0_usd": 478708, "res1_usd": 200808},
    {"pool": "0x4A7af46bC8aBc00048c6c7920a1488DAF568366c", "venue": "slipstreamN", "t0": "WETH", "t1": "USDC", "fee_ppm": 1755, "vdepth_usd": 318073790, "res0_usd": 5125724, "res1_usd": 1817401},
    {"pool": "0x2A430bEbD2082d8e05D56d64DEDE8944279bbC24", "venue": "slipstreamN", "t0": "WETH", "t1": "USDC", "fee_ppm": 1220, "vdepth_usd": 31875246, "res0_usd": 1922471, "res1_usd": 1192948},
    {"pool": "0xbB5507DaaE822ba89C4dA61BbfDf4b49a1666BAc", "venue": "slipstreamN", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 1450, "vdepth_usd": 1331507815, "res0_usd": 2926123, "res1_usd": 3572174},
    {"pool": "0xeC3c3755b9DED4a2960ef50C9b48C1694CE274C2", "venue": "slipstreamN", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 85, "vdepth_usd": 97226898, "res0_usd": 2189582, "res1_usd": 1256620},
    {"pool": "0x42d4a22CaD0F5a49681a5715cE994Af73A43B76b", "venue": "slipstream3", "t0": "WETH", "t1": "cbBTC", "fee_ppm": 1050, "vdepth_usd": 13537593, "res0_usd": 615871, "res1_usd": 368777},
    {"pool": "0x84d49d46b133C613e53A8bBE0D822410D07C9A9c", "venue": "slipstreamN", "t0": "WETH", "t1": "cbLTC", "fee_ppm": 2288, "vdepth_usd": 983969, "res0_usd": 23979, "res1_usd": 49477},
    {"pool": "0xf0844016F0E92099D3D56ee13c6A50Df59E08781", "venue": "slipstreamN", "t0": "WETH", "t1": "cbXRP", "fee_ppm": 388, "vdepth_usd": 8509830, "res0_usd": 193615, "res1_usd": 224231},
    {"pool": "0x03bf20662F76312aEc31EF28d4a024E1ECa108Af", "venue": "slipstreamN", "t0": "cbETH", "t1": "WETH", "fee_ppm": 60, "vdepth_usd": 22725299439, "res0_usd": 965410, "res1_usd": 1104747},
    {"pool": "0x5e3C5083F27654FaC92126CB3fBD8773306cD90D", "venue": "slipstreamN", "t0": "cbETH", "t1": "cbBTC", "fee_ppm": 322, "vdepth_usd": 24342576, "res0_usd": 778348, "res1_usd": 435956},
    {"pool": "0x8BB9eAF3C5A906D20c4CC10eA2F73A3Ac2D5d41A", "venue": "slipstream2", "t0": "cbETH", "t1": "cbBTC", "fee_ppm": 360, "vdepth_usd": 15579862, "res0_usd": 235437, "res1_usd": 176966},
    {"pool": "0x63E2f44e2AAEfD747FF32bEC73035e7c35090099", "venue": "slipstreamN", "t0": "cbXRP", "t1": "cbBTC", "fee_ppm": 876, "vdepth_usd": 2473797, "res0_usd": 76521, "res1_usd": 114931},
    {"pool": "0xe1Fd00F24731A01bc6bAaB51217E3A84239b2D46", "venue": "slipstreamN", "t0": "tBTC", "t1": "WETH", "fee_ppm": 3000, "vdepth_usd": 1315786, "res0_usd": 22227, "res1_usd": 31780},
    {"pool": "0x72b070Ccc1675b466cbD04551e73282444fE8c80", "venue": "slipstreamN", "t0": "tBTC", "t1": "cbBTC", "fee_ppm": 96, "vdepth_usd": 126128973, "res0_usd": 83773, "res1_usd": 34084},
    {"pool": "0x9cd20a2E22106764fFf15d8A62365416279D36a6", "venue": "slipstreamN", "t0": "weETH", "t1": "WETH", "fee_ppm": 85, "vdepth_usd": 1423525695, "res0_usd": 37685, "res1_usd": 84194},
]
if getattr(_config, "V5_POOLS_NEW_FACTORY", True):
    V5_POOLS = V5_POOLS + V5_POOLS_NF


def pools_for_pair(a: str, b: str) -> list[dict]:
    """Все пулы пары (порядок символов не важен)."""
    key = {a, b}
    return [p for p in V5_POOLS if {p["t0"], p["t1"]} == key]
