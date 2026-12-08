// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * B5 fork test — replay of the 15.09 cbXRP cascade on the real position.
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate -vv
 *
 * Fork = block 51354207 (N*−1). cbXRP round 684 was transmitted in 51354202
 * (ts 1789497751); the DualAggregator applies it by cutoff once block.timestamp >
 * transmit + 10, i.e. in N* = 51354208 (ts 1789497763) — see the B4a replay in the review.
 * At N*−1 the oracle still returns the old price: that is the "landed one block early" case.
 * Warping to ts(N*) applies the new price, and 0x549f8311 ($79.6k debt) becomes the prize
 * 0xceE74050 took at idx 1 of N* (tx 0x944fcc13…): seized 67 763.96764 cbXRP, paid
 * 79 623.043151 USDC, got 88 655.687523 USDC out of three routes.
 *
 * No forge-std: the few cheatcodes used are declared below.
 */

import {MorphoLiquidatorV5, MarketParams} from "../src/MorphoLiquidatorV5.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function warp(uint256) external;
    function roll(uint256) external;
    function prank(address) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function expectRevert(bytes4) external;
    function expectRevert() external;
    function envOr(string calldata name, bytes calldata defaultValue) external view returns (bytes memory);
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

interface IMorphoView {
    function position(bytes32 id, address user) external view returns (uint256, uint128, uint128);
}

