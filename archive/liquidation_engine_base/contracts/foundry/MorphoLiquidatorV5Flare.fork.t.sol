// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * F10 (11.10.2026) — MorphoLiquidatorV5 on Flare: three real Morpho liquidations replayed at the
 * winner's own tx (fork = state right before it, the FTSO fast update of the same block applied).
 *
 *   FORK_URL=https://rpc.ankr.com/flare forge test --isolate --mc Flare -vv
 *
 * (Ankr is the only public Flare node with archive state; flare-api/drpc/au.cc are pruned.)
 *
 *   A  0xf231d359… blk 71377414 idx 6  USD₮0/FXRP  LLTV .77  Δ0  seized 23 083.925709 FXRP, repaid 32 478.809606 USD₮0
 *      winner 0x11e8c4e6: flash-swap on Enosys V3 FXRP/USD₮0 0.3% 0x686f53f0, kept 1 484.652320 FXRP
 *   B  0xc4e371e0… blk 70774508 idx 2  FXRP/stXRP   LLTV .625 Δ0  seized 10 297.311790 stXRP, repaid 9 139.521665 FXRP
 *      winner 0x415da9a9: all stXRP → Enosys V3 stXRP/FXRP 0.05% 0xa4ce7daf, kept 1 147.678387 FXRP
 *   C  0xb1e706ad… blk 66830466 idx 1  USD₮0/stXRP  LLTV .625 Δ1  seized 3 488.287618 stXRP, repaid 3 162.014608 USD₮0
 *      winner 0xd4cedb49: stXRP → FXRP (Enosys) → USD₮0 through Algebra pools 0x927485d8 / via WFLR
 *
 * Pools: Enosys DEX V3 (factory 0x17aa157a) = UniV3 fork, callback enosysdexV3SwapCallback;
 *        Algebra Integral (factory 0x805488da) = same swap selector, algebraSwapCallback.
 */

import {MorphoLiquidatorV5, MarketParams} from "../src/MorphoLiquidatorV5.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function prank(address) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
    function expectRevert() external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

interface IMorphoView {
    function position(bytes32 id, address user) external view returns (uint256, uint128, uint128);
}

