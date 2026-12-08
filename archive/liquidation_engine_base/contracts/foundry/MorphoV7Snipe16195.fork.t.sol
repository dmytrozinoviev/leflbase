// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * SNP (14.11.2026) — real gas of our live MorphoBatchLiquidatorV7 0xB94a2a58 on a lean route, round cbBTC 16195.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MorphoV7Snipe16195ForkTest -vv
 *
 * Fork = state right before 0x4131C1b5's tx (block 57 164 692 idx 3, 500 gwei, 15 targets for $4 966 in 1.90M gas),
 * i.e. after the Atlas metacall (idx 2, 11 targets). Our planner priced these targets at 1.0–2.9M gas per tx
 * (base 500k ×0.8 + router base 200k + SlipStream legs ×1.3) → the 0.20 ETH lane could bid ≤ ~180 gwei.
 * Here: the same contract, one leg through the Uniswap V3 cbBTC/USDC 0.05% pool (0xfbb6eed8), prank = LEFT lane.
 *
 *  S1  top target (0x362ff740, prize ≈ $704)            → gas, profit
 *  S2  top-2 (+0x6a310022, ≈ $643)                      → gas, profit
 *  S4  top-4                                            → gas, profit
 */

import {MorphoBatchLiquidatorV7, MarketParams} from "../src/MorphoBatchLiquidatorV7.sol";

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

contract MorphoV7Snipe16195ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    MorphoBatchLiquidatorV7 constant V7 = MorphoBatchLiquidatorV7(payable(0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44));
    address constant LANE   = 0xEdbd00e52545161E682F92Bf1D0C81355F533C19;   // KEY_3 (LEFT), operator of V7
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant ORACLE = 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    address constant POOL_UNI_005 = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
    bytes32 constant TX_BOT = 0xE60FeB23B788622713Fa3016C8bEb7E6585Fd9906e2219c7e98831cc8958cae3;

    function _mp() internal pure returns (MarketParams memory) {
        return MarketParams(USDC, CBBTC, ORACLE, IRM, 860000000000000000);
    }

    function _legs() internal pure returns (MorphoBatchLiquidatorV7.Leg[] memory legs) {
        MorphoBatchLiquidatorV7.Hop[] memory h = new MorphoBatchLiquidatorV7.Hop[](1);
        h[0] = MorphoBatchLiquidatorV7.Hop(0, POOL_UNI_005, USDC, "");
        legs = new MorphoBatchLiquidatorV7.Leg[](1);
        legs[0] = MorphoBatchLiquidatorV7.Leg(0, h);
    }

    function _run(address[] memory bs, string memory tag) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), TX_BOT);
        address owner = V7.owner();
        uint256 before = IERC20(USDC).balanceOf(owner);
        vm.prank(LANE);
        uint256 g = gasleft();
        V7.batch(_mp(), bs, 0, 0, 0, 0, 0, _legs(), 0);
        uint256 used = g - gasleft();
        uint256 profit = IERC20(USDC).balanceOf(owner) - before;
        console.log(string.concat(tag, " gas"), used);
        console.log(string.concat(tag, " profit USDC (6dp)"), profit);
        require(profit > 0, "no profit");
    }

    function test_S1_top1() public {
        address[] memory bs = new address[](1);
        bs[0] = 0x362ff7400D34137DFbBE1175f9fFB0766b74470e;
        _run(bs, "S1");
    }

    function test_S2_top2() public {
        address[] memory bs = new address[](2);
        bs[0] = 0x362ff7400D34137DFbBE1175f9fFB0766b74470e;
        bs[1] = 0x6A3100224827D32A2F186038a74C054da90befDF;
        _run(bs, "S2");
    }

    function test_S4_top4() public {
        address[] memory bs = new address[](4);
        bs[0] = 0x362ff7400D34137DFbBE1175f9fFB0766b74470e;
        bs[1] = 0x6A3100224827D32A2F186038a74C054da90befDF;
        bs[2] = 0xa7EBf9E46db33aC1dF6889D5CAFa144C87E515b6;
        bs[3] = 0x98CCC84E885dDa795D27469e14bfcf3819B1e405;
        _run(bs, "S4");
    }

    address constant POOL_AERO_CL = 0x4e962BB3889Bf030368F56810A9c96B83CB3E778;

    function _legsVar(uint256 v) internal pure returns (MorphoBatchLiquidatorV7.Leg[] memory legs) {
        if (v == 1) {                                   // Aerodrome CL 0.04% only
            MorphoBatchLiquidatorV7.Hop[] memory h = new MorphoBatchLiquidatorV7.Hop[](1);
            h[0] = MorphoBatchLiquidatorV7.Hop(0, POOL_AERO_CL, USDC, "");
            legs = new MorphoBatchLiquidatorV7.Leg[](1);
            legs[0] = MorphoBatchLiquidatorV7.Leg(0, h);
        } else {                                        // 50/50 Uni 0.05% + Aerodrome CL
            MorphoBatchLiquidatorV7.Hop[] memory a = new MorphoBatchLiquidatorV7.Hop[](1);
            a[0] = MorphoBatchLiquidatorV7.Hop(0, POOL_UNI_005, USDC, "");
            MorphoBatchLiquidatorV7.Hop[] memory b = new MorphoBatchLiquidatorV7.Hop[](1);
            b[0] = MorphoBatchLiquidatorV7.Hop(0, POOL_AERO_CL, USDC, "");
            legs = new MorphoBatchLiquidatorV7.Leg[](2);
            legs[0] = MorphoBatchLiquidatorV7.Leg(5000, a);
            legs[1] = MorphoBatchLiquidatorV7.Leg(0, b);
        }
    }

    function _runV(address[] memory bs, uint256 v, string memory tag) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), TX_BOT);
        address owner = V7.owner();
        uint256 before = IERC20(USDC).balanceOf(owner);
        vm.prank(LANE);
        uint256 g = gasleft();
        V7.batch(_mp(), bs, 0, 0, 0, 0, 0, _legsVar(v), 0);
        uint256 used = g - gasleft();
        console.log(string.concat(tag, " gas"), used);
        console.log(string.concat(tag, " profit USDC (6dp)"), IERC20(USDC).balanceOf(owner) - before);
    }

    function _top4() internal pure returns (address[] memory bs) {
        bs = new address[](4);
        bs[0] = 0x362ff7400D34137DFbBE1175f9fFB0766b74470e;
        bs[1] = 0x6A3100224827D32A2F186038a74C054da90befDF;
        bs[2] = 0xa7EBf9E46db33aC1dF6889D5CAFa144C87E515b6;
        bs[3] = 0x98CCC84E885dDa795D27469e14bfcf3819B1e405;
    }

    function test_A1_top1_aero() public { address[] memory bs = new address[](1); bs[0] = _top4()[0]; _runV(bs, 1, "A1"); }
    function test_A2_top1_split() public { address[] memory bs = new address[](1); bs[0] = _top4()[0]; _runV(bs, 2, "A2"); }
    function test_A4_top4_split() public { _runV(_top4(), 2, "A4"); }
}
