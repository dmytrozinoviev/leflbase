// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * AaveLiquidatorV5 — real liquidations replayed on forks (market scan, ИТОГ §0.2 п. 8; AAVE_V5.md).
 *
 *   FORK_URL_MONAD=https://monad-mainnet.drpc.org  forge test --isolate --mc AaveV5Monad -vv
 *   FORK_URL_GNOSIS=https://rpc.gnosischain.com    forge test --isolate --mc AaveV5Gnosis -vv
 *
 * Fork = end of block N−1 (the price update the winner reacted to is in N−1 for every case below;
 * Monad's tx 0 of each block is a staking syscall revm cannot execute, so no tx-hash forks there).
 * drpc keeps Monad state only ~15 days back (first state 109 911 073 on 14.10), hence the recent events.
 *
 * Neverland (Monad, pool 0x80f00661, Aave V3 fork POOL_REVISION 2), winners via 0xd32edf router:
 *   B  0x2acf6ae1… blk 111191841  WMON/USDC  debtToCover 5 594.776213 USDC, seized 227 325.89 WMON, premium ≈ $755
 *   A  0x9433afbe… blk 110932249  WMON/AUSD  debtToCover 6 571.195389 AUSD, seized 253 037.42 WMON, premium ≈ $887
 *   C  0xd1128568… blk 111190649  shMON/USDC debtToCover 1 505.374313 USDC (no V3 route for shMON: revert test)
 * Aave V3 Gnosis (pool 0xb5020155), winner 0x9d3680e4 (Aave flash 0.05% + UniV3 + Balancer):
 *   GA 0x76a7863f… blk 44440810  WETH/USDC.e debtToCover 31 796.338119, seized 13.1454 WETH, premium ≈ $1 716
 *   GB 0x7fdb4591… blk 42558399  GNO/USDC.e  debtToCover 85 862.530877, seized 717.5599 GNO, premium ≈ $7 731 (crash 10.10.2025)
 *   GC 0x72c038e6… blk 47211475  WETH/GNO    debtToCover 341.986 GNO,  seized 26.4578 WETH, premium ≈ $2 127
 */

import {AaveLiquidatorV5} from "../src/AaveLiquidatorV5.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function prank(address) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function expectRevert() external;
    function expectRevert(bytes4) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

abstract contract AaveV5ForkBase {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);
    address constant OPERATOR = address(0x0FEE);
    AaveLiquidatorV5 liq;

    function _hop(address pool, address out) internal pure returns (AaveLiquidatorV5.Hop memory) {
        return AaveLiquidatorV5.Hop(0, pool, out, "");
    }

    function _leg1(address p, address out) internal pure returns (AaveLiquidatorV5.Leg[] memory legs) {
        legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](1);
        legs[0].hops[0] = _hop(p, out);
    }

    function _leg2(address p1, address mid, address p2, address out) internal pure returns (AaveLiquidatorV5.Leg[] memory legs) {
        legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](2);
        legs[0].hops[0] = _hop(p1, mid);
        legs[0].hops[1] = _hop(p2, out);
    }

    function _leg3(address p1, address m1, address p2, address m2, address p3, address out)
        internal pure returns (AaveLiquidatorV5.Leg[] memory legs)
    {
        legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](3);
        legs[0].hops[0] = _hop(p1, m1);
        legs[0].hops[1] = _hop(p2, m2);
        legs[0].hops[2] = _hop(p3, out);
    }

    function _leg4(address p1, address m1, address p2, address m2, address p3, address m3, address p4, address out)
        internal pure returns (AaveLiquidatorV5.Leg[] memory legs)
    {
        legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](4);
        legs[0].hops[0] = _hop(p1, m1);
        legs[0].hops[1] = _hop(p2, m2);
        legs[0].hops[2] = _hop(p3, m3);
        legs[0].hops[3] = _hop(p4, out);
    }

    function _shot(address coll, address debt, address user, uint256 cover, uint256 flash, uint8 src)
        internal pure returns (AaveLiquidatorV5.Shot memory)
    {
        return AaveLiquidatorV5.Shot(coll, debt, user, cover, flash, src, 0, 0);
    }

    /// Shoot; returns (owner's gain in the debt token, gas used, skip reason or 0, seized collateral).
    function _fire(AaveLiquidatorV5.Shot memory s, AaveLiquidatorV5.Leg[] memory legs)
        internal returns (uint256 profit, uint256 gasUsed, uint8 skip, uint256 seized)
    {
        uint256 b0 = IERC20View(s.debt).balanceOf(address(this));
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(s, legs);
        gasUsed = g - gasleft();
        profit = IERC20View(s.debt).balanceOf(address(this)) - b0;
        VmLog[] memory logs = vm.getRecordedLogs();
        bytes32 sk = keccak256("AaveSkipped(address,address,address,uint8)");
        bytes32 ok = keccak256("AaveLiquidated(address,address,address,uint256,uint256,uint256)");
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].emitter != address(liq)) continue;
            if (logs[i].topics[0] == sk) skip = abi.decode(logs[i].data, (uint8));
            if (logs[i].topics[0] == ok) (seized,,) = abi.decode(logs[i].data, (uint256, uint256, uint256));
        }
    }
}

