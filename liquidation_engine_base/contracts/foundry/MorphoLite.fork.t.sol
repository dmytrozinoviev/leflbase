// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * LITE (17.11.2026) — MorphoLiteLiquidator vs our live V7 0xB94a2a58 on the SAME state, target and route.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MorphoLiteForkTest -vv
 *
 *  X  cbXRP round 2822 (17.11, N*=58530317): fork right before the winner 0x0fae8aff (idx 2, 241k gas, 45.5 gwei),
 *     target 0xFA27c57D ($28.5 premium), one hop UniV3 cbXRP/USDC 1% (0x3733cbb1) — the winner's route.
 *  J  JitoSOL 14.11 (block 57252312): fork right before our V7 single (446k), target 0xadae9e25, two hops
 *     JitoSOL→cbBTC (0xe2b8c33a) → USDC (0xfbb6eed8) — the route V7 used.
 *  B  cbBTC round 16195 (SNP): fork right before 0x4131C1b5, top target 0x362ff740, one hop UniV3 0.05%.
 *  S  skip: healthy borrower → BatchSkipped, no revert, cheap.
 */

import {MorphoLiteLiquidator, MarketParams} from "../src/MorphoLiteLiquidator.sol";
import {MorphoBatchLiquidatorV7, MarketParams as MP7} from "../src/MorphoBatchLiquidatorV7.sol";

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function prank(address) external;
    function expectRevert() external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20 { function balanceOf(address) external view returns (uint256); }

