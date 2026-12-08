// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MWV4 fork tests — the 13.11.2026 13:32 loss replayed against V4 (cheap exit on the collateral cash).
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate --mc MoonwellLiquidatorV4ForkTest -vv
 *
 * Our tx 0x854e7938 (block 56 931 961 idx 2): mUSDC ← mcbETH, borrower 0x3772a13e, repay ceiling 227.53 USDC,
 * minProfit 0.500122 USDC, legs cbETH→WETH→USDC. cbETH cash before it: 0.00003 (Mint 56 931 956, drained by
 * 0x5301c7dd/0x5ac9bc14/0x20f63594 in 56/58/59). On chain (V3): ProfitTooLow(67210, 562904), 1 869 711 gas.
 *
 *  C1  no floor (V3-style deadline) → the same ProfitTooLow as on chain: V4 = V3 without a floor.
 *  C2  floor 0.05 cbETH (≈ half the planned redeem) → Skipped(NO_CASH) before accrue/getAccountLiquidity, cheap.
 *  C3  floor = cash exactly → passes the cash check, on-chain redeem clamps strictly below → Skipped(SHRUNK).
 *  C4  end of block 56 931 957 (cash 0.0495 cbETH, before the competitors' redeems), floor 0.01 cbETH →
 *      the shot goes through: MoonwellLiquidated, profit ≥ minProfit (the money we lost the race for).
 */

import {MoonwellLiquidatorV4} from "../src/MoonwellLiquidatorV4.sol";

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

interface IMTokenView { function getCash() external view returns (uint256); }

contract MoonwellLiquidatorV4ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH        = 0x4200000000000000000000000000000000000006;
    address constant USDC        = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant M_USDC      = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant M_CBETH     = 0x3bf93770f2d4a794c3d9EBEfBAeBAE2a8f09A5E5;
    address constant BORROWER    = 0x3772A13E719F7bAf3A5793ea288627cA6AaA94E0;
    address constant POOL_CBETH_WETH = 0x03bf20662F76312aEc31EF28d4a024E1ECa108Af;
    address constant POOL_WETH_USDC  = 0xd0b53D9277642d899DF5C87A3966A349A798F224;

    bytes32 constant TX_OURS  = 0x854e79384c808954acc7092d64db24751ece92a16e7c3e421710739869db7598;
    uint256 constant REPAY    = 227528258;
    uint256 constant MIN_PROF = 500122;
    uint256 constant TS       = 1794576774;

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");

    MoonwellLiquidatorV4 liq;

    function _legs() internal pure returns (MoonwellLiquidatorV4.Leg[] memory legs) {
        MoonwellLiquidatorV4.Hop[] memory hops = new MoonwellLiquidatorV4.Hop[](2);
        hops[0] = MoonwellLiquidatorV4.Hop(0, POOL_CBETH_WETH, WETH, "");
        hops[1] = MoonwellLiquidatorV4.Hop(0, POOL_WETH_USDC, USDC, "");
        legs = new MoonwellLiquidatorV4.Leg[](1);
        legs[0] = MoonwellLiquidatorV4.Leg(0, hops);
    }

    function _fork(bool atTx, uint256 blockNumber) internal {
        if (atTx) vm.createSelectFork(vm.envString("FORK_URL"), TX_OURS);
        else vm.createSelectFork(vm.envString("FORK_URL"), blockNumber);
        liq = new MoonwellLiquidatorV4(MORPHO, COMPTROLLER, WETH);   // owner + operator = this test
    }

    function _shot(uint256 floor) internal returns (uint256 gasUsed) {
        uint256 g = gasleft();
        liq.liquidate(M_USDC, M_CBETH, BORROWER, REPAY, MIN_PROF, TS | (floor << 128), _legs());
        gasUsed = g - gasleft();
    }

    function _skipReason() internal returns (uint8 reason, bool liquidated) {
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter != address(liq)) continue;
            if (logs[i].topics[0] == EV_SKIPPED) reason = abi.decode(logs[i].data, (uint8));
            if (logs[i].topics[0] == EV_LIQUIDATED) liquidated = true;
        }
    }

    function test_C1_no_floor_reverts_like_chain() public {
        _fork(true, 0);
        try this.shotExternal(0) { revert("expected ProfitTooLow"); }
        catch (bytes memory err) {
            require(bytes4(err) == MoonwellLiquidatorV4.ProfitTooLow.selector, "not ProfitTooLow");
        }
    }

    function shotExternal(uint256 floor) external returns (uint256) { return _shot(floor); }

    function test_C2_cash_floor_cheap_skip() public {
        _fork(true, 0);
        vm.recordLogs();
        uint256 gasUsed = _shot(5e16);
        (uint8 reason,) = _skipReason();
        console.log("C2 gas", gasUsed);
        require(reason == 5, "expected Skipped(NO_CASH)");
        require(gasUsed < 80_000, "cash exit not cheap");   // 62k measured vs 1 869 711 on chain
    }

    function test_C3_size_floor_skip() public {
        _fork(true, 0);
        uint256 cash = IMTokenView(M_CBETH).getCash();
        console.log("C3 cash", cash);
        vm.recordLogs();
        uint256 gasUsed = _shot(cash);
        (uint8 reason,) = _skipReason();
        console.log("C3 gas", gasUsed);
        require(reason == 9, "expected Skipped(SHRUNK)");
    }

    function test_C4_cash_there_goes_through() public {
        _fork(false, 56931957);
        vm.warp(TS - 1);
        vm.recordLogs();
        uint256 gasUsed = _shot(1e16);
        (uint8 reason, bool liquidated) = _skipReason();
        console.log("C4 gas", gasUsed);
        console.log("C4 skip", reason);
        require(liquidated, "expected MoonwellLiquidated");
    }
}