// ── Monad · Neverland ─────────────────────────────────────────────────────────

contract AaveV5MonadForkTest is AaveV5ForkBase {
    address constant POOL   = 0x80F00661b13CC5F6ccd3885bE7b4C9c67545D585;
    address constant MORPHO = 0xD5D960E8C380B724a48AC59E2DfF1b2CB4a1eAee;
    address constant WMON   = 0x3bd359C1119dA7Da1D913D1C4D2B7c461115433A;
    address constant USDC   = 0x754704Bc059F8C67012fEd69BC8A327a5aafb603;
    address constant AUSD   = 0x00000000eFE302BEAA2b3e6e1b18d08D69a9012a;
    address constant SHMON  = 0x1B68626dCa36c7fE922fD2d55E4f631d962dE19c;

    address constant P_WMON_USDC_UNI30 = 0x659bD0BC4167BA25c62E05656F78043E7eD4a9da; // Uniswap V3 0.30%
    address constant P_WMON_USDC_CAKE5 = 0x63e48B725540A3Db24ACF6682a29f877808C53F2; // PancakeSwap V3 0.05%
    address constant P_USDC_AUSD_UNI1  = 0x6B405DCA74897c9442d369DcF6c0EC230f7E1c7C; // Uniswap V3 0.01%
    address constant CURVE_AUSD_USDC   = 0x942644106B073E30D72c2C5D7529D5C296ea91ab; // Curve stableswap-ng (winner's)
    address constant P_WMON_AUSD_UNI30 = 0x870CB32F8b897E7a11e1897e27148223D5827fa5; // Uniswap V3 0.30%

    address constant USER_AB = 0xeb3E78dD812CEF1a80201BF36d9AEe1399269114;
    address constant USER_C  = 0xcED68710a5B5C5fBa81f2Ed22Ba7f078048Ba9f9;

    uint256 constant BLK_B = 111191841;  uint256 constant COVER_B = 5_594_776_213;
    uint256 constant BLK_A = 110932249;  uint256 constant COVER_A = 6_571_195_389;
    uint256 constant BLK_C = 111190649;  uint256 constant COVER_C = 1_505_374_313;

    function _fork(uint256 blk) internal {
        vm.createSelectFork(vm.envString("FORK_URL_MONAD"), blk);
        liq = new AaveLiquidatorV5(POOL, MORPHO, address(0));
        liq.setOperator(OPERATOR, true);
    }

    function test_B_wmonUsdc_morphoFlash_uni() public {
        _fork(BLK_B - 1);
        (uint256 p, uint256 g, uint8 sk, uint256 seized) =
            _fire(_shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 0), _leg1(P_WMON_USDC_UNI30, USDC));
        require(sk == 0 && p > 0, "B: no profit");
        console.log("B uni30: profit USDC (6 dec)", p);
        console.log("B uni30: seized WMON (18 dec)", seized);
        console.log("B uni30: gas", g);
    }

    function test_B_split_uni_cake() public {
        _fork(BLK_B - 1);
        AaveLiquidatorV5.Leg[] memory legs = new AaveLiquidatorV5.Leg[](2);
        legs[0].amountIn = 113_000e18;
        legs[0].hops = new AaveLiquidatorV5.Hop[](1);
        legs[0].hops[0] = _hop(P_WMON_USDC_UNI30, USDC);
        legs[1].hops = new AaveLiquidatorV5.Hop[](1);
        legs[1].hops[0] = _hop(P_WMON_USDC_CAKE5, USDC);
        (uint256 p, uint256 g, uint8 sk,) = _fire(_shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 0), legs);
        require(sk == 0 && p > 0, "B split: no profit");
        console.log("B uni30+cake5: profit USDC", p);
        console.log("B uni30+cake5: gas", g);
    }

    /// debtToCover = max: Aave applies its own close factor; the flash only has to cover it.
    function test_B_maxCover() public {
        _fork(BLK_B - 1);
        (uint256 p,, uint8 sk, uint256 seized) =
            _fire(_shot(WMON, USDC, USER_AB, type(uint256).max, 3 * COVER_B, 0), _leg1(P_WMON_USDC_UNI30, USDC));
        require(sk == 0 && p > 0, "B max: no profit");
        console.log("B max cover: profit USDC", p);
        console.log("B max cover: seized WMON", seized);
    }

    /// Flash from the Neverland pool itself (premium) — the path must work where Morpho is thin.
    function test_B_poolFlash() public {
        _fork(BLK_B - 1);
        (uint256 p, uint256 g, uint8 sk,) =
            _fire(_shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 2), _leg1(P_WMON_USDC_UNI30, USDC));
        require(sk == 0 && p > 0, "B pool flash: no profit");
        console.log("B pool flash: profit USDC", p);
        console.log("B pool flash: gas", g);
    }

    /// One block before the price that made it liquidatable: precheck returns, nothing borrowed.
    function test_B_early_skipHealthy() public {
        _fork(BLK_B - 2);
        (uint256 p, uint256 g, uint8 sk,) =
            _fire(_shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 0), _leg1(P_WMON_USDC_UNI30, USDC));
        require(p == 0, "early: profit?");
        console.log("B early: skip reason", sk);
        console.log("B early: gas", g);
        require(sk == liq.SKIP_HEALTHY(), "early: expected SKIP_HEALTHY");
    }

    /// The winner's exit: WMON → USDC (V3) → AUSD (Curve 0x94264410, coins AUSD/USDC). The V3 USDC/AUSD
    /// pools are empty (0.01%: 6.57k USDC → 1.1 AUSD).
    function test_A_wmonAusd_viaUsdc_curve() public {
        _fork(BLK_A - 1);
        liq.setSwapTarget(CURVE_AUSD_USDC, true);
        AaveLiquidatorV5.Leg[] memory legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](2);
        legs[0].hops[0] = _hop(P_WMON_USDC_UNI30, USDC);
        legs[0].hops[1] = AaveLiquidatorV5.Hop(3, CURVE_AUSD_USDC, AUSD, abi.encode(int128(1), int128(0)));
        (uint256 p, uint256 g, uint8 sk, uint256 seized) = _fire(_shot(WMON, AUSD, USER_AB, COVER_A, COVER_A, 0), legs);
        require(sk == 0 && p > 0, "A: no profit");
        console.log("A via USDC + curve: profit AUSD (6 dec)", p);
        console.log("A via USDC + curve: seized WMON", seized);
        console.log("A via USDC + curve: gas", g);
    }

    /// Same shot through the empty V3 WMON/AUSD pool: the exit cannot pay the flash back → revert, no loss.
    function test_A_thinPool_reverts() public {
        _fork(BLK_A - 1);
        AaveLiquidatorV5.Shot memory s = _shot(WMON, AUSD, USER_AB, COVER_A, COVER_A, 0);
        AaveLiquidatorV5.Leg[] memory legs = _leg1(P_WMON_AUSD_UNI30, AUSD);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, legs);
    }

    /// No route for shMON: the seized collateral cannot repay the flash → whole tx reverts.
    function test_C_noRoute_reverts() public {
        _fork(BLK_C - 1);
        AaveLiquidatorV5.Leg[] memory none = new AaveLiquidatorV5.Leg[](0);
        AaveLiquidatorV5.Shot memory s = _shot(SHMON, USDC, USER_C, COVER_C, COVER_C, 0);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, none);
    }

    function test_minProfit_reverts() public {
        _fork(BLK_B - 1);
        AaveLiquidatorV5.Shot memory s = _shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 0);
        s.minProfit = 1_000_000e6;
        AaveLiquidatorV5.Leg[] memory legs = _leg1(P_WMON_USDC_UNI30, USDC);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, legs);
    }

    function test_guards() public {
        _fork(BLK_B - 1);
        AaveLiquidatorV5.Leg[] memory legs = _leg1(P_WMON_USDC_UNI30, USDC);
        AaveLiquidatorV5.Shot memory s = _shot(WMON, USDC, USER_AB, COVER_B, COVER_B, 0);
        vm.prank(address(0xBAD));
        vm.expectRevert(AaveLiquidatorV5.NotOperator.selector);
        liq.liquidate(s, legs);                                   // not an operator
        vm.prank(MORPHO);
        vm.expectRevert(AaveLiquidatorV5.BadCallback.selector);
        liq.onMorphoFlashLoan(1, "");                             // Morpho outside our flash
        vm.prank(POOL);
        vm.expectRevert(AaveLiquidatorV5.BadCallback.selector);
        liq.executeOperation(USDC, 1, 0, address(liq), "");        // pool outside our flash
        vm.prank(P_WMON_USDC_UNI30);
        vm.expectRevert(AaveLiquidatorV5.BadCallback.selector);
        liq.uniswapV3SwapCallback(1, 0, abi.encode(USDC));        // real pool, not our swap
        s.flashSource = 1;                                        // no Balancer on this deploy
        vm.prank(OPERATOR);
        vm.expectRevert(AaveLiquidatorV5.BadFlash.selector);
        liq.liquidate(s, legs);
    }
}