contract MorphoLiquidatorV5FlareForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xF4346F5132e810f80a28487a79c7559d9797E8B0;
    address constant USDT0  = 0xe7cd86e13AC4309349F30B3435a9d337750fC82D;
    address constant FXRP   = 0xAd552A648C74D49E10027AB8a618A3ad4901c5bE;
    address constant STXRP  = 0x4C18Ff3C89632c3Dd62E796c0aFA5c07c4c1B2b3;
    address constant IRM    = 0xE5B5627C5973AfAE1928a6b8e5c1D6AABFEC8a7a;

    // Enosys DEX V3 (UniV3 fork) and Algebra Integral pools
    address constant P_FXRP_USDT0_ENO30  = 0x686f53F0950Ef193C887527eC027E6A574A4DbE1; // Enosys 0.30%
    address constant P_STXRP_FXRP_ENO05  = 0xa4cE7dAfC6fB5acEEDd0070620b72aB8f09b0770; // Enosys 0.05%
    address constant P_FXRP_USDT0_ALG    = 0x927485d88a66253c63Af9163dca5f21c25A57393; // Algebra Integral

    MorphoLiquidatorV5 liq;
    address constant OPERATOR = address(0x0FEE);

    // ── market A: USD₮0 / FXRP ──
    bytes32 constant TX_A = 0xf231d359dd97df389782525e6ec9a4dff70510d60e84c5c344602a8203443ffc;
    uint256 constant BLK_A = 71377414;
    bytes32 constant ID_A = 0x2f31ab3fc12d6d10d1de9e5c74053126f03ac1f80a2e6d69d36a411fef7d942f;
    address constant BORROWER_A = 0x7d999E1f695afc6f4ACc54022F80D838C8c5076A;
    uint256 constant SEIZED_A = 23_083_925_709;
    uint256 constant REPAID_A = 32_478_809_606;
    uint256 constant WINNER_KEPT_FXRP_A = 1_484_652_320;

    // ── market B: FXRP / stXRP ──
    bytes32 constant TX_B = 0xc4e371e0d39615d9b4f5c0f33a0c02c03dd3eeba5abd29d9b57212274ab2de5d;
    bytes32 constant ID_B = 0x6b8a18ea4606d1acf814d6038cbbc80e828c165a436b988abe60f2e25a73386e;
    address constant BORROWER_B = 0x426492b41b572BA6c09418170DC43067dDa941eb;
    uint256 constant SEIZED_B = 10_297_311_790;
    uint256 constant REPAID_B = 9_139_521_665;
    uint256 constant WINNER_KEPT_FXRP_B = 1_147_678_387;

    // ── market C: USD₮0 / stXRP ──
    bytes32 constant TX_C = 0xb1e706adf09c0aadc906df1c0f6e87e765dba6c267a7d5be119e623c85cea5ec;
    bytes32 constant ID_C = 0x1f02ffda2cd240629b81d4d2547ef53f5e28231a997d643ec3db96d06b0172ef;
    address constant BORROWER_C = 0x5fF244Ac70830273D14A2a665b798214376f044F;
    uint256 constant SEIZED_C = 3_488_287_618;
    uint256 constant REPAID_C = 3_162_014_608;

    function _mpA() internal pure returns (MarketParams memory) {
        return MarketParams(USDT0, FXRP, 0x183fe314130c9d4C1dcdC9695DAe6C92d913d29A, IRM, 0.77e18);
    }
    function _mpB() internal pure returns (MarketParams memory) {
        return MarketParams(FXRP, STXRP, 0x9643f47040F747dCE1b48979f87644F72DD48843, IRM, 0.625e18);
    }
    function _mpC() internal pure returns (MarketParams memory) {
        return MarketParams(USDT0, STXRP, 0x82f9CFe4F07F7668bf74a882D3920d8f3d5A82d9, IRM, 0.625e18);
    }

    // ── helpers ──────────────────────────────────────────────────────────────

    function _forkAt(bytes32 txHash) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), txHash);
        _deploy();
    }

    function _deploy() internal {
        liq = new MorphoLiquidatorV5(MORPHO);
        liq.setOperator(OPERATOR, true);
    }

    function _hop(address pool, address tokenOut) internal pure returns (MorphoLiquidatorV5.Hop memory) {
        return MorphoLiquidatorV5.Hop(0, pool, tokenOut, "");
    }

    function _leg1(address pool, address out) internal pure returns (MorphoLiquidatorV5.Leg[] memory legs) {
        legs = new MorphoLiquidatorV5.Leg[](1);
        legs[0].hops = new MorphoLiquidatorV5.Hop[](1);
        legs[0].hops[0] = _hop(pool, out);
    }

    function _leg2(address p1, address mid, address p2, address out) internal pure returns (MorphoLiquidatorV5.Leg[] memory legs) {
        legs = new MorphoLiquidatorV5.Leg[](1);
        legs[0].hops = new MorphoLiquidatorV5.Hop[](2);
        legs[0].hops[0] = _hop(p1, mid);
        legs[0].hops[1] = _hop(p2, out);
    }

    function _skipReason() internal returns (bool found, uint8 reason) {
        VmLog[] memory logs = vm.getRecordedLogs();
        bytes32 sig = keccak256("MorphoSkipped(address,bytes32,uint8)");
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].emitter == address(liq) && logs[i].topics[0] == sig) {
                return (true, abi.decode(logs[i].data, (uint8)));
            }
        }
    }

    /// Shoot and return (profit to owner in the loan token, execution gas).
    function _shoot(MarketParams memory mp, address borrower, uint256 seized, MorphoLiquidatorV5.Leg[] memory legs)
        internal returns (uint256 profit, uint256 g)
    {
        address ownerAddr = liq.owner();
        uint256 before = IERC20View(mp.loanToken).balanceOf(ownerAddr);
        vm.recordLogs();
        vm.prank(OPERATOR);
        g = gasleft();
        liq.liquidate(mp, borrower, seized, 0, 1, 0, legs);
        g -= gasleft();
        (bool skipped,) = _skipReason();
        require(!skipped, "shot skipped by precheck");
        profit = IERC20View(mp.loanToken).balanceOf(ownerAddr) - before;
        require(IERC20View(mp.collateralToken).balanceOf(address(liq)) == 0, "collateral left on contract");
        require(IERC20View(mp.loanToken).balanceOf(address(liq)) == 0, "loan token left on contract");
    }

    // ── B: same pool, same state → exactly the winner's profit (strongest check) ──

    function test_B_stxrp_enosys05_equalsWinner() public {
        _forkAt(TX_B);
        require(liq.checkLiquidatable(_mpB(), BORROWER_B, SEIZED_B, 0) == 0, "precheck must say OK at the winner's slot");
        (uint256 profit, uint256 g) = _shoot(_mpB(), BORROWER_B, SEIZED_B, _leg1(P_STXRP_FXRP_ENO05, FXRP));
        console.log("B stXRP->FXRP Enosys 0.05%: gas, execution only", g);
        console.log("B profit FXRP (6 dec)", profit);
        console.log("B winner kept FXRP (6 dec)", WINNER_KEPT_FXRP_B);
        require(profit == WINNER_KEPT_FXRP_B, "same pool, same state -> same FXRP as the winner");
    }

    function test_B_lostRace_returnsCheaply() public {
        _forkAt(TX_B);
        _shoot(_mpB(), BORROWER_B, SEIZED_B, _leg1(P_STXRP_FXRP_ENO05, FXRP));
        // the same shot again = our tx landing behind the winner
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mpB(), BORROWER_B, SEIZED_B, 0, 1, 0, _leg1(P_STXRP_FXRP_ENO05, FXRP));
        g -= gasleft();
        (bool found, uint8 reason) = _skipReason();
        require(found && reason != 0, "expected MorphoSkipped");
        console.log("B lost race: skip reason", reason);
        console.log("B lost race: skip gas, execution only", g);
    }

    // ── A: the biggest event, FXRP → USD₮0 on Enosys 0.3% ────────────────────

    function test_A_fxrp_enosys30() public {
        _forkAt(TX_A);
        require(liq.checkLiquidatable(_mpA(), BORROWER_A, SEIZED_A, 0) == 0, "precheck must say OK at the winner's slot");
        (uint256 profit, uint256 g) = _shoot(_mpA(), BORROWER_A, SEIZED_A, _leg1(P_FXRP_USDT0_ENO30, USDT0));
        console.log("A FXRP->USDT0 Enosys 0.3%: gas, execution only", g);
        console.log("A profit USDT0 (6 dec)", profit);
        console.log("A winner kept FXRP (6 dec)", WINNER_KEPT_FXRP_A);
        require(profit > 0, "A must be profitable");
    }

    function test_A_fxrp_algebra() public {
        _forkAt(TX_A);
        (uint256 profit, uint256 g) = _shoot(_mpA(), BORROWER_A, SEIZED_A, _leg1(P_FXRP_USDT0_ALG, USDT0));
        console.log("A FXRP->USDT0 Algebra: gas, execution only", g);
        console.log("A profit USDT0 (6 dec)", profit);
    }

    /// Δ0 event: at the end of block N−1 the FTSO price of N is not there yet → cheap skip.
    function test_A_earlyLanding_returnsCheaply() public {
        vm.createSelectFork(vm.envString("FORK_URL"), BLK_A - 1);
        _deploy();
        require(liq.checkLiquidatable(_mpA(), BORROWER_A, SEIZED_A, 0) == 1, "precheck must say HEALTHY at N-1");
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g = gasleft();
        liq.liquidate(_mpA(), BORROWER_A, SEIZED_A, 0, 1, 0, _leg1(P_FXRP_USDT0_ENO30, USDT0));
        g -= gasleft();
        (bool found, uint8 reason) = _skipReason();
        require(found && reason == 1, "expected MorphoSkipped(HEALTHY)");
        (, uint128 bs,) = IMorphoView(MORPHO).position(ID_A, BORROWER_A);
        require(bs > 0, "position must be untouched");
        console.log("A early landing (N-1): skip gas, execution only", g);
    }

    // ── C: two hops, Enosys stXRP→FXRP then FXRP→USD₮0 (Enosys / Algebra) ─────

    function test_C_stxrp_twoHops_enosys() public {
        _forkAt(TX_C);
        require(liq.checkLiquidatable(_mpC(), BORROWER_C, SEIZED_C, 0) == 0, "precheck must say OK");
        (uint256 profit, uint256 g) = _shoot(_mpC(), BORROWER_C, SEIZED_C,
            _leg2(P_STXRP_FXRP_ENO05, FXRP, P_FXRP_USDT0_ENO30, USDT0));
        console.log("C stXRP->FXRP->USDT0 Enosys/Enosys: gas, execution only", g);
        console.log("C profit USDT0 (6 dec)", profit);
        console.log("C repaid USDT0 (6 dec)", REPAID_C);
    }

    function test_C_stxrp_twoHops_algebra() public {
        _forkAt(TX_C);
        (uint256 profit, uint256 g) = _shoot(_mpC(), BORROWER_C, SEIZED_C,
            _leg2(P_STXRP_FXRP_ENO05, FXRP, P_FXRP_USDT0_ALG, USDT0));
        console.log("C stXRP->FXRP->USDT0 Enosys/Algebra: gas, execution only", g);
        console.log("C profit USDT0 (6 dec)", profit);
    }

    // ── guards ───────────────────────────────────────────────────────────────

    function test_profitGuard_reverts() public {
        _forkAt(TX_B);
        vm.prank(OPERATOR);
        vm.expectRevert();   // ProfitTooLow bubbles up through Morpho
        liq.liquidate(_mpB(), BORROWER_B, SEIZED_B, 0, WINNER_KEPT_FXRP_B + 1, 0, _leg1(P_STXRP_FXRP_ENO05, FXRP));
    }

    function test_enosysCallback_fromStranger_reverts() public {
        _forkAt(TX_B);
        vm.prank(P_STXRP_FXRP_ENO05);   // a real pool, outside our own swap
        vm.expectRevert();
        liq.enosysdexV3SwapCallback(1, 0, abi.encode(FXRP));
    }

    function test_algebraCallback_fromStranger_reverts() public {
        _forkAt(TX_B);
        vm.prank(P_FXRP_USDT0_ALG);
        vm.expectRevert();
        liq.algebraSwapCallback(1, 0, abi.encode(USDT0));
    }
}
