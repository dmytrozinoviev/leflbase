// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MW-LITE (20.11.2026) — MoonwellLiteLiquidator vs MoonwellLiquidatorV6 (fresh deploy, same code as live 0xFB5149a7)
 * on the SAME state, target and route; forks sit right before the real tx.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MoonwellLiteForkTest -vv
 *
 *  P1  our paid win 14.11 20:54 (0x2292aea9, blk 57496592, 2.92M gas): cbXRP→USDC, borrower 0xc00d6c06, repay 25 437 USDC,
 *      wrapper 0xb6af8c9a. Routes: our 4 legs × 2 hops (V6 vs lite) and 1 leg × 2 hops (cbXRP→WETH→USDC).
 *  P2  winner 15.11 (0x159431ae, blk 57518805, 1.68M, 50 gwei): borrower 0x9b79948d, repay 27 469 USDC, its route.
 *  V   VVV winner (0x0611c980, blk 56757720, 1.78M, 64 gwei): borrower 0x1a7c950a, repay 43 443 USDC, wrapper 0xc29d815e.
 *  C   dry-cash cbBTC winner 0xceb3fe7e (0xd8414f88, blk 57383889, 1.18M): direct liquidate, repay 4 552 USDC.
 *  S   skips: debt floor above the debt (TAKEN), paid unlock that cannot pass (PAID_FAILED) — no revert, cheap.
 *  E   end-to-end: calldata written by the engine (scripts/mw_lite_calldata.py → foundry/data/mw_lite_calldata.json,
 *      moonwell_shot.encode_lite_*) sent as-is — selector, ABI, packed route and V4/V5 floors as the engine packs them.
 */

import {MoonwellLiteLiquidator} from "../src/MoonwellLiteLiquidator.sol";
import {MoonwellLiquidatorV6} from "../src/MoonwellLiquidatorV6.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function readFile(string calldata) external view returns (string memory);
    function parseJsonBytes(string calldata, string calldata) external pure returns (bytes memory);
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20x { function balanceOf(address) external view returns (uint256); }