contract MorphoLiteForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    MorphoBatchLiquidatorV7 constant V7 = MorphoBatchLiquidatorV7(payable(0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44));
    address constant LANE   = 0xEdbd00e52545161E682F92Bf1D0C81355F533C19;   // KEY_3 (LEFT), operator of V7 since 13.11
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant CBXRP  = 0xcb585250f852C6c6bf90434AB21A00f02833a4af;
    address constant JITO   = 0x97bE14Dd8f994A5364573BC035D85309E7CB34de;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;

    struct Case { bytes32 tx; MarketParams mp; address borrower; address[] pools; address[] outs; }

    function _x() internal pure returns (Case memory c) {
        c.tx = 0xf973bd69542856a82972ad65b0a72eadde7e565bf4c9f7bf344264b02794a68c;
        c.mp = MarketParams(USDC, CBXRP, 0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE, IRM, 625000000000000000);
        c.borrower = 0xFA27c57Dd87c455b2610599875b730e9cEA4c3B6;
        c.pools = new address[](1); c.pools[0] = 0x3733cbB1402C788900A0A152e61c9aA31888FB95;
        c.outs = new address[](1);  c.outs[0] = USDC;
    }

    function _j() internal pure returns (Case memory c) {
        c.tx = 0x17bd2328b96d1b6d6eb39a9ac4dcc72871afa0d365ab1a681da3e39a6cf8bac7;
        c.mp = MarketParams(USDC, JITO, 0x78F772F5Fcc03256260cC1165e34Da9bb3f9BE1C, IRM, 625000000000000000);
        c.borrower = 0xAdaE9e25f060be6e62206646cF7cd01fD9c3fe7b;
        c.pools = new address[](2);
        c.pools[0] = 0xe2B8c33AE97658ceaD06AfD47c7F3857e5851871; c.pools[1] = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
        c.outs = new address[](2);  c.outs[0] = CBBTC; c.outs[1] = USDC;
    }

    function _b() internal pure returns (Case memory c) {
        c.tx = 0xE60FeB23B788622713Fa3016C8bEb7E6585Fd9906e2219c7e98831cc8958cae3;
        c.mp = MarketParams(USDC, CBBTC, 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9, IRM, 860000000000000000);
        c.borrower = 0x362ff7400D34137DFbBE1175f9fFB0766b74470e;
        c.pools = new address[](1); c.pools[0] = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
        c.outs = new address[](1);  c.outs[0] = USDC;
    }

    function _route(Case memory c) internal pure returns (bytes memory r) {
        r = abi.encodePacked(uint16(0), uint8(c.pools.length));
        for (uint256 i = 0; i < c.pools.length; ++i) r = abi.encodePacked(r, c.pools[i], c.outs[i]);
    }

    function _legsV7(Case memory c) internal pure returns (MorphoBatchLiquidatorV7.Leg[] memory legs) {
        MorphoBatchLiquidatorV7.Hop[] memory h = new MorphoBatchLiquidatorV7.Hop[](c.pools.length);
        for (uint256 i = 0; i < c.pools.length; ++i) h[i] = MorphoBatchLiquidatorV7.Hop(0, c.pools[i], c.outs[i], "");
        legs = new MorphoBatchLiquidatorV7.Leg[](1);
        legs[0] = MorphoBatchLiquidatorV7.Leg(0, h);
    }

    function _lite() internal returns (MorphoLiteLiquidator lite) {
        lite = new MorphoLiteLiquidator(MORPHO);
        lite.approveMorpho(USDC, true);
        lite.setOperator(LANE, true);
    }

    function _runLite(Case memory c, string memory tag) internal returns (uint256 used, uint256 profit) {
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        MorphoLiteLiquidator lite = _lite();
        uint256 b0 = IERC20(USDC).balanceOf(address(this));      // owner of the fresh lite = this test
        bytes memory legs = _route(c);
        vm.prank(LANE);
        uint256 g = gasleft();
        lite.liquidate(c.mp, c.borrower, 0, legs);
        used = g - gasleft();
        profit = IERC20(USDC).balanceOf(address(this)) - b0;
        require(IERC20(USDC).balanceOf(address(lite)) == 0, "lite: profit left in contract");
        console.log(string.concat(tag, " LITE gas"), used);
        console.log(string.concat(tag, " LITE profit USDC 6dp"), profit);
        require(profit > 0, "lite: no profit");
        require(IERC20(c.mp.collateralToken).balanceOf(address(lite)) == 0, "lite: collateral left");
    }

    function _runV7(Case memory c, string memory tag) internal returns (uint256 used, uint256 profit) {
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        address owner = V7.owner();
        uint256 b0 = IERC20(USDC).balanceOf(owner);
        address[] memory bs = new address[](1);
        bs[0] = c.borrower;
        MP7 memory mp = MP7(c.mp.loanToken, c.mp.collateralToken, c.mp.oracle, c.mp.irm, c.mp.lltv);
        MorphoBatchLiquidatorV7.Leg[] memory legs = _legsV7(c);
        vm.prank(LANE);
        uint256 g = gasleft();
        V7.batch(mp, bs, 0, 0, 0, 0, 0, legs, 0);
        used = g - gasleft();
        profit = IERC20(USDC).balanceOf(owner) - b0;
        console.log(string.concat(tag, " V7 gas"), used);
        console.log(string.concat(tag, " V7 profit USDC 6dp"), profit);
    }

    function test_X_cbXRP_2822() public {
        (uint256 gl, uint256 pl) = _runLite(_x(), "X");
        (uint256 g7, uint256 p7) = _runV7(_x(), "X");
        require(gl < g7, "lite not cheaper");
        require(pl + 1e4 >= p7, "lite profit below V7");      // ≤ $0.01 rounding
    }

    function test_J_JitoSOL_1411() public {
        (uint256 gl, uint256 pl) = _runLite(_j(), "J");
        (uint256 g7, uint256 p7) = _runV7(_j(), "J");
        require(gl < g7, "lite not cheaper");
        require(pl + 1e4 >= p7, "lite profit below V7");
    }

    function test_B_cbBTC_16195() public {
        (uint256 gl, uint256 pl) = _runLite(_b(), "B");
        (uint256 g7, uint256 p7) = _runV7(_b(), "B");
        require(gl < g7, "lite not cheaper");
        require(pl + 1e4 >= p7, "lite profit below V7");
    }

    function test_S_healthy_skips() public {
        Case memory c = _x();
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        MorphoLiteLiquidator lite = _lite();
        bytes memory legs = _route(c);
        vm.prank(LANE);
        uint256 g = gasleft();
        lite.liquidate(c.mp, 0x000000000000000000000000000000000000dEaD, 0, legs);   // no position
        console.log("S skip gas", g - gasleft());
    }

    function test_N_not_operator_reverts() public {
        Case memory c = _x();
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        MorphoLiteLiquidator lite = _lite();
        bytes memory legs = _route(c);
        vm.prank(address(0xBEEF));
        vm.expectRevert();
        lite.liquidate(c.mp, c.borrower, 0, legs);
    }

    function test_P_minProfit_reverts() public {
        Case memory c = _x();
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        MorphoLiteLiquidator lite = _lite();
        bytes memory legs = _route(c);
        vm.prank(LANE);
        vm.expectRevert();
        lite.liquidate(c.mp, c.borrower, 1_000_000e6, legs);
    }

    function test_W_withdraw_owner_only() public {
        Case memory c = _x();
        vm.createSelectFork(vm.envString("FORK_URL"), c.tx);
        MorphoLiteLiquidator lite = _lite();
        vm.prank(LANE);
        vm.expectRevert();
        lite.withdraw(USDC, 0);
        lite.withdraw(USDC, 0);                                   // owner, empty balance — no revert
    }
}
