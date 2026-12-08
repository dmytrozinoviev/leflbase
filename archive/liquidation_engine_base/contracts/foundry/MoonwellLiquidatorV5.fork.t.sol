// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MWV5 fork tests — the night 13→14.11.2026 paid shot replayed against V5 (cheap exit when already taken).
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MoonwellLiquidatorV5ForkTest -vv
 *
 * Our tx 0xae75c71c (block 57 163 408 idx 2, KEY_1 nonce 359): liquidatePaid mUSDC ← mcbXRP, borrower 0x35a1481b,
 * repay ceiling 5 816.79 USDC, wrapper 0xb6aF8C9a. The competitor 0x6d589483 took the borrower in 57 163 406 idx 22
 * (paid unlock): stored debt 11 633.57 → 5 817.95 USDC. On chain (V4): flash → wrapper failed → Skipped(8),
 * 1 170 031 gas (−$14).
 *
 *  D1  no debt floor (V4-style deadline, the exact chain args) → Skipped(PAID_FAILED) and ~1M gas, as on chain.
 *  D2  debt floor 0.75 × the debt the engine planned on (11 633.57 USDC) → Skipped(TAKEN) before accrue/flash, cheap.
 *  D3  end of block 57 163 405 (before the competitor) with the same floor → the floor does not fire.
 *  D4  debtFloor() decodes what the engine packs (mantissa << exponent, rounded down).
 */

import {MoonwellLiquidatorV5} from "../src/MoonwellLiquidatorV5.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function warp(uint256) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

contract MoonwellLiquidatorV5ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH        = 0x4200000000000000000000000000000000000006;
    address constant USDC        = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant M_USDC      = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant M_CBXRP     = 0xb4fb8fed5b3AaA8434f0B19b1b623d977e07e86d;
    address constant BORROWER    = 0x35A1481b16F24D350a2bf1e5a973DC8fd8420C94;
    address constant WRAPPER     = 0xb6aF8C9a9D1e847494bC7c8f845ba4C0355251e9;

    bytes32 constant TX_OURS   = 0xae75c71c41b04569ba18bad50e0b1782afc0cb56e169bff6ea933ecdfff56aa7;
    uint256 constant REPAY     = 5816787718;
    uint256 constant MIN_PROF  = 500122;
    uint256 constant DEADLINE  = 1019212364195467553676276426342100581407635523168; // ts | minRedeem << 128 (V4)
    uint256 constant DEBT_PLAN = 11633573227;     // borrowBalanceStored before the competitor (block 57 163 405)

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");

    MoonwellLiquidatorV5 liq;

    function _legs() internal pure returns (MoonwellLiquidatorV5.Leg[] memory legs) {
        legs = new MoonwellLiquidatorV5.Leg[](2);
        MoonwellLiquidatorV5.Hop[] memory h0 = new MoonwellLiquidatorV5.Hop[](2);
        h0[0] = MoonwellLiquidatorV5.Hop(0, 0x170b6bFc071426aaB7C81AE12383219facBb6B6A, WETH, "");
        h0[1] = MoonwellLiquidatorV5.Hop(0, 0xd0b53D9277642d899DF5C87A3966A349A798F224, USDC, "");
        legs[0] = MoonwellLiquidatorV5.Leg(5840632085, h0);
        MoonwellLiquidatorV5.Hop[] memory h1 = new MoonwellLiquidatorV5.Hop[](1);
        h1[0] = MoonwellLiquidatorV5.Hop(0, 0x3733cbB1402C788900A0A152e61c9aA31888FB95, USDC, "");
        legs[1] = MoonwellLiquidatorV5.Leg(0, h1);
    }

    /// The engine's packing (moonwell_shot.pack_debt_floor): 56-bit mantissa, 8-bit exponent, rounded down.
    function _pack(uint256 floor) internal pure returns (uint256) {
        uint256 e = 0;
        while ((floor >> e) >= (1 << 56)) ++e;
        return (((floor >> e) << 8) | e) << 64;
    }

    function _shot(uint256 minDebt) internal returns (uint256 gasUsed) {
        uint256 g = gasleft();
        liq.liquidatePaid(M_USDC, M_CBXRP, BORROWER, REPAY, MIN_PROF, DEADLINE | (minDebt == 0 ? 0 : _pack(minDebt)),
                          WRAPPER, _legs());
        gasUsed = g - gasleft();
    }

    function _result() internal returns (uint8 reason, bool liquidated) {
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter != address(liq)) continue;
            if (logs[i].topics[0] == EV_SKIPPED) reason = abi.decode(logs[i].data, (uint8));
            if (logs[i].topics[0] == EV_LIQUIDATED) liquidated = true;
        }
    }

    function _forkAtOurTx() internal {
        vm.createSelectFork(vm.envString("FORK_URL"), TX_OURS);
        liq = new MoonwellLiquidatorV5(MORPHO, COMPTROLLER, WETH);   // owner + operator = this test
    }

    function test_D1_no_floor_paid_failed_like_chain() public {
        _forkAtOurTx();
        vm.recordLogs();
        uint256 gasUsed = _shot(0);
        (uint8 reason,) = _result();
        console.log("D1 gas", gasUsed);
        require(reason == 8, "expected Skipped(PAID_FAILED) as on chain");
        require(gasUsed > 500_000, "expected the expensive path");
    }

    function test_D2_debt_floor_cheap_skip() public {
        _forkAtOurTx();
        vm.recordLogs();
        uint256 gasUsed = _shot(DEBT_PLAN * 3 / 4);
        (uint8 reason,) = _result();
        console.log("D2 gas", gasUsed);
        require(reason == 10, "expected Skipped(TAKEN)");
        require(gasUsed < 80_000, "taken exit not cheap");   // 60k measured vs 1 197 087 without the floor
    }

    function test_D3_before_competitor_floor_passes() public {
        vm.createSelectFork(vm.envString("FORK_URL"), 57163405);
        liq = new MoonwellLiquidatorV5(MORPHO, COMPTROLLER, WETH);
        vm.recordLogs();
        uint256 gasUsed = _shot(DEBT_PLAN * 3 / 4);
        (uint8 reason, bool liquidated) = _result();
        console.log("D3 gas", gasUsed);
        console.log("D3 skip", reason);
        console.log("D3 liquidated", liquidated ? 1 : 0);
        require(reason != 10, "floor must not fire before the competitor");
    }

    function test_D4_pack_roundtrip() public {
        _forkAtOurTx();
        uint256[4] memory xs = [uint256(DEBT_PLAN * 3 / 4), 1, (1 << 56) - 1, 123456789e18];
        for (uint256 i = 0; i < 4; ++i) {
            uint256 d = liq.debtFloor(DEADLINE | _pack(xs[i]));
            require(d <= xs[i] && d * 1001 / 1000 >= xs[i] - 1, "debtFloor roundtrip");
        }
        require(liq.debtFloor(DEADLINE) == 0, "V4 deadline must mean no floor");
    }
}
