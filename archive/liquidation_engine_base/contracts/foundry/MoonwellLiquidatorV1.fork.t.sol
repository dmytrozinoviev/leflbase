// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * L1 fork tests (MW-L, docs/2026-10_MOONWELL/2026-10-12_MW0_MOONWELL_PLAN.md §5.0) — every case is a
 * real past Moonwell event replayed against its actual winner (rule M3).
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate --mc MoonwellLiquidatorV1ForkTest -vv
 *
 * Each E-test forks at the winner's tx (createSelectFork(url, txHash): the txs before it in block N
 * are replayed) — the exact state the winner saw. "N−1 + warp to ts(N)" is not enough: on the Dual
 * (SVR) wrappers (WETH, cbBTC since 28.08, cbXRP) the price is applied by the Atlas unlock tx inside
 * block N, before the winner (E3 failed HEALTHY that way, 13.10).
 *
 *  E1  OCR2 wrapper, +10 s: borrower 0x672b7600, debt cbBTC, collateral USDC, block 50 256 392 — the
 *      $4 488 event (0x8acf7afc, idx 252, repaid 0.87892701 cbBTC, seizeTokens 325 366.67113235 mUSDC).
 *      At ts(N−1) the wrapper still serves the old round → Skipped(HEALTHY) (= a shot one block early);
 *      at ts(N) the round is public (ts ≥ updatedAt + 10) → liquidated.
 *  E2  interest class: same borrower, block 51 018 339, $1 315 (0xf00003bf, idx 75, repaid 0.24816461 cbBTC).
 *  E3  mWETH collateral: borrower 0x9e91e017, debt USDC, block 52 000 969 (0x41ecc061, idx 246,
 *      repaid 128.445855 USDC) — redeem pays raw ETH via WethUnwrapper → receive() + WETH.deposit.
 *  E4  same asset: borrower 0x6a75f63d, WETH/WETH, block 52 031 556 (0xfa35cf1a) — no legs, no swap.
 *  S1  no cash: 0x2d7a6b61 (debt AERO, collateral USDC, HF 0.841 in R4) at the R4 snapshot block
 *      52 523 399 — mUSDC cash 0 → Skipped(NO_CASH) before any flash.
 */

import {MoonwellLiquidatorV1} from "../src/MoonwellLiquidatorV1.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function warp(uint256) external;
    function roll(uint256) external;
    function prank(address) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function expectRevert(bytes4) external;
    function expectRevert() external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

interface IMTokenView {
    function borrowBalanceStored(address) external view returns (uint256);
    function getCash() external view returns (uint256);
}

