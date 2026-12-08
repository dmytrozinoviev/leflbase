// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MWV6 fork tests — the night 14→15.11.2026 same-market USDC→USDC liquidation on a dry mUSDC, replayed.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc MoonwellLiquidatorV6ForkTest -vv
 *
 * Competitor tx 0x7650b80d (block 57 580 955, liquidator 0xae3a11a2): borrower 0x86894b45, repay 3 551.399196 USDC,
 * mUSDC cash before $0.0018. It redeemed its own repay back and sold the remaining seized mUSDC (≈$214) in Uniswap V4.
 *
 *  S1  V5 at the end of 57 580 954 → Skipped(NO_CASH) (what kept us out).
 *  S2  V6, same state, repay = close factor → MoonwellLiquidated + MoonwellKept: flash repaid in real USDC, kept mUSDC
 *      worth ≈ the bonus, sitting in the contract; owner withdraws it.
 *  S3  V6 with minProfit above the kept value → ProfitTooLow revert (kept value is what the check counts).
 *  S4  V6 on a market with cash (borrower 0xc3bd6273 USDC→cbBTC side untouched): different-market sizing = V5.
 */

import {MoonwellLiquidatorV5} from "../src/MoonwellLiquidatorV5.sol";
import {MoonwellLiquidatorV6} from "../src/MoonwellLiquidatorV6.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function expectRevert(bytes4) external;
    function prank(address) external;
}

interface IERC20x { function balanceOf(address) external view returns (uint256); }
interface IMTokenX {
    function getCash() external view returns (uint256);
    function exchangeRateStored() external view returns (uint256);
    function balanceOf(address) external view returns (uint256);
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

contract MoonwellLiquidatorV6ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant WETH        = 0x4200000000000000000000000000000000000006;
    address constant USDC        = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant M_USDC      = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant BORROWER    = 0x86894B45fa5543EeD3C57b031cAC574698f358DC;
    uint256 constant BLOCK       = 57580954;          // end of the block before the competitor
    uint256 constant REPAY       = 3551399196;        // competitor's repay (= close factor at that moment)

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");
    bytes32 constant EV_KEPT       = keccak256("MoonwellKept(address,address,uint256,uint256)");

    function _fork() internal {
        vm.createSelectFork(vm.envString("FORK_URL"), BLOCK);
    }

    function _skipReason() internal returns (uint8 reason, bool liquidated, uint256 keptTokens, uint256 keptValue) {
        VmLog[] memory logs = vm.getRecordedLogs();
        reason = 255;
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].topics[0] == EV_SKIPPED) reason = abi.decode(logs[i].data, (uint8));
            if (logs[i].topics[0] == EV_LIQUIDATED) liquidated = true;
            if (logs[i].topics[0] == EV_KEPT) (keptTokens, keptValue) = abi.decode(logs[i].data, (uint256, uint256));
        }
    }

    function test_S1_v5_skips_dry_same_market() public {
        _fork();
        MoonwellLiquidatorV5 v5 = new MoonwellLiquidatorV5(MORPHO, COMPTROLLER, WETH);
        console.log("mUSDC cash (raw)", IMTokenX(M_USDC).getCash());
        vm.recordLogs();
        MoonwellLiquidatorV5.Leg[] memory legs = new MoonwellLiquidatorV5.Leg[](0);
        v5.liquidate(M_USDC, M_USDC, BORROWER, 0, 0, 0, legs);
        (uint8 reason, bool liq,,) = _skipReason();
        require(!liq, "V5 liquidated");
        require(reason == 5, "V5: expected SKIP_NO_CASH");
    }

    function test_S2_v6_liquidates_and_keeps() public {
        _fork();
        MoonwellLiquidatorV6 v6 = new MoonwellLiquidatorV6(MORPHO, COMPTROLLER, WETH);
        MoonwellLiquidatorV6.Leg[] memory legs = new MoonwellLiquidatorV6.Leg[](0);
        uint256 ownerUsdc0 = IERC20x(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g = gasleft();
        v6.liquidate(M_USDC, M_USDC, BORROWER, REPAY, 100e6, 0, legs);     // minProfit $100 (kept value counts)
        g -= gasleft();
        (uint8 reason, bool liq, uint256 kt, uint256 kv) = _skipReason();
        require(liq, "V6 did not liquidate");
        require(reason == 255, "V6 skipped");
        uint256 held = IMTokenX(M_USDC).balanceOf(address(v6));
        console.log("gas", g);
        console.log("kept mUSDC tokens", kt);
        console.log("kept value USDC (6 dec)", kv);
        console.log("owner USDC delta", IERC20x(USDC).balanceOf(address(this)) - ownerUsdc0);
        console.log("contract USDC", IERC20x(USDC).balanceOf(address(v6)));
        require(held == kt && kt > 0, "kept tokens not in the contract");
        require(kv > 150e6 && kv < 400e6, "kept value off (expected ~$214-$290)");
        // owner takes the mUSDC out
        v6.withdraw(M_USDC, 0);
        require(IMTokenX(M_USDC).balanceOf(address(this)) == kt, "withdraw of kept mTokens failed");
    }

    function test_S3_v6_profit_check_counts_kept() public {
        _fork();
        MoonwellLiquidatorV6 v6 = new MoonwellLiquidatorV6(MORPHO, COMPTROLLER, WETH);
        MoonwellLiquidatorV6.Leg[] memory legs = new MoonwellLiquidatorV6.Leg[](0);
        try v6.liquidate(M_USDC, M_USDC, BORROWER, REPAY, 1000e6, 0, legs) {   // $1000 > kept ≈ $238
            revert("expected ProfitTooLow");
        } catch (bytes memory err) {
            require(bytes4(err) == MoonwellLiquidatorV6.ProfitTooLow.selector, "wrong revert");
        }
    }

    function test_S4_v6_checkLiquidatable_same_market_not_clamped() public {
        _fork();
        MoonwellLiquidatorV6 v6 = new MoonwellLiquidatorV6(MORPHO, COMPTROLLER, WETH);
        (uint8 reason, uint256 repay,, uint256 redeemAmt) = v6.checkLiquidatable(M_USDC, M_USDC, BORROWER, 0);
        console.log("v6 size repay", repay);
        console.log("v6 size redeem", redeemAmt);
        require(reason == 0 && repay >= REPAY && redeemAmt > repay, "V6 sizing");
    }

    // receive withdraw()
    function onERC721Received(address, address, uint256, bytes calldata) external pure returns (bytes4) {
        return this.onERC721Received.selector;
    }
}
