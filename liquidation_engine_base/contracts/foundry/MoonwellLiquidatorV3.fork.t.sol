// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MW-PAID fork tests (docs/2026-10_MOONWELL/2026-10-19_MW_PAID.md) — real paid unlocks replayed against
 * their actual winner (rule M3): fork at the winner's tx = the state it saw (transmit already in the block,
 * the wrapper still serving the cached round).
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate --mc MoonwellLiquidatorV3ForkTest -vv
 *
 *  P1  18.10 21:09 AERO/AERO, borrower 0xffa4a22b, block 52 784 222 idx 92 (0x59D7E90b through the AERO
 *      wrapper 0x3623c921): repay 27.27 AERO, liquidatorFee 0x1bb4afcd41 mAERO. Ours = the winner's fee.
 *  P1b same state, V1 path (`liquidate`) → Skipped(HEALTHY): without paying, the price is not there yet.
 *  P1c same state, liquidatePaid without a wrapper → Skipped(HEALTHY) (no paid branch).
 *  P2  the largest paid event of R5: AERO/AERO, borrower 0x2d7a6b61, block 51 670 276 idx 159
 *      (0xfa35cf1a), repay 78 236 AERO ($56.6k), liquidator bonus $1 138.
 *  P3  right after the P1 winner (idx 93): the round is public → liquidatePaid takes the free path
 *      (full bonus, no MoonwellPaidUnlock) on what close factor left, or — nothing left — Skipped(HEALTHY)
 *      without a paid attempt (`_roundPending` false).
 *  P4  P1 state, the wrapper call reverts (mocked: taken / healthy at the new price) → Skipped(PAID_FAILED),
 *      flash repaid, nothing left behind.
 *  P4b a block before the P1 transmit: no pending round to pay for → Skipped(HEALTHY), no paid attempt.
 *  D1  MW-PAID-D, Dual wrapper WETH (0x57DA741a over Dual ETH/USD): block 52 341 713 = Atlas unlock R (metacall
 *      idx 56), winner 0x6ca955f5 idx 218 paid there: WETH/USDC, borrower 0x9e91e017, repay 64.45 USDC,
 *      liquidatorFee 0x78c4f12 mWETH. Fork at the winner = after the metacall → ours = the winner's fee
 *      (one leg WETH→USDC, Uniswap V3 0.05%).
 *  D1b same block, fork at the metacall (before the unlock): the proxy still serves the old round → nothing
 *      to pay for → Skipped(HEALTHY) without a paid attempt (what a shot sent before the unlock would get).
 */

import {MoonwellLiquidatorV3} from "../src/MoonwellLiquidatorV3.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function prank(address) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function mockCallRevert(address callee, bytes calldata data, bytes calldata revertData) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