contract MorphoLiquidatorV5ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBXRP  = 0xcb585250f852C6c6bf90434AB21A00f02833a4af;
    address constant WETH   = 0x4200000000000000000000000000000000000006;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;

    // cbXRP/USDC Morpho market 0xd4a903dc… (idToMarketParams on-chain)
    address constant ORACLE = 0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    uint256 constant LLTV   = 0.625e18;
    bytes32 constant MARKET_ID = 0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109;

    // Pools the 15.09 winner routed through (factory() read on-chain 28.09)
    address constant P_XRP_WETH_SS3  = 0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6; // SlipStream new factory 0xf8f2eb49, ts100
    address constant P_XRP_CBBTC_SS3 = 0x62916B911F2B64d0e3A3b72472D6f8C08c75DcAA; // SlipStream new factory, ts100
    address constant P_WETH_USDC_SS3 = 0x3FE04A59Ebd38cF06080a6F60a98D124eb59392A; // SlipStream new factory, ts50
    address constant P_CBBTC_USDC_SS3= 0x160D7E9d948B16c163332a277b393c288408eb12; // SlipStream new factory, ts50
    address constant P_WETH_USDC_UNI3= 0x6c561B446416E1A00E8E93E221854d6eA4171372; // Uniswap V3 0.30%
    address constant P_WETH_USDC_UNI05=0xd0b53D9277642d899DF5C87A3966A349A798F224; // Uniswap V3 0.05%

    address constant BORROWER = 0x549f831126e518fBda101db5f76BC22edf204463;
    uint256 constant WINNER_SEIZED   = 67_763_967_640;   // 67 763.96764 cbXRP (6 dec)
    uint256 constant WINNER_REPAID   = 79_623_043_151;   // USDC
    uint256 constant WINNER_USDC_OUT = 88_655_687_523;   // 53 310.23 + 17 815.65 + 17 529.80

    uint256 constant FORK_BLOCK = 51354207;          // N*−1
    uint256 constant TS_NSTAR   = 1789497763;        // ts(51354208)

    MorphoLiquidatorV5 liq;
    address constant OPERATOR = address(0x0FEE);

    function setUp() public {
        vm.createSelectFork(vm.envString("FORK_URL"), FORK_BLOCK);
        liq = new MorphoLiquidatorV5(MORPHO);
        liq.setOperator(OPERATOR, true);
    }

    // ── helpers ──────────────────────────────────────────────────────────────

    function _mp() internal pure returns (MarketParams memory) {
        return MarketParams(USDC, CBXRP, ORACLE, IRM, LLTV);
    }

    function _hop(address pool, address tokenOut) internal pure returns (MorphoLiquidatorV5.Hop memory) {
        return MorphoLiquidatorV5.Hop(0, pool, tokenOut, "");
    }

    /// The winner's split: 60% cbXRP→WETH(SS3)→USDC(SS3), 20% cbXRP→cbBTC(SS3)→USDC(SS3),
    /// the rest cbXRP→WETH(SS3)→USDC(Uni 0.30%).
    function _winnerLegs() internal pure returns (MorphoLiquidatorV5.Leg[] memory legs) {
        legs = new MorphoLiquidatorV5.Leg[](3);
        legs[0].amountIn = 40_658_380_584;
        legs[0].hops = new MorphoLiquidatorV5.Hop[](2);
        legs[0].hops[0] = _hop(P_XRP_WETH_SS3, WETH);
        legs[0].hops[1] = _hop(P_WETH_USDC_SS3, USDC);
        legs[1].amountIn = 13_552_793_528;
        legs[1].hops = new MorphoLiquidatorV5.Hop[](2);
        legs[1].hops[0] = _hop(P_XRP_CBBTC_SS3, CBBTC);
        legs[1].hops[1] = _hop(P_CBBTC_USDC_SS3, USDC);
        legs[2].amountIn = 0;   // the rest (13 552.793528)
        legs[2].hops = new MorphoLiquidatorV5.Hop[](2);
        legs[2].hops[0] = _hop(P_XRP_WETH_SS3, WETH);
        legs[2].hops[1] = _hop(P_WETH_USDC_UNI3, USDC);
    }

    function _singleLeg() internal pure returns (MorphoLiquidatorV5.Leg[] memory legs) {
        legs = new MorphoLiquidatorV5.Leg[](1);
        legs[0].hops = new MorphoLiquidatorV5.Hop[](2);
        legs[0].hops[0] = _hop(P_XRP_WETH_SS3, WETH);
        legs[0].hops[1] = _hop(P_WETH_USDC_UNI05, USDC);
    }

    function _toNstar() internal {
        vm.warp(TS_NSTAR);
        vm.roll(FORK_BLOCK + 1);
    }

    function _skipReason() internal returns (bool found, uint8 reason) {
        VmLog[] memory logs = vm.getRecordedLogs();
        bytes32 sig = keccak256("MorphoSkipped(address,bytes32,uint8)");
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].emitter == address(liq) && logs[i].topics[0] == sig) {
                return (true, abi.decode(logs[i].data, (uint8)));
            }
        }
    }

    function _eq(uint256 a, uint256 b, string memory what) internal pure {
        require(a == b, what);
    }

    // ── 1. Early landing: N*−1, price not applied → return, no revert ────────

    function test_earlyLanding_returnsCheaply() public {
        _eq(liq.checkLiquidatable(_mp(), BORROWER, WINNER_SEIZED, 0), 1, "precheck must say HEALTHY at N*-1");

        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 0, 0, _winnerLegs());
        g -= gasleft();
        (bool found, uint8 reason) = _skipReason();
        require(found && reason == 1, "expected MorphoSkipped(HEALTHY)");
        (, uint128 bs,) = IMorphoView(MORPHO).position(MARKET_ID, BORROWER);
        require(bs > 0, "position must be untouched");
        console.log("early landing (N*-1): skip gas, execution only", g);
    }

    // ── 2. The prize: N*, the winner's split ─────────────────────────────────

    function test_cascadePrize_winnerSplit() public {
        _toNstar();
        _eq(liq.checkLiquidatable(_mp(), BORROWER, WINNER_SEIZED, 0), 0, "precheck must say OK at N*");

        address ownerAddr = liq.owner();
        uint256 before = IERC20View(USDC).balanceOf(ownerAddr);
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 1_000e6, 0, _winnerLegs());
        g -= gasleft();
        uint256 profit = IERC20View(USDC).balanceOf(ownerAddr) - before;

        console.log("winner split: gas, execution only", g);
        console.log("winner split: profit USDC (6 dec)", profit);
        console.log("winner's own profit USDC (6 dec)", WINNER_USDC_OUT - WINNER_REPAID);
        require(profit + WINNER_REPAID == WINNER_USDC_OUT, "same pools, same state -> same USDC out as the winner");
        _eq(IERC20View(CBXRP).balanceOf(address(liq)), 0, "no collateral left on the contract");
        _eq(IERC20View(USDC).balanceOf(address(liq)), 0, "no USDC left on the contract");
    }

    // ── 3. The gas target: one route, two hops, SlipStream-3 → Uniswap V3 ───

    function test_singleRoute_gas() public {
        _toNstar();
        uint256 seized = 5_000e6;  // 5 000 cbXRP ≈ $7.6k
        address ownerAddr = liq.owner();
        uint256 before = IERC20View(USDC).balanceOf(ownerAddr);
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mp(), BORROWER, seized, 0, 1, 0, _singleLeg());
        g -= gasleft();
        console.log("single route cbXRP->WETH(SS3)->USDC(Uni0.05): gas, execution only", g);
        console.log("single route: profit USDC (6 dec)", IERC20View(USDC).balanceOf(ownerAddr) - before);
    }

    // ── 4. Lost race: someone liquidated first → return, no revert ───────────

    function test_afterCompetitor_fullyTaken_returns() public {
        _toNstar();
        vm.prank(OPERATOR);
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 0, 0, _winnerLegs());
        // the same shot again = the loser's tx landing behind the winner
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 0, 0, _winnerLegs());
        g -= gasleft();
        (bool found, uint8 reason) = _skipReason();
        require(found && (reason == 3 || reason == 2 || reason == 1), "expected MorphoSkipped");
        console.log("lost race: skip reason", reason);
        console.log("lost race: skip gas, execution only", g);
    }

    // ── 5. Profit guard is the real guard ────────────────────────────────────

    function test_profitGuard_reverts() public {
        _toNstar();
        vm.prank(OPERATOR);
        vm.expectRevert();   // ProfitTooLow bubbles up through Morpho
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 20_000e6, 0, _winnerLegs());
    }

    // ── 6. Deadline ──────────────────────────────────────────────────────────

    function test_expired_returns() public {
        _toNstar();
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 0, TS_NSTAR - 1, _winnerLegs());
        (bool found, uint8 reason) = _skipReason();
        require(found && reason == 4, "expected MorphoSkipped(EXPIRED)");
    }

    // ── B5b: calldata, собранная САМИМ ДВИЖКОМ (scripts/b5b_fork_plan.py) ─────
    //   V5_ENGINE_CALLDATA=0x… FORK_URL=… forge test --isolate --mt test_engineCalldata -vv
    // Движок видел позицию, оракул в N* и состояние всех пулов V5_POOLS в N*−1 — ровно то,
    // что на форке. Без переменной тест ничего не делает (остальные от него не зависят).

    function test_engineCalldata_b5b() public {
        bytes memory cd = vm.envOr("V5_ENGINE_CALLDATA", bytes(""));
        if (cd.length == 0) {
            console.log("V5_ENGINE_CALLDATA not set - skipped", 0);
            return;
        }
        _toNstar();
        address ownerAddr = liq.owner();
        uint256 before = IERC20View(USDC).balanceOf(ownerAddr);
        (uint256 s0,, uint128 c0) = IMorphoView(MORPHO).position(MARKET_ID, BORROWER);
        s0;
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        (bool ok,) = address(liq).call(cd);
        g -= gasleft();
        require(ok, "engine calldata reverted");
        (bool skipped,) = _skipReason();
        require(!skipped, "engine shot was skipped by the precheck");
        (,, uint128 c1) = IMorphoView(MORPHO).position(MARKET_ID, BORROWER);
        uint256 profit = IERC20View(USDC).balanceOf(ownerAddr) - before;
        console.log("engine: seized cbXRP (6 dec)", uint256(c0 - c1));
        console.log("engine: gas, execution only", g);
        console.log("engine: profit USDC (6 dec)", profit);
        console.log("winner's own profit USDC (6 dec)", WINNER_USDC_OUT - WINNER_REPAID);
        require(profit > 0, "engine shot must be profitable");
        _eq(IERC20View(CBXRP).balanceOf(address(liq)), 0, "no collateral left on the contract");
        _eq(IERC20View(USDC).balanceOf(address(liq)), 0, "no USDC left on the contract");
    }

    // ── 7. Access control & callback guards ──────────────────────────────────

    function test_nonOperator_reverts() public {
        _toNstar();
        vm.prank(address(0xBAD));
        vm.expectRevert(MorphoLiquidatorV5.NotOperator.selector);
        liq.liquidate(_mp(), BORROWER, WINNER_SEIZED, 0, 0, 0, _winnerLegs());
    }

    function test_morphoCallback_outsideLiquidation_reverts() public {
        vm.prank(MORPHO);
        vm.expectRevert(MorphoLiquidatorV5.BadCallback.selector);
        liq.onMorphoLiquidate(1, "");
    }

    function test_swapCallback_fromStranger_reverts() public {
        vm.prank(P_XRP_WETH_SS3);  // even a real pool, outside our own swap
        vm.expectRevert(MorphoLiquidatorV5.BadCallback.selector);
        liq.uniswapV3SwapCallback(1, 0, abi.encode(USDC));
    }

    function test_aggregatorHop_notWhitelisted_reverts() public {
        _toNstar();
        MorphoLiquidatorV5.Leg[] memory legs = new MorphoLiquidatorV5.Leg[](1);
        legs[0].hops = new MorphoLiquidatorV5.Hop[](1);
        legs[0].hops[0] = MorphoLiquidatorV5.Hop(1, address(0xA66), USDC, hex"00");
        vm.prank(OPERATOR);
        vm.expectRevert();   // TargetNotAllowed, bubbled through Morpho
        liq.liquidate(_mp(), BORROWER, 1_000e6, 0, 0, 0, legs);
    }

    function test_legNotEndingInLoanToken_reverts() public {
        _toNstar();
        MorphoLiquidatorV5.Leg[] memory legs = new MorphoLiquidatorV5.Leg[](1);
        legs[0].hops = new MorphoLiquidatorV5.Hop[](1);
        legs[0].hops[0] = _hop(P_XRP_WETH_SS3, WETH);
        vm.prank(OPERATOR);
        vm.expectRevert();   // BadHop
        liq.liquidate(_mp(), BORROWER, 1_000e6, 0, 0, 0, legs);
    }
}