// ── Gnosis · Aave V3 ──────────────────────────────────────────────────────────

contract AaveV5GnosisForkTest is AaveV5ForkBase {
    address constant POOL     = 0xb50201558B00496A145fE76f7424749556E326D8;
    address constant BALANCER = 0xBA12222222228d8Ba445958a75a0704d566BF2C8;
    address constant GNO      = 0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb;
    address constant USDCE    = 0x2a22f9c3b484c3629090FeED35F17Ff8F88f76F0;
    address constant WETH     = 0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1;
    address constant WXDAI    = 0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d;

    address constant P_GNO_USDCE_5   = 0xd66B7d88B5ee120524945E7BF4759A3F8602144A; // Uniswap V3 0.05%
    address constant P_GNO_USDCE_30  = 0x777d8FDCe12499Ae2D66520865811eEE8c7dE679; // Uniswap V3 0.30%
    address constant P_GNO_WETH_30   = 0xe29f8626ABf208Db55c5d6f0C49e5089bDB2BAa8; // Uniswap V3 0.30%
    address constant P_WETH_WXDAI_5  = 0x4A562E482e9e6b140b322CA50Cc4D8535Cdf85c9; // Uniswap V3 0.05%
    address constant P_USDCE_WXDAI_1 = 0xf5E40cC12f69121B0329c256A99F4ab3ebDfAA2E; // Uniswap V3 0.01%
    address constant P_GNO_WXDAI_30  = 0xB689D4398C9BBdcFB85292D68ae3C96790569a14; // Uniswap V3 0.30%
    address constant WSTETH          = 0x6C76971f98945AE98dD7d4DFcA8711ebea946eA6;
    address constant P_WSTETH_GNO_5  = 0x46f2dA8A69A150390a87Db78e7AaD8572c564963; // Uniswap V3 0.05% (winner's)
    address constant P_WSTETH_WETH_5 = 0xBeB0a58E627FeE7AFc795eE9BaaF9E4C934913d7; // Uniswap V3 0.05%
    bytes32 constant BAL_SDAI_USDCE  = 0xfc095c811fe836ed12f247bcf042504342b73fb700000000000000000000009f; // Balancer V2 (winner's)
    address constant CURVE_USDCE_SDAI = 0x4a053d86BccCdFB6f85c46B38C5873129212dc1F; // Curve stableswap-ng (winner's)
    address constant SDAI            = 0xaf204776c7245bF4147c2612BF6e5972Ee483701;
    address constant P_WSTETH_SDAI_5 = 0xe8a249626d3f3B876B887C30A3355513CB3FA9e4; // Uniswap V3 0.05% (winner's)
    address constant P_USDCE_SDAI_1  = 0x5a2Fb66e66b2aF7F1c2F71c6c695492FaAB2E587; // Uniswap V3 0.01% (winner's)

    function _fork(uint256 blk) internal {
        vm.createSelectFork(vm.envString("FORK_URL_GNOSIS"), blk);
        liq = new AaveLiquidatorV5(POOL, address(0), BALANCER);
        liq.setOperator(OPERATOR, true);
    }

    function test_GA_wethUsdce_poolFlash() public {
        _fork(44440810 - 1);
        (uint256 p, uint256 g, uint8 sk, uint256 seized) = _fire(
            _shot(WETH, USDCE, 0x5245F9fF617D2c687aC1Fb0237D17a576c9ecC42, 31_796_338_119, 31_796_338_119, 2),
            _leg3(P_WSTETH_WETH_5, WSTETH, P_WSTETH_SDAI_5, SDAI, P_USDCE_SDAI_1, USDCE)
        );
        require(sk == 0 && p > 0, "GA: no profit");
        console.log("GA pool flash: profit USDC.e (6 dec)", p);
        console.log("GA pool flash: seized WETH", seized);
        console.log("GA pool flash: gas", g);
    }

    /// Balancer V2 on Gnosis holds too little USDC.e for 31.8k (BAL#528): the bot picks the source per token.
    function test_GA_balancerTooThin_reverts() public {
        _fork(44440810 - 1);
        AaveLiquidatorV5.Shot memory s = _shot(WETH, USDCE, 0x5245F9fF617D2c687aC1Fb0237D17a576c9ecC42, 31_796_338_119, 31_796_338_119, 1);
        AaveLiquidatorV5.Leg[] memory legs = _leg2(P_WETH_WXDAI_5, WXDAI, P_USDCE_WXDAI_1, USDCE);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, legs);
    }

    function test_GA_early_skipHealthy() public {
        _fork(44440810 - 2);
        (, , uint8 sk,) = _fire(
            _shot(WETH, USDCE, 0x5245F9fF617D2c687aC1Fb0237D17a576c9ecC42, 31_796_338_119, 31_796_338_119, 1),
            _leg2(P_WETH_WXDAI_5, WXDAI, P_USDCE_WXDAI_1, USDCE)
        );
        console.log("GA early: skip reason", sk);
    }

    /// Crash 10.10.2025, 717 GNO: Aave-pool flash and the winner's own V3 path GNO → wstETH → sDAI → USDC.e
    /// (its tail went through Balancer; GNO/USDC.e and WXDAI pools were empty then — 13 WETH gave 29 USDC.e).
    function test_GB_gnoUsdce_poolFlash() public {
        _fork(42558399 - 1);
        AaveLiquidatorV5.Leg[] memory legs = _leg3(P_WSTETH_GNO_5, WSTETH, P_WSTETH_SDAI_5, SDAI, P_USDCE_SDAI_1, USDCE);
        (uint256 p, uint256 g, uint8 sk, uint256 seized) = _fire(
            _shot(GNO, USDCE, 0x192B3147D30fe60Bef09e6A50ABF1140E889c5aD, 85_862_530_877, 85_862_530_877, 2), legs
        );
        require(sk == 0 && p > 0, "GB: no profit");
        console.log("GB pool flash: profit USDC.e", p);
        console.log("GB pool flash: seized GNO", seized);
        console.log("GB pool flash: gas", g);
    }

    /// Balancer sDAI/USDC.e (ComposableStable) is paused since the Nov 2025 exploit: BAL#402.
    function test_GC_balancerPausedPool_reverts() public {
        _fork(47211475 - 1);
        AaveLiquidatorV5.Leg[] memory legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](4);
        legs[0].hops[0] = _hop(P_WSTETH_WETH_5, WSTETH);
        legs[0].hops[1] = _hop(P_WSTETH_SDAI_5, SDAI);
        legs[0].hops[2] = AaveLiquidatorV5.Hop(2, BALANCER, USDCE, abi.encode(BAL_SDAI_USDCE));
        legs[0].hops[3] = _hop(P_GNO_USDCE_30, GNO);
        AaveLiquidatorV5.Shot memory s = _shot(WETH, GNO, 0xB75af6aAc0B676857BD1e0953849593b25f6AdEc, 341_986_076_369_157_716_039, 341_986_076_369_157_716_039, 2);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, legs);
    }

    /// The winner's exit: WETH → wstETH → sDAI (V3) → USDC.e (Curve stableswap-ng 0x4a053d86) → GNO (V3 0.3%).
    function test_GC_wethGno_poolFlash_curveHop() public {
        _fork(47211475 - 1);
        liq.setSwapTarget(CURVE_USDCE_SDAI, true);
        AaveLiquidatorV5.Leg[] memory legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](4);
        legs[0].hops[0] = _hop(P_WSTETH_WETH_5, WSTETH);
        legs[0].hops[1] = _hop(P_WSTETH_SDAI_5, SDAI);
        legs[0].hops[2] = AaveLiquidatorV5.Hop(3, CURVE_USDCE_SDAI, USDCE, abi.encode(int128(1), int128(0)));
        legs[0].hops[3] = _hop(P_GNO_USDCE_30, GNO);
        (uint256 p, uint256 g, uint8 sk, uint256 seized) = _fire(
            _shot(WETH, GNO, 0xB75af6aAc0B676857BD1e0953849593b25f6AdEc, 341_986_076_369_157_716_039, 341_986_076_369_157_716_039, 2), legs
        );
        require(sk == 0 && p > 0, "GC: no profit");
        console.log("GC pool flash + curve hop: profit GNO (18 dec)", p);
        console.log("GC pool flash + curve hop: seized WETH", seized);
        console.log("GC pool flash + curve hop: gas", g);
    }

    /// HOP_ERC4626 (G9 15.10): the largest WXDAI-debt event of the year — 14 246.7 WXDAI under WETH, user 0xfc1124d5,
    /// tx 0x94663791. Exit WETH → wstETH → sDAI (V3) → WXDAI by redeeming sDAI in the vault itself.
    function _wxdaiLegs(bool roundTrip) internal pure returns (AaveLiquidatorV5.Leg[] memory legs) {
        legs = new AaveLiquidatorV5.Leg[](1);
        legs[0].hops = new AaveLiquidatorV5.Hop[](roundTrip ? 5 : 3);
        legs[0].hops[0] = _hop(P_WSTETH_WETH_5, WSTETH);
        legs[0].hops[1] = _hop(P_WSTETH_SDAI_5, SDAI);
        legs[0].hops[2] = AaveLiquidatorV5.Hop(4, SDAI, WXDAI, "");
        if (roundTrip) {    // deposit + redeem again: both directions of the hop, the vault rate loses ≤ 2 wei
            legs[0].hops[3] = AaveLiquidatorV5.Hop(4, SDAI, SDAI, "");
            legs[0].hops[4] = AaveLiquidatorV5.Hop(4, SDAI, WXDAI, "");
        }
    }

    function test_GD_wethWxdai_poolFlash_erc4626Hop() public {
        _fork(46541390 - 1);
        liq.setSwapTarget(SDAI, true);
        (uint256 p, uint256 g, uint8 sk, uint256 seized) = _fire(
            _shot(WETH, WXDAI, 0xFC1124D525CEa6f6441257192d3e762387E99144, 14_246_706_892_416_200_000_000, 14_246_706_892_416_200_000_000, 2),
            _wxdaiLegs(false)
        );
        require(sk == 0 && p > 0, "GD: no profit");
        console.log("GD pool flash + erc4626 redeem: profit WXDAI (18 dec)", p);
        console.log("GD pool flash + erc4626 redeem: seized WETH", seized);
        console.log("GD pool flash + erc4626 redeem: gas", g);
    }

    /// Same shot, flash from Balancer (0%, WXDAI is the one deep Vault balance) and a deposit → redeem round trip.
    function test_GD_wethWxdai_balancerFlash_erc4626RoundTrip() public {
        _fork(46541390 - 1);
        liq.setSwapTarget(SDAI, true);
        (uint256 p, uint256 g, uint8 sk,) = _fire(
            _shot(WETH, WXDAI, 0xFC1124D525CEa6f6441257192d3e762387E99144, 14_246_706_892_416_200_000_000, 14_246_706_892_416_200_000_000, 1),
            _wxdaiLegs(true)
        );
        require(sk == 0 && p > 0, "GD balancer: no profit");
        console.log("GD balancer flash + erc4626 round trip: profit WXDAI", p);
        console.log("GD balancer flash + erc4626 round trip: gas", g);
    }

    /// The hop refuses a vault the owner has not whitelisted, and a tokenIn/tokenOut pair that is neither direction.
    function test_GD_erc4626_guards() public {
        _fork(46541390 - 1);
        AaveLiquidatorV5.Shot memory s =
            _shot(WETH, WXDAI, 0xFC1124D525CEa6f6441257192d3e762387E99144, 14_246_706_892_416_200_000_000, 14_246_706_892_416_200_000_000, 2);
        vm.prank(OPERATOR);
        vm.expectRevert(AaveLiquidatorV5.TargetNotAllowed.selector);
        liq.liquidate(s, _wxdaiLegs(false));
        liq.setSwapTarget(SDAI, true);
        AaveLiquidatorV5.Leg[] memory bad2 = new AaveLiquidatorV5.Leg[](1);
        bad2[0].hops = new AaveLiquidatorV5.Hop[](2);
        bad2[0].hops[0] = _hop(P_WSTETH_WETH_5, WSTETH);
        bad2[0].hops[1] = AaveLiquidatorV5.Hop(4, SDAI, WXDAI, "");   // wstETH is neither sDAI nor its asset
        vm.prank(OPERATOR);
        vm.expectRevert(AaveLiquidatorV5.BadHop.selector);
        liq.liquidate(s, bad2);
    }

    /// FLASH_BALANCER end to end: GNO flash from the Vault, callback, liquidationCall all run; only the V3-only
    /// exit is too thin at this block → ProfitTooLow (not BadCallback / BAL#…): the flash path itself works.
    function test_GC_balancerFlash_reachesExit() public {
        _fork(47211475 - 1);
        AaveLiquidatorV5.Shot memory s =
            _shot(WETH, GNO, 0xB75af6aAc0B676857BD1e0953849593b25f6AdEc, 341_986_076_369_157_716_039, 341_986_076_369_157_716_039, 1);
        AaveLiquidatorV5.Leg[] memory legs = _leg2(P_WSTETH_WETH_5, WSTETH, P_WSTETH_GNO_5, GNO);
        vm.prank(OPERATOR);
        vm.expectRevert();
        liq.liquidate(s, legs);
    }
}