contract MoonwellLiquidatorV1ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH  = 0x4200000000000000000000000000000000000006;
    address constant USDC  = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;

    address constant M_USDC  = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant M_WETH  = 0x628ff693426583D9a7FB391E54366292F509D457;
    address constant M_CBBTC = 0xF877ACaFA28c19b96727966690b2f44d35aD5976;
    address constant M_AERO  = 0x73902f619CEB9B31FD8EFecf435CbDf89E369Ba6;

    address constant P_CBBTC_USDC_SS3  = 0x160D7E9d948B16c163332a277b393c288408eb12; // SlipStream new factory, ts50
    address constant P_WETH_USDC_UNI05 = 0xd0b53D9277642d899DF5C87A3966A349A798F224; // Uniswap V3 0.05%

    uint256 constant GENESIS_TS = 1686789347;
    uint256 constant SEIZE_SHARE = 0.03e18;   // protocolSeizeShareMantissa, all markets (MW0 §2.1)

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");

    MoonwellLiquidatorV1 liq;
    address constant OPERATOR = address(0x0FEE);

    // ── helpers ──────────────────────────────────────────────────────────────

    function _fork(uint256 n) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), n - 1);
        liq = new MoonwellLiquidatorV1(MORPHO, COMPTROLLER, WETH);
        liq.setOperator(OPERATOR, true);
    }

    function _toBlock(uint256 n) internal {
        vm.roll(n);
        vm.warp(GENESIS_TS + 2 * n);
    }

    /// State right before the winner's tx, in its block.
    function _forkTx(bytes32 txHash) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), txHash);
        liq = new MoonwellLiquidatorV1(MORPHO, COMPTROLLER, WETH);
        liq.setOperator(OPERATOR, true);
    }

    function _near(uint256 a, uint256 b) internal pure returns (bool) {
        return a * 1e6 / b >= 999_999 && b * 1e6 / a >= 999_999;
    }

    bytes32 constant TX_E1 = 0x3d55c99162c139d3dc0c6a3b11f2df523581cc100e09716904ae8ebcec36d75e;
    bytes32 constant TX_E2 = 0x1a319e76f3d254c1f1565e01e077a407bfc0a50ac2236371bda1410cea751ce1;
    bytes32 constant TX_E3 = 0x122f75b9d8b303329829d4ba58f2688308bc71a9e2cdfdffcbfe1404e9216f11;
    bytes32 constant TX_E4 = 0xfbbe23fe3083c1c8ae578eee89309fe198c4d93d84dc24f80adad79a57bd9325;

    function _oneHop(address pool, address tokenOut) internal pure returns (MoonwellLiquidatorV1.Leg[] memory legs) {
        legs = new MoonwellLiquidatorV1.Leg[](1);
        legs[0].hops = new MoonwellLiquidatorV1.Hop[](1);
        legs[0].hops[0] = MoonwellLiquidatorV1.Hop(0, pool, tokenOut, "");
    }

    function _shoot(address mLoan, address mColl, address borrower, uint256 repay, MoonwellLiquidatorV1.Leg[] memory legs)
        internal returns (bool liquidated, uint8 reason, uint256 repaid, uint256 seized, uint256 redeemed, uint256 profit)
    {
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidate(mLoan, mColl, borrower, repay, 0, 0, legs);
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter != address(liq)) continue;
            if (logs[i].topics[0] == EV_LIQUIDATED) {
                (repaid, seized, redeemed, profit) = abi.decode(logs[i].data, (uint256, uint256, uint256, uint256));
                liquidated = true;
            } else if (logs[i].topics[0] == EV_SKIPPED) {
                reason = abi.decode(logs[i].data, (uint8));
            }
        }
    }

    function _ours(uint256 seizeTokens) internal pure returns (uint256) {
        return seizeTokens - seizeTokens * SEIZE_SHARE / 1e18;
    }

    // ── E1: OCR2 wrapper +10 s, $4 488 ───────────────────────────────────────

    address constant B_672B = 0x672B76004381287fff07ef05D22Fee4433DD20EB;

    function test_E1_earlyBlockSkipsHealthy() public {
        _fork(50256392);
        // still at ts(N−1): the wrapper serves the previous round
        (bool done, uint8 reason,,,,) = _shoot(M_CBBTC, M_USDC, B_672B, 87892701, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
        require(!done && reason == liq.SKIP_HEALTHY(), "N-1 must skip HEALTHY");
    }

    function test_E1_ocr2WrapperWinnerSize() public {
        _forkTx(TX_E1);
        (bool done,, uint256 repaid, uint256 seized, uint256 redeemed, uint256 profit) =
            _shoot(M_CBBTC, M_USDC, B_672B, 87892701, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
        require(done, "E1 not liquidated");
        require(repaid == 87892701, "E1 repay clamped");
        // the winner's seizeTokens 325 366.67113235 mUSDC; ours = after the 3% protocol share
        uint256 want = _ours(325366671713235);
        require(_near(seized, want), "E1 seize != winner");
        require(profit > 0 && IERC20View(CBBTC).balanceOf(address(this)) == profit, "E1 profit not swept");
        console.log("E1 seized mUSDC (1e8)", seized);
        console.log("E1 redeemed USDC (1e6)", redeemed);
        console.log("E1 profit cbBTC (1e8)", profit);
    }

    function test_E1_maxSizeClampsToCloseFactor() public {
        _forkTx(TX_E1);
        (uint8 reason, uint256 repay,,) = liq.checkLiquidatable(M_CBBTC, M_USDC, B_672B, 0);
        require(reason == 0, "E1 max not OK");
        uint256 bb = IMTokenView(M_CBBTC).borrowBalanceStored(B_672B);   // accrued by checkLiquidatable
        require(repay > 0 && repay <= bb / 2, "close factor 0.5");
        (bool done,, uint256 repaid,,, uint256 profit) =
            _shoot(M_CBBTC, M_USDC, B_672B, type(uint256).max - 1, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
        require(done && repaid == repay, "E1 max shot");
        console.log("E1 max repay cbBTC (1e8)", repaid);
        console.log("E1 max profit cbBTC (1e8)", profit);
    }

    // ── E2: interest class, $1 315 ────────────────────────────────────────────

    function test_E2_interestClass() public {
        _forkTx(TX_E2);
        (bool done,, uint256 repaid, uint256 seized,, uint256 profit) =
            _shoot(M_CBBTC, M_USDC, B_672B, 24816461, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
        require(done && repaid == 24816461, "E2 not liquidated");
        uint256 want = _ours(90797623601354);
        require(_near(seized, want), "E2 seize != winner");
        console.log("E2 profit cbBTC (1e8)", profit);
    }

    // ── E3: mWETH collateral (raw ETH out of redeem) ──────────────────────────

    function test_E3_mWethCollateral() public {
        _forkTx(TX_E3);
        (bool done,, uint256 repaid, uint256 seized, uint256 redeemed, uint256 profit) =
            _shoot(M_USDC, M_WETH, 0x9e91E017595082fd37A744C595D661dFeaEfD06e, 128445855, _oneHop(P_WETH_USDC_UNI05, USDC));
        require(done && repaid == 128445855 && redeemed > 0 && profit > 0, "E3 not liquidated");
        require(_near(seized, _ours(253377401)), "E3 seize != winner");
        require(address(liq).balance == 0 && IERC20View(WETH).balanceOf(address(liq)) == 0, "E3 dust left");
        console.log("E3 redeemed WETH (1e18)", redeemed);
        console.log("E3 profit USDC (1e6)", profit);
    }

    // ── E4: same asset, no legs ───────────────────────────────────────────────

    function test_E4_sameAssetNoSwap() public {
        _forkTx(TX_E4);
        MoonwellLiquidatorV1.Leg[] memory none = new MoonwellLiquidatorV1.Leg[](0);
        (bool done,, uint256 repaid, uint256 seized,, uint256 profit) =
            _shoot(M_WETH, M_WETH, 0x6A75f63DA7C2BC77871E0558511725A5F30a6D6a, 909091291703634, none);
        require(done && repaid == 909091291703634 && profit > 0, "E4 not liquidated");
        require(_near(seized, _ours(4806383)), "E4 seize != winner");
        console.log("E4 profit WETH (1e18)", profit);
    }

    // ── S1: collateral market without cash ────────────────────────────────────

    function test_S1_noCashSkips() public {
        _fork(52523400);   // fork = 52 523 399, the R4 snapshot
        require(IMTokenView(M_USDC).getCash() == 0, "mUSDC cash expected 0 at R4");
        (bool done, uint8 reason,,,,) =
            _shoot(M_AERO, M_USDC, 0x2d7A6b617f11B6755bfd3ab79F1d7CB963Ff9e9c, 0, new MoonwellLiquidatorV1.Leg[](0));
        require(!done && reason == liq.SKIP_NO_CASH(), "S1 must skip NO_CASH");
    }

    // ── guards ────────────────────────────────────────────────────────────────

    function test_G_expiredAndNotOperator() public {
        _forkTx(TX_E1);
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidate(M_CBBTC, M_USDC, B_672B, 87892701, 0, block.timestamp - 1, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
        VmLog[] memory logs = vm.getRecordedLogs();
        require(logs.length == 1 && abi.decode(logs[0].data, (uint8)) == liq.SKIP_EXPIRED(), "expired");

        vm.expectRevert(MoonwellLiquidatorV1.NotOperator.selector);
        vm.prank(address(0xBAD));
        liq.liquidate(M_CBBTC, M_USDC, B_672B, 87892701, 0, 0, _oneHop(P_CBBTC_USDC_SS3, CBBTC));

        vm.expectRevert(MoonwellLiquidatorV1.BadCallback.selector);
        vm.prank(MORPHO);
        liq.onMorphoFlashLoan(1, "");
    }

    function test_G_minProfitReverts() public {
        _forkTx(TX_E1);
        vm.expectRevert();   // ProfitTooLow(got, need) — args depend on the pool
        vm.prank(OPERATOR);
        liq.liquidate(M_CBBTC, M_USDC, B_672B, 87892701, 1e8, 0, _oneHop(P_CBBTC_USDC_SS3, CBBTC));
    }
}