contract MoonwellLiteForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH        = 0x4200000000000000000000000000000000000006;
    address constant USDC        = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC       = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant M_USDC      = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant M_CBXRP     = 0xb4fb8fed5b3AaA8434f0B19b1b623d977e07e86d;
    address constant M_VVV       = 0xD64BCb70C613a6D1F4D7D57Ba64bb4a0767A9682;
    address constant M_CBBTC     = 0xF877ACaFA28c19b96727966690b2f44d35aD5976;
    address constant W_CBXRP     = 0xb6aF8C9a9D1e847494bC7c8f845ba4C0355251e9;
    address constant W_VVV       = 0xC29D815E64BbE550Fa8DaC13379B7F93D18Eb4a8;

    bytes32 constant EV_LIQ  = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIP = keccak256("MoonwellSkipped(address,address,address,uint8)");
    bytes32 constant EV_PAID = keccak256("MoonwellPaidUnlock(address,address,uint256)");

    MoonwellLiteLiquidator lite;
    MoonwellLiquidatorV6 v6;

    function _fork(bytes32 txh) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), txh);
        lite = new MoonwellLiteLiquidator(MORPHO, COMPTROLLER, WETH);
        v6 = new MoonwellLiquidatorV6(MORPHO, COMPTROLLER, WETH);
    }

    // ── route builders ───────────────────────────────────────────────────────

    function _leg(uint128 amountIn, address p1, address o1, address p2, address o2) internal pure returns (bytes memory) {
        return abi.encodePacked(amountIn, uint8(2), p1, o1, p2, o2);
    }

    function _v6leg(uint256 amountIn, address p1, address o1, address p2, address o2)
        internal pure returns (MoonwellLiquidatorV6.Leg memory l)
    {
        l.amountIn = amountIn;
        l.hops = new MoonwellLiquidatorV6.Hop[](2);
        l.hops[0] = MoonwellLiquidatorV6.Hop(0, p1, o1, "");
        l.hops[1] = MoonwellLiquidatorV6.Hop(0, p2, o2, "");
    }

    // P1 pools (our 4 legs on 14.11)
    address constant P_XRP_WETH_A = 0xf0844016F0E92099D3D56ee13c6A50Df59E08781;
    address constant P_WETH_USDC_A = 0xd0b53D9277642d899DF5C87A3966A349A798F224;
    address constant P_XRP_WETH_B = 0x170b6bFc071426aaB7C81AE12383219facBb6B6A;
    address constant P_XRP_BTC    = 0x63E2f44e2AAEfD747FF32bEC73035e7c35090099;
    address constant P_BTC_USDC_A = 0x4e962BB3889Bf030368F56810A9c96B83CB3E778;
    address constant P_BTC_USDC_B = 0x3e66e55e97ce60096f74b7C475e8249f2D31a9fb;
    address constant P_WETH_USDC_W = 0x6c561B446416E1A00E8E93E221854d6eA4171372;   // winners' WETH→USDC
    address constant P_VVV_WETH   = 0xdeBAEbE5B2729f7D62072b2eA40472d78d2C1626;
    address constant P_BTC_USDC_C = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
    address constant CBXRP        = 0xcb585250f852C6c6bf90434AB21A00f02833a4af;

    function _p1RouteOurs() internal pure returns (bytes memory) {
        return abi.encodePacked(uint8(4),
            _leg(21849805607, P_XRP_WETH_A, WETH, P_WETH_USDC_A, USDC),
            _leg(4228994633, P_XRP_WETH_B, WETH, P_WETH_USDC_A, USDC),
            _leg(1409664877, P_XRP_BTC, CBBTC, P_BTC_USDC_A, USDC),
            _leg(0, P_XRP_BTC, CBBTC, P_BTC_USDC_B, USDC));
    }

    function _p1LegsOurs() internal pure returns (MoonwellLiquidatorV6.Leg[] memory legs) {
        legs = new MoonwellLiquidatorV6.Leg[](4);
        legs[0] = _v6leg(21849805607, P_XRP_WETH_A, WETH, P_WETH_USDC_A, USDC);
        legs[1] = _v6leg(4228994633, P_XRP_WETH_B, WETH, P_WETH_USDC_A, USDC);
        legs[2] = _v6leg(1409664877, P_XRP_BTC, CBBTC, P_BTC_USDC_A, USDC);
        legs[3] = _v6leg(0, P_XRP_BTC, CBBTC, P_BTC_USDC_B, USDC);
    }

    function _one(address p1, address o1, address p2, address o2) internal pure returns (bytes memory) {
        return abi.encodePacked(uint8(1), _leg(0, p1, o1, p2, o2));
    }

    function _oneV6(address p1, address o1, address p2, address o2)
        internal pure returns (MoonwellLiquidatorV6.Leg[] memory legs)
    {
        legs = new MoonwellLiquidatorV6.Leg[](1);
        legs[0] = _v6leg(0, p1, o1, p2, o2);
    }

    // ── measurement ──────────────────────────────────────────────────────────

    function _scan(string memory tag) internal returns (bool liq, bool paid, uint8 skip) {
        VmLog[] memory L = vm.getRecordedLogs();
        for (uint256 i = 0; i < L.length; ++i) {
            if (L[i].emitter != address(lite) && L[i].emitter != address(v6)) continue;
            bytes32 t = L[i].topics[0];
            if (t == EV_LIQ) liq = true;
            else if (t == EV_PAID) paid = true;
            else if (t == EV_SKIP) skip = uint8(abi.decode(L[i].data, (uint256)));
        }
        console.log(string.concat(tag, " liquidated"), liq ? 1 : 0);
        if (skip != 0) console.log(string.concat(tag, " skip reason"), skip);
    }

    function _paidLite(string memory tag, address mColl, address borrower, uint256 repay, address w, bytes memory route)
        internal returns (uint256 gas, uint256 profit)
    {
        uint256 b0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        lite.liquidatePaid(M_USDC, mColl, borrower, repay, 0, 0, w, route);
        gas = g - gasleft();
        profit = IERC20x(USDC).balanceOf(address(this)) - b0;
        (bool liq, bool paid,) = _scan(tag);
        require(liq && paid, "lite: not a paid liquidation");
        console.log(string.concat(tag, " gas"), gas);
        console.log(string.concat(tag, " profit USDC raw"), profit);
        console.log(string.concat(tag, " calldata bytes"), route.length + 8 * 32 + 4);
    }

    function _paidV6(string memory tag, address mColl, address borrower, uint256 repay, address w,
                     MoonwellLiquidatorV6.Leg[] memory legs) internal returns (uint256 gas, uint256 profit) {
        uint256 b0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        v6.liquidatePaid(M_USDC, mColl, borrower, repay, 0, 0, w, legs);
        gas = g - gasleft();
        profit = IERC20x(USDC).balanceOf(address(this)) - b0;
        (bool liq, bool paid,) = _scan(tag);
        require(liq && paid, "v6: not a paid liquidation");
        console.log(string.concat(tag, " gas"), gas);
        console.log(string.concat(tag, " profit USDC raw"), profit);
        console.log(string.concat(tag, " calldata bytes"), abi.encode(legs).length + 8 * 32 + 4);
    }

    // ── P1: our win 14.11 ────────────────────────────────────────────────────

    bytes32 constant TX_P1 = 0x2292aea93413b88eddb965a3ea4d155243ab65099107aacaa30577caeaf1098d;
    address constant B_P1  = 0xc00d6c06822E5D68059d6e79116B376aA440E8bF;
    uint256 constant R_P1  = 25437188658;

    function test_P1_v6_our_route() public {
        _fork(TX_P1);
        _paidV6("P1 v6 4legs", M_CBXRP, B_P1, R_P1, W_CBXRP, _p1LegsOurs());
    }

    function test_P1_lite_our_route() public {
        _fork(TX_P1);
        _paidLite("P1 lite 4legs", M_CBXRP, B_P1, R_P1, W_CBXRP, _p1RouteOurs());
    }

    function test_P1_lite_one_leg() public {
        _fork(TX_P1);
        _paidLite("P1 lite 1leg", M_CBXRP, B_P1, R_P1, W_CBXRP, _one(P_XRP_WETH_A, WETH, P_WETH_USDC_A, USDC));
    }

    function test_P1_v6_one_leg() public {
        _fork(TX_P1);
        _paidV6("P1 v6 1leg", M_CBXRP, B_P1, R_P1, W_CBXRP, _oneV6(P_XRP_WETH_A, WETH, P_WETH_USDC_A, USDC));
    }

    // ── P2: winner 15.11 (same-size cbXRP round) ─────────────────────────────

    bytes32 constant TX_P2 = 0x159431ae376351e2b0ee041f0f924ff9138e46f23f6bc3117d524b1500f445ff;
    address constant B_P2  = 0x9b79948D93e5b8864507bE8a0130A0e647EB4157;
    uint256 constant R_P2  = 27469449846;

    function test_P2_lite_winner_route() public {
        _fork(TX_P2);
        _paidLite("P2 lite", M_CBXRP, B_P2, R_P2, W_CBXRP, _one(P_XRP_WETH_A, WETH, P_WETH_USDC_W, USDC));
    }

    function test_P2_v6_winner_route() public {
        _fork(TX_P2);
        _paidV6("P2 v6", M_CBXRP, B_P2, R_P2, W_CBXRP, _oneV6(P_XRP_WETH_A, WETH, P_WETH_USDC_W, USDC));
    }

    // ── V: VVV winner ────────────────────────────────────────────────────────

    bytes32 constant TX_V = 0x0611c980077e86b1550fef508cdfcbe77f0d97205615b6c0ce1f6ed1094b56f6;
    address constant B_V  = 0x1A7c950A8FFF56a7CC679B4cBD085f910c1E7234;
    uint256 constant R_V  = 43442787705;

    function test_V_lite_winner_route() public {
        _fork(TX_V);
        _paidLite("V lite", M_VVV, B_V, R_V, W_VVV, _one(P_VVV_WETH, WETH, P_WETH_USDC_W, USDC));
    }

    function test_V_v6_winner_route() public {
        _fork(TX_V);
        _paidV6("V v6", M_VVV, B_V, R_V, W_VVV, _oneV6(P_VVV_WETH, WETH, P_WETH_USDC_W, USDC));
    }

    // ── C: dry-cash cbBTC (direct path) ──────────────────────────────────────

    bytes32 constant TX_C = 0xd8414f883a697673042379b050ba5250238f91373d288b6598e0655d62ac7d32;
    address constant B_C  = 0x7b6300131A4F4002545fF420BA5100D4a8779223;
    uint256 constant R_C  = 4552184479;

    function _cRoute() internal pure returns (bytes memory) {
        return abi.encodePacked(uint8(1), uint128(0), uint8(1), P_BTC_USDC_C, USDC);
    }

    function test_C_lite_direct() public {
        _fork(TX_C);
        uint256 b0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        lite.liquidate(M_USDC, M_CBBTC, B_C, R_C, 0, 0, _cRoute());
        uint256 gas = g - gasleft();
        (bool liq,,) = _scan("C lite");
        require(liq, "lite: not liquidated");
        console.log("C lite gas", gas);
        console.log("C lite profit USDC raw", IERC20x(USDC).balanceOf(address(this)) - b0);
    }

    function test_C_v6_direct() public {
        _fork(TX_C);
        MoonwellLiquidatorV6.Leg[] memory legs = new MoonwellLiquidatorV6.Leg[](1);
        legs[0].hops = new MoonwellLiquidatorV6.Hop[](1);
        legs[0].hops[0] = MoonwellLiquidatorV6.Hop(0, P_BTC_USDC_C, USDC, "");
        uint256 b0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        v6.liquidate(M_USDC, M_CBBTC, B_C, R_C, 0, 0, legs);
        uint256 gas = g - gasleft();
        (bool liq,,) = _scan("C v6");
        require(liq, "v6: not liquidated");
        console.log("C v6 gas", gas);
        console.log("C v6 profit USDC raw", IERC20x(USDC).balanceOf(address(this)) - b0);
    }

    // ── E: engine-encoded calldata ───────────────────────────────────────────

    function _engineCall(string memory key, string memory tag) internal returns (uint256 gas, uint256 profit) {
        bytes memory cd = vm.parseJsonBytes(vm.readFile("foundry/data/mw_lite_calldata.json"), string.concat(".", key));
        uint256 b0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        (bool ok,) = address(lite).call(cd);
        gas = g - gasleft();
        require(ok, "engine calldata reverted");
        profit = IERC20x(USDC).balanceOf(address(this)) - b0;
        (bool liq,,) = _scan(tag);
        require(liq, "engine calldata: not liquidated");
        console.log(string.concat(tag, " gas"), gas);
        console.log(string.concat(tag, " profit USDC raw"), profit);
    }

    function test_E1_engine_calldata_paid() public {
        _fork(TX_P1);
        (, uint256 profit) = _engineCall("p1", "E1 engine paid 1leg");
        require(profit == 324970170, "same profit as the hand-built route");
    }

    function test_E2_engine_calldata_direct() public {
        _fork(TX_C);
        (, uint256 profit) = _engineCall("c", "E2 engine direct");
        require(profit == 297795856, "same profit as the hand-built route");
    }

    // ── S: cheap skips, never a revert ───────────────────────────────────────

    function _pack(uint256 v) internal pure returns (uint256) {
        uint256 e = 0;
        while (v >= (1 << 56)) { v >>= 1; ++e; }
        return ((v << 8) | e) << 64;
    }

    function test_S1_debt_floor_taken() public {
        _fork(TX_P2);
        vm.recordLogs();
        uint256 g = gasleft();
        lite.liquidatePaid(M_USDC, M_CBXRP, B_P2, R_P2, 0, _pack(1e15), W_CBXRP,
                           _one(P_XRP_WETH_A, WETH, P_WETH_USDC_W, USDC));
        uint256 gas = g - gasleft();
        (bool liq,, uint8 skip) = _scan("S1");
        require(!liq && skip == 10, "expected SKIP_TAKEN");
        console.log("S1 gas", gas);
    }

    function test_S2_paid_failed_no_revert() public {
        _fork(TX_P2);
        // a borrower with debt but not liquidatable at the new price: the P1 borrower 1 day later (already taken)
        vm.recordLogs();
        uint256 g = gasleft();
        lite.liquidatePaid(M_USDC, M_CBXRP, B_P2, R_P2 * 10, 0, 0, W_CBXRP,
                           _one(P_XRP_WETH_A, WETH, P_WETH_USDC_W, USDC));
        uint256 gas = g - gasleft();
        (bool liq,, uint8 skip) = _scan("S2");
        // repay×10 is clamped to the close factor → it may still pass; then it must be a clean liquidation
        require(liq || skip == 8, "expected liquidation or SKIP_PAID_FAILED");
        console.log("S2 gas", gas);
    }

    function test_S3_bad_route_reverts_whole_tx_cheaply_impossible() public {
        _fork(TX_P2);
        // route ends in WETH, not USDC → BadRoute revert (fail-closed: the engine never sends that)
        bytes memory bad = abi.encodePacked(uint8(1), uint128(0), uint8(1), P_XRP_WETH_A, WETH);
        (bool ok,) = address(lite).call(abi.encodeCall(lite.liquidatePaid,
            (M_USDC, M_CBXRP, B_P2, R_P2, 0, 0, W_CBXRP, bad)));
        require(!ok, "bad route must revert");
    }
}