contract MoonwellLiquidatorV3ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH  = 0x4200000000000000000000000000000000000006;
    address constant AERO  = 0x940181a94A35A4569E4529A3CDfB74e38FD98631;

    address constant M_AERO       = 0x73902f619CEB9B31FD8EFecf435CbDf89E369Ba6;
    address constant WRAPPER_AERO = 0x3623c921bfD9d7E9D88E5CBb436B68bE2C2Bc0B7;

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");
    bytes32 constant EV_PAID       = keccak256("MoonwellPaidUnlock(address,address,uint256)");

    MoonwellLiquidatorV3 liq;
    address constant OPERATOR = address(0x0FEE);

    bytes32 constant TX_P1      = 0xc9588d07986b7ab4db35797469306160215284b99f5ba0c54c5b1fd169029e29;
    bytes32 constant TX_P1_NEXT = 0xdada0a32eb999cc29dd152ed96af9555a74937230255ce80790261d3a8dba4f4;
    bytes32 constant TX_P2      = 0x355451100e9a62bffaa0ee1c539efa69ed816b3c606dcea113842b8761f9db8a;
    bytes32 constant TX_D1      = 0xe5e83489f3c18f37f0534a027ab45acda66871befca30a0180bd3a988535a938;
    bytes32 constant TX_D1_META = 0xabf002aae9a40ad6f16831f7db9da397495cc0145d00ccdeba806b50841c98ae;

    address constant USDC         = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant M_WETH       = 0x628ff693426583D9a7FB391E54366292F509D457;
    address constant M_USDC       = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant WRAPPER_WETH = 0x57DA741aD933869cC9EBfb9668288053A0738f3c;
    address constant POOL_WETH_USDC = 0xd0b53D9277642d899DF5C87A3966A349A798F224;
    address constant B_9E91       = 0x9e91E017595082fd37A744C595D661dFeaEfD06e;
    uint256 constant D1_REPAY     = 0x3d76a24;
    uint256 constant D1_FEE       = 0x78c4f12;

    address constant B_FFA4 = 0xFfA4A22Bf68DeaC078236c382E30E7E715B30200;
    address constant B_2D7A = 0x2d7A6b617f11B6755bfd3ab79F1d7CB963Ff9e9c;

    uint256 constant P1_REPAY   = 0x17a1aab006c4c04fa;
    uint256 constant P1_FEE     = 0x1bb4afcd41;          // the winner's liquidatorFee, mAERO
    uint256 constant P2_REPAY   = 0x1090cb0503ab51fb23a7;
    uint256 constant P2_FEE     = 0x13730942abdf8;

    struct Out { bool liquidated; bool paid; uint8 reason; uint256 repaid; uint256 seized; uint256 redeemed; uint256 profit; }

    function _deploy() internal {
        liq = new MoonwellLiquidatorV3(MORPHO, COMPTROLLER, WETH);
        liq.setOperator(OPERATOR, true);
    }

    function _forkTx(bytes32 txHash) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), txHash);
        _deploy();
    }

    function _near(uint256 a, uint256 b) internal pure returns (bool) {
        return a * 1e6 / b >= 999_999 && b * 1e6 / a >= 999_999;
    }

    function _read() internal returns (Out memory o) {
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter != address(liq)) continue;
            if (logs[i].topics[0] == EV_LIQUIDATED) {
                (o.repaid, o.seized, o.redeemed, o.profit) = abi.decode(logs[i].data, (uint256, uint256, uint256, uint256));
                o.liquidated = true;
            } else if (logs[i].topics[0] == EV_SKIPPED) {
                o.reason = abi.decode(logs[i].data, (uint8));
            } else if (logs[i].topics[0] == EV_PAID) {
                o.paid = true;
            }
        }
    }

    function _paid(address borrower, uint256 repay, address wrapper) internal returns (Out memory) {
        MoonwellLiquidatorV3.Leg[] memory none = new MoonwellLiquidatorV3.Leg[](0);   // AERO/AERO: no swap
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidatePaid(M_AERO, M_AERO, borrower, repay, 0, 0, wrapper, none);
        return _read();
    }

    function _clean() internal view {
        require(IERC20View(AERO).balanceOf(address(liq)) == 0, "AERO left on the contract");
        require(IERC20View(M_AERO).balanceOf(address(liq)) == 0, "mAERO left on the contract");
    }

    // ── P1: 18.10 21:09, the miss ────────────────────────────────────────────

    function test_P1_paidUnlockTakesWhatTheWinnerTook() public {
        _forkTx(TX_P1);
        Out memory o = _paid(B_FFA4, P1_REPAY, WRAPPER_AERO);
        require(o.liquidated && o.paid, "P1 not taken by the paid path");
        require(o.repaid == P1_REPAY, "P1 repay clamped");
        require(_near(o.seized, P1_FEE), "P1 seize != the winner's liquidatorFee");
        require(o.profit > 0 && IERC20View(AERO).balanceOf(address(this)) == o.profit, "P1 profit not swept");
        _clean();
        console.log("P1 seized mAERO", o.seized);
        console.log("P1 profit AERO (1e18)", o.profit);
    }

    function test_P1b_v1PathIsHealthyBeforeTheUnlock() public {
        _forkTx(TX_P1);
        MoonwellLiquidatorV3.Leg[] memory none = new MoonwellLiquidatorV3.Leg[](0);
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidate(M_AERO, M_AERO, B_FFA4, P1_REPAY, 0, 0, none);
        Out memory o = _read();
        require(!o.liquidated && o.reason == liq.SKIP_HEALTHY(), "P1b must skip HEALTHY");
    }

    function test_P1c_noWrapperNoPaidBranch() public {
        _forkTx(TX_P1);
        Out memory o = _paid(B_FFA4, P1_REPAY, address(0));
        require(!o.liquidated && o.reason == liq.SKIP_HEALTHY(), "P1c must skip HEALTHY");
    }

    // ── P2: the largest paid event of R5 ($56.6k repaid) ─────────────────────

    function test_P2_largestPaidEvent() public {
        _forkTx(TX_P2);
        Out memory o = _paid(B_2D7A, P2_REPAY, WRAPPER_AERO);
        require(o.liquidated && o.paid, "P2 not taken by the paid path");
        require(o.repaid == P2_REPAY, "P2 repay clamped");
        require(_near(o.seized, P2_FEE), "P2 seize != the winner's liquidatorFee");
        _clean();
        console.log("P2 seized mAERO", o.seized);
        console.log("P2 profit AERO (1e18)", o.profit);
    }

    // ── P3: after someone else's paid unlock → free path ─────────────────────

    function test_P3_afterForeignUnlockTakesFreePath() public {
        _forkTx(TX_P1_NEXT);
        (uint8 reason, uint256 repay,,) = liq.checkLiquidatable(M_AERO, M_AERO, B_FFA4, 0);
        if (reason != 0) {
            // close factor left nothing liquidatable: the round is public — no paid attempt either
            Out memory s = _paid(B_FFA4, 0, WRAPPER_AERO);
            require(!s.liquidated && !s.paid && s.reason == liq.SKIP_HEALTHY(), "P3 must skip HEALTHY, no paid try");
            return;
        }
        Out memory o = _paid(B_FFA4, 0, WRAPPER_AERO);
        require(o.liquidated && !o.paid, "P3 must take the free path");
        require(o.repaid == repay, "P3 size");
        _clean();
        console.log("P3 free repay AERO (1e18)", o.repaid);
        console.log("P3 free profit AERO (1e18)", o.profit);
    }

    // ── P4: the paid unlock fails → PAID_FAILED, flash repaid ────────────────

    function test_P4_paidFailsCleanly() public {
        _forkTx(TX_P1);
        vm.mockCallRevert(WRAPPER_AERO,
            abi.encodeWithSignature("updatePriceEarlyAndLiquidate(address,uint256,address,address)"),
            bytes("ChainlinkOEVWrapper: liquidation failed"));
        Out memory o = _paid(B_FFA4, P1_REPAY, WRAPPER_AERO);
        require(!o.liquidated && !o.paid && o.reason == liq.SKIP_PAID_FAILED(), "P4 must skip PAID_FAILED");
        _clean();
    }

    function test_P4b_noPendingRoundNoPaidTry() public {
        vm.createSelectFork(vm.envString("FORK_URL"), uint256(52784221));
        _deploy();
        Out memory o = _paid(B_FFA4, P1_REPAY, WRAPPER_AERO);
        require(!o.liquidated && !o.paid && o.reason == liq.SKIP_HEALTHY(), "P4b must skip HEALTHY");
    }

    // ── D1: MW-PAID-D — Dual wrapper, paid in the Atlas unlock block ─────────

    function _paidWethUsdc(uint256 repay) internal returns (Out memory) {
        MoonwellLiquidatorV3.Hop[] memory hops = new MoonwellLiquidatorV3.Hop[](1);
        hops[0] = MoonwellLiquidatorV3.Hop(liq.HOP_V3_POOL(), POOL_WETH_USDC, USDC, "");
        MoonwellLiquidatorV3.Leg[] memory legs = new MoonwellLiquidatorV3.Leg[](1);
        legs[0] = MoonwellLiquidatorV3.Leg(0, hops);
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidatePaid(M_USDC, M_WETH, B_9E91, repay, 0, 0, WRAPPER_WETH, legs);
        return _read();
    }

    function test_D1_dualPaidInUnlockBlockTakesWhatTheWinnerTook() public {
        _forkTx(TX_D1);
        Out memory o = _paidWethUsdc(D1_REPAY);
        require(o.liquidated && o.paid, "D1 not taken by the paid path");
        require(o.repaid == D1_REPAY, "D1 repay clamped");
        require(_near(o.seized, D1_FEE), "D1 seize != the winner's liquidatorFee");
        require(IERC20View(WETH).balanceOf(address(liq)) == 0 && IERC20View(M_WETH).balanceOf(address(liq)) == 0,
                "D1 WETH/mWETH left on the contract");
        console.log("D1 seized mWETH", o.seized);
        console.log("D1 profit USDC (1e6)", o.profit);
    }

    function test_D1b_beforeTheUnlockNoPaidTry() public {
        _forkTx(TX_D1_META);
        Out memory o = _paidWethUsdc(D1_REPAY);
        require(!o.liquidated && !o.paid && o.reason == liq.SKIP_HEALTHY(), "D1b must skip HEALTHY");
    }
}
