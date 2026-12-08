// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * BR6 fork test — cbZEC/USDC prize of 28.09 19:36 (Morpho market 0xe458a501…).
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate --mc MorphoLiquidatorV5ZecForkTest -vv
 *
 * Fork = block 51917435 (N*−1): ZEC/USD round 2487 was transmitted in this very block
 * (tx idx 152, ts 1790624217) and — this DualAggregator's cutoff is ~0, measured over 30 days —
 * the feed serves it from N* = 51917436 (ts 1790624219). At N*−1 the position 0xc8cad81e is
 * HF 1.0004; at the round price HF 0.9950. 0x759915f8 took it at idx 1 of N* (tx 0xa778c23e…,
 * tip 214 gwei, 808 733 gas): seized 30.4111704 cbZEC, sold it all into SlipStream-3
 * cbZEC/USDC 0x0fc47c17 for 42 043.603386 USDC, repaid 39 508.978184 USDC → 2 534.625202 USDC.
 *
 * Landing at the top of N* on the fork = warp to ts(N*) and roll to N* on the end state of N*−1
 * (the winner was idx 1; idx 0 is the L1-attributes deposit).
 *
 * 🔴 Only the PRECHECK is testable here. cbZEC is a Base-native token: its code is the single byte
 * 0xEF and the node executes calls to it natively — revm has no such token, so any cbZEC transfer on
 * this fork dies with OpcodeNotFound (the winner's own route too). Execution acceptance is an eth_call
 * on an archive node with blockOverrides(N*) through the deployed v5: scripts/br6_zec_callsim.py
 * (05.10: engine 3 230.94 USDC vs winner 2 534.63; winner route via v5 = 2 534.63 to the cent).
 */

import {MorphoLiquidatorV5, MarketParams} from "../src/MorphoLiquidatorV5.sol";

interface ZVm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function warp(uint256) external;
    function roll(uint256) external;
}

contract MorphoLiquidatorV5ZecForkTest {
    ZVm constant vm = ZVm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBZEC  = 0xB2000000000000000000008501b13360000cb2EC;

    // cbZEC/USDC Morpho market 0xe458a501… (blue-api + idToMarketParams, 05.10)
    address constant ORACLE = 0xa3CB2d7204F47a468B82C6fAb1CA9675e9F7A272;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    uint256 constant LLTV   = 0.625e18;
    address constant BORROWER = 0xC8CaD81E488dA2eBd8D63B22852F2F02629c849b;
    uint256 constant WINNER_SEIZED   = 3_041_117_040;    // 30.4111704 cbZEC (8 dec)

    uint256 constant FORK_BLOCK = 51917435;          // N*−1 = transmit block
    uint256 constant TS_NSTAR   = 1790624219;        // ts(51917436)

    MorphoLiquidatorV5 liq;
    address constant OPERATOR = address(0x0FEE);

    function setUp() public {
        vm.createSelectFork(vm.envString("FORK_URL"), FORK_BLOCK);
        liq = new MorphoLiquidatorV5(MORPHO);
        liq.setOperator(OPERATOR, true);
    }

    function _mp() internal pure returns (MarketParams memory) {
        return MarketParams(USDC, CBZEC, ORACLE, IRM, LLTV);
    }

    function _toNstar() internal {
        vm.warp(TS_NSTAR);
        vm.roll(FORK_BLOCK + 1);
    }

    // ── 1. N*−1: the round is in the chain but not applied → precheck says HEALTHY ──
    function test_zec_transmitBlock_healthy() public view {
        require(liq.checkLiquidatable(_mp(), BORROWER, WINNER_SEIZED, 0) == 1,
                "precheck must say HEALTHY in the transmit block");
    }

    // ── 2. N*: the round is applied → precheck says OK for the winner's size ──────────
    function test_zec_nstar_liquidatable() public {
        _toNstar();
        require(liq.checkLiquidatable(_mp(), BORROWER, WINNER_SEIZED, 0) == 0, "precheck must say OK at N*");
    }
}
