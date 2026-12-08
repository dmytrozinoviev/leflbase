// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * LITE2 (20.11.2026) — MorphoLiteLiquidatorV2.liquidateBatch vs our live V7 0xB94a2a58 vs the winner, same state.
 *
 * RESULT (20.11): same route → V7 ≈ winner; LITE2 batch +40k (nested callbacks + per-target pre-read), capped single
 * −3% (957k → 928k). NOT deployed: the gap seen in prod (893k–4.65M limits) is the engine's route split (4 legs ×
 * 2 hops) and limit-based bidding, not the contract.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MorphoLiteV2ForkTest -vv
 *
 *  L  pour 20.11 16:03:49, block 60001121: fork right before 0x48C38637's tx idx 3 (8 cbBTC/USDC leftovers behind the
 *     Atlas metacall, 631,738 gas, 410 gwei, $1,004 premium); one hop UniV3 cbBTC/USDC 0.05% (0xfbb6eed8) — its route.
 *  L2 same block, its 2nd tx (idx 4, 590,733 gas, 8 more targets) — fork right before it.
 *  E  15:58:41 block 59999624: cbBTC/EURC 0xA9334A34 ($168k debt, $7.4k premium) — fork before 0x8C44ef35 (1.41M gas);
 *     route cbBTC→USDC (0xfbb6eed8) → EURC (Slipstream 0xdc65a7a6), maxSeized = a third of the collateral (router cap).
 *  S  all targets already taken → BatchSkipped, cheap.
 */

import {MorphoLiteLiquidatorV2, MarketParams} from "../src/MorphoLiteLiquidatorV2.sol";
import {MorphoBatchLiquidatorV7, MarketParams as MP7} from "../src/MorphoBatchLiquidatorV7.sol";

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function prank(address) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20 { function balanceOf(address) external view returns (uint256); }

