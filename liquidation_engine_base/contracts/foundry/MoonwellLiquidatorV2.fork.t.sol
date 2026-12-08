// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MW-GOV fork tests (docs/2026-10_MOONWELL/2026-10-17_MW_GOV.md) — the real 17.10 event: block 52 735 935, tx #1
 * 0xb709ba45 executed the queued Moonwell proposal (5× _setCollateralFactor, mVIRTUAL 0.65 → 0.55) and liquidated
 * 0x6bfaad45 (repay 713.023563 USDC) and 0x5c07c82b (304.286131 USDC), VIRTUAL collateral, in the same tx.
 *
 *   FORK_URL=<archive Base RPC> forge test --isolate --mc MoonwellLiquidatorV2ForkTest -vv
 *
 *  G1  at the winner's tx (state after the L1 deposit): executeAndLiquidate(VAA) executes and takes both;
 *  G2  someone executed first (the winner's own call): ours → GovernanceExecuted(false), still takes both (backrun);
 *  G3  one block early (ts(N−1) < queueTime + 1 day): execution fails, both shots Skipped(HEALTHY) — no revert;
 *  G4  simulateAfterProposal = the eth_call twin: OK + size with the VAA, HEALTHY without it;
 *  G5  a failing shot (route ending in the wrong token) → ShotFailed, the other shot still liquidates;
 *  G6  guards: liquidateShot only from self, operators only, deadline;
 *  V1  liquidate() unchanged: the V1 E1 event ($4 488 cbBTC/USDC) on V2.
 */

import {MoonwellLiquidatorV2} from "../src/MoonwellLiquidatorV2.sol";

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
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

interface IERC20View { function balanceOf(address) external view returns (uint256); }

interface IGov { function executeProposal(bytes memory VAA) external; }

contract MoonwellLiquidatorV2ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO      = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant COMPTROLLER = 0xfBb21d0380beE3312B33c4353c8936a0F13EF26C;
    address constant GOVERNOR    = 0x8b621804a7637b781e2BbD58e256a591F2dF7d51;
    address constant WETH    = 0x4200000000000000000000000000000000000006;
    address constant USDC    = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant VIRTUAL = 0x0b3e328455c4059EEb9e3f84b5543F74E24e7E1b;
    address constant CBBTC   = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;

    address constant M_USDC    = 0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22;
    address constant M_VIRTUAL = 0xdE8Df9d942D78edE3Ca06e60712582F79CFfFC64;
    address constant M_CBBTC   = 0xF877ACaFA28c19b96727966690b2f44d35aD5976;

    address constant P_VIRTUAL_WETH_UNI01 = 0x3f0296BF652e19bca772EC3dF08b32732F93014A; // Uniswap V3 0.01%
    address constant P_WETH_USDC_UNI05    = 0xd0b53D9277642d899DF5C87A3966A349A798F224; // Uniswap V3 0.05%
    address constant P_CBBTC_USDC_SS3     = 0x160D7E9d948B16c163332a277b393c288408eb12;

    address constant B_6BFA = 0x6BFAAD45DfaCb6336891e720E9E8259E511dEdCC;
    address constant B_5C07 = 0x5c07c82bC7e836C3620B62eFb56F131DA1a70Aa4;
    uint256 constant REPAY_6BFA = 713023563;
    uint256 constant REPAY_5C07 = 304286131;

    bytes32 constant TX_GOV = 0xb709ba451b0ea18cdb72292a8fc8ba611be0fbd9afe36859dc0e9f9dd585f479;
    bytes32 constant TX_E1  = 0x3d55c99162c139d3dc0c6a3b11f2df523581cc100e09716904ae8ebcec36d75e;
    uint256 constant N_GOV  = 52735935;
    uint256 constant GENESIS_TS = 1686789347;

    bytes32 constant EV_LIQUIDATED = keccak256("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)");
    bytes32 constant EV_SKIPPED    = keccak256("MoonwellSkipped(address,address,address,uint8)");
    bytes32 constant EV_GOV        = keccak256("GovernanceExecuted(bytes32,bool)");
    bytes32 constant EV_FAILED     = keccak256("ShotFailed(address,address,address,bytes)");

    // The signed VAA (guardian set 7, 13 signatures) from the queueProposal tx 0xff2f37d2 (block 52 692 735).
    bytes constant VAA = hex"01000000070d00d1c10ec7bb01df0e6f81cfa366677c92f0dc1478bf439f60d56a14a79c4c79954c5f6f782502697878f458027db412ec6c3629a8d6e9b263a11a2defb5ca1c9a0103b76ddbe8aab144d5338d9e8c08696dbe02a821a432e59ed8b30bd8d68ba29adb17d2988bac609cf8cabdfdde82229f413d539a829011a53adaee265ba7a20db80104492a1b04611905f60399c3dd5cf0b3de5a2126c7b6284c368fb16c99f0028019097148924bc187820c597f8ae0a1c896c0f2452dbc3aa1d8dc22832fb417f90d000685dbd51ab9a41da4e8af4f155edbd20efa7ea8aef90eb9202f47469e30acea1341f0c6dcafde8e41369cbd81eb604be6e9d42be76ac681c49f5c768da23e55240107492e5839fe457065b636c4c9085298f98bb2a701ccca6cf5784e0813bff58c1244954cd9a5b07e2606d49125b2036e674ca43870bca321bcb3a7b3373fd7f8fe00085e653cf90e49767fa9595b39258d0a664f47fb58bdfbd6105f621a38167caf6a338238f73bd55a720f4f877c3c728d6ee243f5aefb8b38cf8a196fcb1560178c0009f7de16a878cebe60f85b3cceb97c21fdaf303e99373d26ff58cfc416e9f7cc7c390b7f06dfacdee8ed57730ac8b59902fde223ac99cffd1ab84df7c46636c9da010ac17a3ab0dae15bb5a3cb9889c7a6ca813e9e8c773d4d83f368630a633e7b68076a4af637846a163adc96f53b174458fbfaa2f899df9339a188dff55c1dda787b000c70ca7b7873e156ea612572794e4515d85291ad705facbcd44272cd98728f519a76a6d2639b4af7add6474b2980f28e1630a9ca2009824ef273971211258987a0000dbc48b03e5d767f3bfe638e80d2aed5d91bd455d1d0dc91d32be8ad7734528201603c730f532b0e7d7b5f5baa7a7c0e737b188f8258db526295bfd0d00709b676000f380f6c3a145cf01b63292f4b27ed122021fa3873f07ae33d8c8d6305952cc350705a0d7149b6bdd6102485add9516610f183dc3df05dc07fa1e57bff1dbcd8610010bbdfb7fdf1edf53c40cb678ebcb09d4e9ef0a18db42c75806d5d9d02032ba9e62c41cf3cc0d3511e71058b1d698e0d356b06f90f12ecb95a23bdd9bc36f73a5f011230e37932745cff2c3518f2631149c71749a5dd66f8226f06803c276512a80d1914cb48c8e7f9987ee8470f71176cd7105e264d1b4f9520a25196378d8619366e016ad266430000000000020000000000000000000000008769b70ac7c93af0e75de0d69877709b66d758380000000000000058010000000000000000000000008b621804a7637b781e2bbd58e256a591f2df7d510000000000000000000000000000000000000000000000000000000000000080000000000000000000000000000000000000000000000000000000000000018000000000000000000000000000000000000000000000000000000000000002800000000000000000000000000000000000000000000000000000000000000007000000000000000000000000fbb21d0380bee3312b33c4353c8936a0f13ef26c000000000000000000000000fbb21d0380bee3312b33c4353c8936a0f13ef26c000000000000000000000000fbb21d0380bee3312b33c4353c8936a0f13ef26c000000000000000000000000fbb21d0380bee3312b33c4353c8936a0f13ef26c000000000000000000000000f877acafa28c19b96727966690b2f44d35ad5976000000000000000000000000f877acafa28c19b96727966690b2f44d35ad5976000000000000000000000000fbb21d0380bee3312b33c4353c8936a0f13ef26c00000000000000000000000000000000000000000000000000000000000000070000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000700000000000000000000000000000000000000000000000000000000000000e0000000000000000000000000000000000000000000000000000000000000016000000000000000000000000000000000000000000000000000000000000001e0000000000000000000000000000000000000000000000000000000000000026000000000000000000000000000000000000000000000000000000000000002e0000000000000000000000000000000000000000000000000000000000000034000000000000000000000000000000000000000000000000000000000000003a00000000000000000000000000000000000000000000000000000000000000044e4028eee000000000000000000000000dc7810b47eaab250de623f0ee07764afa5f71ed1000000000000000000000000000000000000000000000000063eb89da4ed0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000044e4028eee0000000000000000000000006308204872bdb7432df97b04b42443c714904f3e000000000000000000000000000000000000000000000000058d15e176280000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000044e4028eee000000000000000000000000de8df9d942d78ede3ca06e60712582f79cfffc6400000000000000000000000000000000000000000000000007a1fe1602770000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000044e4028eee000000000000000000000000fc41b49d064ac646015b459c522820db9472f4b500000000000000000000000000000000000000000000000005d423c655aa0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000024fca7820b0000000000000000000000000000000000000000000000000dbd2fc137a30000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000024f2b3abbd0000000000000000000000009c4b2b98b24f36f906517139f5f9baca732a3cf0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000044e4028eee0000000000000000000000002f90bb22eb3979f5ffad31ea6c3f0792ca66da32000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000";

    MoonwellLiquidatorV2 liq;
    address constant OPERATOR = address(0x0FEE);

    struct Out { uint256 liquidated; uint256 skipped; uint256 failed; bool govSeen; bool executed; uint8 lastSkip; uint256 profit; }

    function _deploy() internal {
        liq = new MoonwellLiquidatorV2(MORPHO, COMPTROLLER, WETH, GOVERNOR);
        liq.setOperator(OPERATOR, true);
    }

    function _forkTx(bytes32 txHash) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), txHash);
        _deploy();
    }

    function _route() internal pure returns (MoonwellLiquidatorV2.Leg[] memory legs) {
        legs = new MoonwellLiquidatorV2.Leg[](1);
        legs[0].hops = new MoonwellLiquidatorV2.Hop[](2);
        legs[0].hops[0] = MoonwellLiquidatorV2.Hop(0, P_VIRTUAL_WETH_UNI01, WETH, "");
        legs[0].hops[1] = MoonwellLiquidatorV2.Hop(0, P_WETH_USDC_UNI05, USDC, "");
    }

    function _shots() internal pure returns (MoonwellLiquidatorV2.Shot[] memory s) {
        s = new MoonwellLiquidatorV2.Shot[](2);
        s[0] = MoonwellLiquidatorV2.Shot(M_USDC, M_VIRTUAL, B_6BFA, REPAY_6BFA, 0, _route());
        s[1] = MoonwellLiquidatorV2.Shot(M_USDC, M_VIRTUAL, B_5C07, REPAY_5C07, 0, _route());
    }

    function _run(bytes memory vaa, uint256 deadline, MoonwellLiquidatorV2.Shot[] memory shots) internal returns (Out memory o) {
        vm.recordLogs();
        vm.prank(OPERATOR);
        uint256 g0 = gasleft();
        liq.executeAndLiquidate(vaa, deadline, shots);
        console.log("executeAndLiquidate gas", g0 - gasleft());
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter != address(liq)) continue;
            bytes32 t = logs[i].topics[0];
            if (t == EV_LIQUIDATED) {
                (,,, uint256 profit) = abi.decode(logs[i].data, (uint256, uint256, uint256, uint256));
                o.profit += profit;
                o.liquidated++;
            } else if (t == EV_SKIPPED) {
                o.lastSkip = abi.decode(logs[i].data, (uint8));
                o.skipped++;
            } else if (t == EV_GOV) {
                o.govSeen = true;
                o.executed = abi.decode(logs[i].data, (bool));
            } else if (t == EV_FAILED) {
                o.failed++;
            }
        }
    }

    // ── G1: execute + liquidate, as the winner ───────────────────────────────

    function test_G1_executeAndLiquidateBoth() public {
        _forkTx(TX_GOV);
        (uint256 e0, uint256 l0, uint256 s0) = COMPTROLLER_liq(B_6BFA);
        require(e0 == 0 && l0 > 0 && s0 == 0, "6bfa must be healthy before the proposal");
        uint256 usdc0 = IERC20View(USDC).balanceOf(address(this));   // the fork address may hold dust
        Out memory o = _run(VAA, block.timestamp + 10, _shots());
        require(o.govSeen && o.executed, "proposal not executed");
        require(o.liquidated == 2 && o.failed == 0 && o.skipped == 0, "both must be liquidated");
        require(o.profit > 0 && IERC20View(USDC).balanceOf(address(this)) - usdc0 == o.profit, "profit not swept to owner");
        require(IERC20View(VIRTUAL).balanceOf(address(liq)) == 0, "collateral dust left");
        console.log("G1 profit USDC (1e6)", o.profit);
    }

    // ── G2: already executed by someone else → plain backrun ─────────────────

    function test_G2_alreadyExecutedStillLiquidates() public {
        _forkTx(TX_GOV);
        IGov(GOVERNOR).executeProposal(VAA);                 // permissionless: anyone may execute
        Out memory o = _run(VAA, 0, _shots());
        require(o.govSeen && !o.executed, "second execution must fail softly");
        require(o.liquidated == 2 && o.failed == 0, "backrun must take both");
        console.log("G2 profit USDC (1e6)", o.profit);
    }

    // ── G3: one block early → nothing to take, no revert ─────────────────────

    function test_G3_earlyBlockSkipsHealthy() public {
        vm.createSelectFork(vm.envString("FORK_URL"), N_GOV - 1);   // ts(N−1) < queueTime + proposalDelay
        _deploy();
        Out memory o = _run(VAA, 0, _shots());
        require(o.govSeen && !o.executed, "must not be executable one block early");
        require(o.liquidated == 0 && o.skipped == 2 && o.lastSkip == liq.SKIP_HEALTHY(), "early shots skip HEALTHY");
    }

    // ── G4: simulateAfterProposal ────────────────────────────────────────────

    function test_G4_simulateMatchesShot() public {
        _forkTx(TX_GOV);
        MoonwellLiquidatorV2.Check[] memory c = new MoonwellLiquidatorV2.Check[](2);
        c[0] = MoonwellLiquidatorV2.Check(M_USDC, M_VIRTUAL, B_6BFA, 0);
        c[1] = MoonwellLiquidatorV2.Check(M_USDC, M_VIRTUAL, B_5C07, 0);
        (bool ex0, uint8[] memory r0,,,) = liq.simulateAfterProposal("", c);
        require(!ex0 && r0[0] == liq.SKIP_HEALTHY() && r0[1] == liq.SKIP_HEALTHY(), "without VAA: healthy");
        (bool ex1, uint8[] memory r1, uint256[] memory rep,, uint256[] memory red) = liq.simulateAfterProposal(VAA, c);
        require(ex1 && r1[0] == 0 && r1[1] == 0, "with VAA: liquidatable");
        require(rep[0] >= REPAY_6BFA && rep[1] >= REPAY_5C07 && red[0] > 0, "size at least the winner's");
        console.log("G4 max repay 6bfa USDC (1e6)", rep[0]);
        console.log("G4 max repay 5c07 USDC (1e6)", rep[1]);
    }

    // ── G5: one failing shot does not undo the other ─────────────────────────

    function test_G5_failingShotIsolated() public {
        _forkTx(TX_GOV);
        MoonwellLiquidatorV2.Shot[] memory s = _shots();
        s[1].legs[0].hops = new MoonwellLiquidatorV2.Hop[](1);
        s[1].legs[0].hops[0] = MoonwellLiquidatorV2.Hop(0, P_VIRTUAL_WETH_UNI01, WETH, "");   // ends in WETH → BadHop
        Out memory o = _run(VAA, 0, s);
        require(o.executed && o.liquidated == 1 && o.failed == 1, "one liquidated, one ShotFailed");
    }

    // ── G6: guards ───────────────────────────────────────────────────────────

    function test_G6_guards() public {
        _forkTx(TX_GOV);
        MoonwellLiquidatorV2.Shot[] memory s = _shots();
        vm.expectRevert(MoonwellLiquidatorV2.NotSelf.selector);
        vm.prank(OPERATOR);
        liq.liquidateShot(s[0]);

        vm.expectRevert(MoonwellLiquidatorV2.NotOperator.selector);
        vm.prank(address(0xBAD));
        liq.executeAndLiquidate(VAA, 0, s);

        Out memory o = _run(VAA, block.timestamp - 1, s);   // expired: nothing executed, both Skipped(EXPIRED)
        require(!o.govSeen && o.skipped == 2 && o.lastSkip == liq.SKIP_EXPIRED(), "deadline");
        require(liq.GOVERNOR() == GOVERNOR, "governor");
    }

    // ── V1 path unchanged ────────────────────────────────────────────────────

    function test_V1_E1_liquidateUnchanged() public {
        _forkTx(TX_E1);
        MoonwellLiquidatorV2.Leg[] memory legs = new MoonwellLiquidatorV2.Leg[](1);
        legs[0].hops = new MoonwellLiquidatorV2.Hop[](1);
        legs[0].hops[0] = MoonwellLiquidatorV2.Hop(0, P_CBBTC_USDC_SS3, CBBTC, "");
        vm.recordLogs();
        vm.prank(OPERATOR);
        liq.liquidate(M_CBBTC, M_USDC, 0x672B76004381287fff07ef05D22Fee4433DD20EB, 87892701, 0, 0, legs);
        VmLog[] memory logs = vm.getRecordedLogs();
        bool done;
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter == address(liq) && logs[i].topics[0] == EV_LIQUIDATED) done = true;
        }
        require(done && IERC20View(CBBTC).balanceOf(address(this)) > 0, "V1 E1 on V2");
    }

    function COMPTROLLER_liq(address a) internal view returns (uint256, uint256, uint256) {
        (bool ok, bytes memory r) = COMPTROLLER.staticcall(abi.encodeWithSignature("getAccountLiquidity(address)", a));
        require(ok, "liquidity");
        return abi.decode(r, (uint256, uint256, uint256));
    }
}