contract MorphoLiteV2ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    MorphoBatchLiquidatorV7 constant V7 = MorphoBatchLiquidatorV7(payable(0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44));
    address constant LANE  = 0xEdbd00e52545161E682F92Bf1D0C81355F533C19;   // KEY_3 (LEFT), operator of V7
    address constant USDC  = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant EURC  = 0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42;
    address constant CBBTC = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant IRM   = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    address constant P_BTC_USDC = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
    address constant P_USDC_EURC = 0xdc65a7a69E1d647b12E87de6C1C7a84Db80C0703;

    bytes32 constant TX_L  = 0x3a67a0913da42537e99bbf4ded6f9d8bfad9f685086f4d5e67a05fe1adb50daf;
    bytes32 constant TX_L2 = 0x77b13c008a72bffd4e54430d12aa016e6df2e89d254a499313cabf4c901155fa;
    bytes32 constant TX_E  = 0x3c1a8546e7dd90f83763058ee9a9efe772dd13d2eaacfba6aa58b04bdbfadfa3;

    function _mpUsdc() internal pure returns (MarketParams memory) {
        return MarketParams(USDC, CBBTC, 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9, IRM, 860000000000000000);
    }

    function _mpEurc() internal pure returns (MarketParams memory) {
        return MarketParams(EURC, CBBTC, 0xA857411CB2231a6A87a3bEF987a4cED8A067d799, IRM, 860000000000000000);
    }

    function _bL() internal pure returns (address[] memory b) {
        b = new address[](8);
        b[0] = 0xe0e8b9199d31Dc586913971cbDfb5a77A810d7a0; b[1] = 0x27c26767b3BCC5360B14196F5683e7D432DEAc96;
        b[2] = 0x9eC6Fa8fa89abAc365e7FB2336DBF25485Ee74c4; b[3] = 0xEAF7BF0dC3A48CC099438b34aEe84712eC5eC94C;
        b[4] = 0xc2278c94c40AA72aCab63ABAe84b58999f19aFA7; b[5] = 0x703Bc6557B62dE05d44AB1B7515746c9d8EaED75;
        b[6] = 0xdDf4e2dF7d2734b4f507bfd463CC7aF16c6206e4; b[7] = 0xf025eA96E574b64D336Cd610DecDEE602e33150C;
    }

    function _bL2() internal pure returns (address[] memory b) {
        b = new address[](8);
        b[0] = 0xDE60C33293d545C3EeF2ee1D33Ca11aF3EB798AD; b[1] = 0x3ce5E8728f0E5284ccae0686f80F68048e345577;
        b[2] = 0x1497A77ae6FE19d926C602A68CAcAF49651e9Ea9; b[3] = 0xc7D95024F703562641E9b44Da77F1cA572Fc20b1;
        b[4] = 0x2a8A91e3Dc2e8745Cded94e166bE0BA231b88640; b[5] = 0x0b03938b22a727435465bc23bA64A11Bb5974A90;
        b[6] = 0x3BB82a70162096d8EB438EEC60123F87f6c1d3BF; b[7] = 0x84cDfE4BF707A45Ec379f835d73fCA53988d6b5E;
    }

    function _route1() internal pure returns (bytes memory) {
        return abi.encodePacked(uint16(0), uint8(1), P_BTC_USDC, USDC);
    }

    function _routeEurc() internal pure returns (bytes memory) {
        return abi.encodePacked(uint16(0), uint8(2), P_BTC_USDC, USDC, P_USDC_EURC, EURC);
    }

    function _lite2() internal returns (MorphoLiteLiquidatorV2 l) {
        l = new MorphoLiteLiquidatorV2(MORPHO);
        l.approveMorpho(USDC, true);
        l.approveMorpho(EURC, true);
        l.setOperator(LANE, true);
    }

    function _runLite2(bytes32 txh, MarketParams memory mp, address[] memory bs, uint256 maxSeized, bytes memory route,
                       string memory tag) internal returns (uint256 used, uint256 profit) {
        vm.createSelectFork(vm.envString("FORK_URL"), txh);
        MorphoLiteLiquidatorV2 l = _lite2();
        uint256 b0 = IERC20(mp.loanToken).balanceOf(address(this));
        vm.prank(LANE);
        uint256 g = gasleft();
        l.liquidateBatch(mp, bs, maxSeized, 0, route);
        used = g - gasleft();
        profit = IERC20(mp.loanToken).balanceOf(address(this)) - b0;
        console.log(string.concat(tag, " LITE2 gas"), used);
        console.log(string.concat(tag, " LITE2 profit (loan 6dp)"), profit);
        require(IERC20(mp.collateralToken).balanceOf(address(l)) == 0, "lite2: collateral left");
        require(IERC20(mp.loanToken).balanceOf(address(l)) == 0, "lite2: loan left");
    }

    function _runV7(bytes32 txh, MarketParams memory mp, address[] memory bs, uint256 maxSeized, string memory tag)
        internal returns (uint256 used, uint256 profit)
    {
        vm.createSelectFork(vm.envString("FORK_URL"), txh);
        address owner = V7.owner();
        uint256 b0 = IERC20(mp.loanToken).balanceOf(owner);
        bool eur = mp.loanToken == EURC;
        MorphoBatchLiquidatorV7.Hop[] memory h = new MorphoBatchLiquidatorV7.Hop[](eur ? 2 : 1);
        h[0] = MorphoBatchLiquidatorV7.Hop(0, P_BTC_USDC, USDC, "");
        if (eur) h[1] = MorphoBatchLiquidatorV7.Hop(0, P_USDC_EURC, EURC, "");
        MorphoBatchLiquidatorV7.Leg[] memory legs = new MorphoBatchLiquidatorV7.Leg[](1);
        legs[0] = MorphoBatchLiquidatorV7.Leg(0, h);
        vm.prank(LANE);
        uint256 g = gasleft();
        V7.batch(MP7(mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv), bs, 0, 0, 0, 0, 0, legs, maxSeized);
        used = g - gasleft();
        profit = IERC20(mp.loanToken).balanceOf(owner) - b0;
        console.log(string.concat(tag, " V7 gas"), used);
        console.log(string.concat(tag, " V7 profit (loan 6dp)"), profit);
    }

    function test_L_eight_leftovers() public {
        (uint256 gV7, uint256 pV7) = _runV7(TX_L, _mpUsdc(), _bL(), 0, "L");
        (uint256 gL, uint256 pL) = _runLite2(TX_L, _mpUsdc(), _bL(), 0, _route1(), "L");
        console.log("L winner 0x48C38637 gas (receipt)", 631738);
        require(pL > 0 && pV7 > 0, "no profit");
        // ЗАМЕР 20.11: V7 658,240 / LITE2 697,980 / победитель 631,738 — вложенные колбэки + предпроверка каждой цели
        // дороже флеш-займа V7; новый контракт НЕ выкладывается. Разрыв в проде — ноги маршрута/лимит, не контракт.
        require(gL < gV7 + 60_000 && gV7 < 700_000, "regression");
    }

    function test_L2_eight_more() public {
        (uint256 gV7,) = _runV7(TX_L2, _mpUsdc(), _bL2(), 0, "L2");
        (uint256 gL, uint256 pL) = _runLite2(TX_L2, _mpUsdc(), _bL2(), 0, _route1(), "L2");
        console.log("L2 winner gas (receipt)", 590733);
        require(pL > 0 && gL < gV7 + 60_000 && gV7 < 680_000, "regression");   // 634,335 / 674,075 / 590,733
    }

    function test_E_eurc_capped_single() public {
        address[] memory b = new address[](1);
        b[0] = 0xA9334A34f0FE9F6AdB2EB532B3FC00E464CC9132;
        // cap: a third of ~2.9 cbBTC collateral (plan said router capacity 30%)
        _runV7(TX_E, _mpEurc(), b, 98_000_000, "E");
        _runLite2(TX_E, _mpEurc(), b, 98_000_000, _routeEurc(), "E");
        console.log("E winner 0x8C44ef35 gas (receipt)", 1414661);
    }

    function test_S_taken_is_cheap_skip() public {
        // state AFTER the winner's tx: fork at the next tx of the block (idx 4) — the 8 of L are gone
        vm.createSelectFork(vm.envString("FORK_URL"), TX_L2);
        MorphoLiteLiquidatorV2 l = _lite2();
        vm.prank(LANE);
        uint256 g = gasleft();
        l.liquidateBatch(_mpUsdc(), _bL(), 0, 0, _route1());
        uint256 used = g - gasleft();
        console.log("S skip gas", used);
        require(used < 120_000, "skip too expensive");
    }
}
