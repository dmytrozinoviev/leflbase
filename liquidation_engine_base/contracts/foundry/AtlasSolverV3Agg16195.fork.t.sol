// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * AGG-LEG (16.11.2026) — AtlasSolverV3 (V1 + aggregator leg with fallback) inside the REAL Atlas metacall of cbBTC
 * round 16195 (same harness as AtlasSolverV1Round16195).
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc AtlasSolverV3Agg16195 -vv
 *
 * The aggregator is a mock router in the fork (a historical Kyber quote cannot be replayed): it pulls `amountIn`
 * cbBTC and pays USDC at the round's new BTC price × (1 − haircut). Scenarios: leg off (= V1), leg on, router reverts
 * (fallback to the pools, no revert), router not whitelisted, amountIn > seized, beat the winner with the leg, and the
 * risk case — a bid only the leg can pay while the router reverts at execution.
 */

import {AtlasSolverV3, MarketParams} from "../src/AtlasSolverV3.sol";

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, bytes32 txHash) external returns (uint256);
    function prank(address) external;
    function prank(address, address) external;
    function startPrank(address) external;
    function stopPrank() external;
    function deal(address, uint256) external;
    function addr(uint256) external pure returns (address);
    function sign(uint256, bytes32) external pure returns (uint8, bytes32, bytes32);
    function readFile(string calldata) external view returns (string memory);
    function parseBytes(string calldata) external pure returns (bytes memory);
    function txGasPrice(uint256) external;
    function mockCall(address, bytes calldata, bytes calldata) external;
    function store(address, bytes32, bytes32) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
    function log(string memory s, int256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,int256)", s, v)); ok;
    }
    function log(string memory s, bool v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,bool)", s, v)); ok;
    }
}

// ── Atlas v1.6.4 types (src/contracts/types) ──────────────────────────────────

struct UserOperation {
    address from; address to; uint256 value; uint256 gas; uint256 maxFeePerGas; uint256 nonce; uint256 deadline;
    address dapp; address control; uint32 callConfig; uint32 dappGasLimit; uint32 solverGasLimit;
    uint24 bundlerSurchargeRate; address sessionKey; bytes data; bytes signature;
}

struct SolverOperation {
    address from; address to; uint256 value; uint256 gas; uint256 maxFeePerGas; uint256 deadline; address solver;
    address control; bytes32 userOpHash; address bidToken; uint256 bidAmount; bytes data; bytes signature;
}

struct DAppOperation {
    address from; address to; uint256 nonce; uint256 deadline; address control; address bundler;
    bytes32 userOpHash; bytes32 callChainHash; bytes signature;
}

interface IAtlasFull {
    function metacall(UserOperation calldata, SolverOperation[] calldata, DAppOperation calldata, address)
        external payable returns (bool);
    function depositAndBond(uint256 amountToBond) external payable;
    function balanceOfBonded(address) external view returns (uint256);
}

interface IAtlasVerification {
    function getSolverPayload(SolverOperation calldata) external view returns (bytes32);
}

interface IERC20 {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function transferFrom(address, address, uint256) external returns (bool);
}

/// fork-only stand-in for an aggregator router: pulls amountIn of tokenIn from the caller, pays `out` of tokenOut
contract MockAggRouter {
    function swap(address tokenIn, uint256 amountIn, address tokenOut, uint256 out) external {
        require(IERC20(tokenIn).transferFrom(msg.sender, address(this), amountIn), "pull");
        require(IERC20(tokenOut).transfer(msg.sender, out), "pay");
    }
    function stale() external pure { revert("Return amount is not enough"); }
}

/// Shared harness: one real metacall, our solverOp inserted. Concrete rounds override the virtual config.
abstract contract AtlasSolverV3RoundForkBase {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    function _tx() internal pure virtual returns (bytes32);
    function _gasPrice() internal pure virtual returns (uint256);
    function _file() internal pure virtual returns (string memory);
    function _borrowers() internal pure virtual returns (address[] memory);
    function _route(uint256 v) internal pure virtual returns (AtlasSolverV3.Leg[] memory, AtlasSolverV3.BuyLeg[] memory);

    IAtlasFull constant ATLAS = IAtlasFull(0x583dcFef0D240DC80753F0F0B26513feE27D9B77);
    IAtlasVerification constant VERIF = IAtlasVerification(0x6e1886aEca75160BAa5610B7c1D3a895198C61cf);
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant WETH   = 0x4200000000000000000000000000000000000006;
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant ORACLE = 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;

    // cbBTC → WETH
    address constant P_UNI_BTC_WETH_005 = 0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1;
    address constant P_UNI_BTC_WETH_03  = 0x8c7080564B5A792A33Ef2FD473fbA6364d5495e5;
    address constant P_AERO_BTC_WETH    = 0xbB5507DaaE822ba89C4dA61BbfDf4b49a1666BAc;
    // cbBTC → USDC
    address constant P_AERO_BTC_USDC = 0x42609aA1E58C5dD7E5a012DC74118fFf975F0Eac;
    address constant P_UNI_BTC_USDC_005 = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
    // WETH → USDC (exact-out buy-back)
    address constant P_AERO_WETH_USDC = 0x4A7af46bC8aBc00048c6c7920a1488DAF568366c;   // factory 0x9cb22058, 0.0445%
    address constant P_UNI_WETH_USDC_005 = 0xd0b53D9277642d899DF5C87A3966A349A798F224;
    address constant P_UNI_WETH_USDC_03  = 0x6c561B446416E1A00E8E93E221854d6eA4171372;

    uint256 constant PK = 0xA77A5;   // test signer key (fork only)

    /// gas for the pranked metacall: real tx limit + one more 6M solverOp (ours)
    function _metacallGas() internal pure virtual returns (uint256) { return 14_900_000; }

    function _mp() internal pure virtual returns (MarketParams memory) {
        return MarketParams(USDC, CBBTC, ORACLE, IRM, 860000000000000000);
    }

    function _hop(address pool, address out) internal pure returns (AtlasSolverV3.Hop[] memory h) {
        h = new AtlasSolverV3.Hop[](1);
        h[0] = AtlasSolverV3.Hop(pool, out);
    }

    /// userOp.data = forward(address forwarder, ...) — first argument
    function _forwarder(bytes memory data) internal pure returns (address f) {
        assembly ("memory-safe") { f := shr(96, shl(96, mload(add(data, 36)))) }
    }

    struct Res {
        uint256 gas;
        bool won;
        uint256 wethLeft;
        uint256 bondSpent;
    }

    /// bidBps: our bid relative to the real winner's bid (10_000 = equal; 0 = 1 wei → WETH left = our capacity);
    /// withRivals: keep the two real solverOps behind ours (ours first — the relay orders by bid).
    struct Agg { uint256 amountIn; uint256 haircutBps; bool stale; bool whitelist; }

    function _run(uint256 v, uint256 bidBps, bool withRivals, string memory tag) internal returns (Res memory r) {
        return _runAgg(v, bidBps, withRivals, tag, Agg(0, 0, false, false));
    }

    /// BTC/USD of the round's SVR answer (8 dp) — the mock pays at this price
    function _btcAnswer() internal pure virtual returns (uint256) { return 6727209528156; }

    function _runAgg(uint256 v, uint256 bidBps, bool withRivals, string memory tag, Agg memory ag)
        internal returns (Res memory r)
    {
        vm.createSelectFork(vm.envString("FORK_URL"), _tx());

        bytes memory cd = vm.parseBytes(vm.readFile(_file()));
        bytes memory args = new bytes(cd.length - 4);
        for (uint256 i = 0; i < args.length; ++i) args[i] = cd[i + 4];
        (UserOperation memory u, SolverOperation[] memory real, DAppOperation memory d,) =
            abi.decode(args, (UserOperation, SolverOperation[], DAppOperation, address));

        // solver contract + bonded signer
        address signer = vm.addr(PK);
        AtlasSolverV3 solver = new AtlasSolverV3(MORPHO, address(ATLAS), WETH);
        solver.setSigner(signer, true);
        AtlasSolverV3.AggLeg memory leg;
        if (ag.amountIn != 0) {
            MockAggRouter router = new MockAggRouter();
            // USDC 6dp = sat × answer(8dp) / 1e10, minus the haircut
            uint256 out = ag.amountIn * _btcAnswer() / 1e10 * (10_000 - ag.haircutBps) / 10_000;
            _fundUsdc(address(router), out);
            if (ag.whitelist) solver.setRouter(address(router), true);
            leg = AtlasSolverV3.AggLeg(address(router), ag.amountIn, USDC, ag.stale
                ? abi.encodeCall(MockAggRouter.stale, ())
                : abi.encodeCall(MockAggRouter.swap, (CBBTC, ag.amountIn, USDC, out)));
        }
        vm.deal(signer, 1 ether);
        vm.prank(signer);
        ATLAS.depositAndBond{value: 0.5 ether}(0.5 ether);
        uint256 bond0 = ATLAS.balanceOfBonded(signer);

        SolverOperation memory op;
        {
            (AtlasSolverV3.Leg[] memory s, AtlasSolverV3.BuyLeg[] memory b) = _route(v);
            AtlasSolverV3.Plan memory p = AtlasSolverV3.Plan(_mp(), _borrowers(), 0, 0, s, b, 0, leg);
            op = SolverOperation({
                from: signer, to: address(ATLAS), value: 0, gas: 6_000_000, maxFeePerGas: real[0].maxFeePerGas,
                deadline: real[0].deadline, solver: address(solver), control: real[0].control,
                userOpHash: real[0].userOpHash, bidToken: address(0),
                bidAmount: bidBps == 0 ? 1 : real[0].bidAmount * bidBps / 10_000, data: abi.encode(p), signature: ""
            });
            (uint8 sv, bytes32 sr, bytes32 ss) = vm.sign(PK, VERIF.getSolverPayload(op));
            op.signature = abi.encodePacked(sr, ss, sv);
        }

        SolverOperation[] memory ops = new SolverOperation[](withRivals ? 1 + real.length : 1);
        ops[0] = op;
        if (withRivals) for (uint256 i = 0; i < real.length; ++i) ops[i + 1] = real[i];
        d.callChainHash = keccak256(abi.encodePacked(abi.encode(u), abi.encode(ops)));

        uint256 owner0 = IERC20(WETH).balanceOf(address(this));
        uint256 usdc0 = IERC20(USDC).balanceOf(address(this));   // the test address holds dust USDC in the fork
        // the SVR forwarder (userOp.data arg 0) only accepts the real bundler — let our pranked bundler (dAppOp.from,
        // which bypasses the dApp signature over the new callChainHash) through this one access check
        vm.mockCall(_forwarder(u.data), abi.encodeWithSignature("isAuthorizedSender(address)", d.from), abi.encode(true));
        vm.txGasPrice(_gasPrice());
        vm.prank(d.from, d.from);
        uint256 g = gasleft();
        ATLAS.metacall{gas: _metacallGas()}(u, ops, d, address(0));
        r.gas = g - gasleft();

        r.wethLeft = IERC20(WETH).balanceOf(address(this)) - owner0;
        r.won = r.wethLeft > 0;   // a successful solve always leaves WETH (bid ≤ capacity − 1 wei)
        uint256 bond1 = ATLAS.balanceOfBonded(signer);
        r.bondSpent = bond0 > bond1 ? bond0 - bond1 : 0;

        console.log(string.concat(tag, " route"), v);
        console.log(string.concat(tag, " real winner bid (wei)"), real[0].bidAmount);
        console.log(string.concat(tag, " our bid (wei)"), op.bidAmount);
        console.log(string.concat(tag, " won"), r.won);
        console.log(string.concat(tag, " metacall gas"), r.gas);
        console.log(string.concat(tag, " WETH left after bid (wei)"), r.wethLeft);
        console.log(string.concat(tag, " USDC left (6dp)"), IERC20(USDC).balanceOf(address(this)) - usdc0);
        console.log(string.concat(tag, " cbBTC left (8dp)"), IERC20(CBBTC).balanceOf(address(this)));
        console.log(string.concat(tag, " bond spent on gas (wei)"), r.bondSpent);
    }

    /// USDC on Base: balances in slot 9 (FiatTokenV2_2 balanceAndBlacklistStates)
    function _fundUsdc(address to, uint256 amt) internal {
        vm.store(USDC, keccak256(abi.encode(to, uint256(9))), bytes32(amt));
        require(IERC20(USDC).balanceOf(to) == amt, "usdc slot");
    }

    receive() external payable {}
}

contract AtlasSolverV3Agg16195ForkTest is AtlasSolverV3RoundForkBase {
    function _tx() internal pure override returns (bytes32) {
        return 0xebc1ce84dc81d404e1732d52e26e1314b918ab9036cb421db36c51e3d871e0ad;
    }
    function _gasPrice() internal pure override returns (uint256) { return 0x37e72fec1; }
    function _file() internal pure override returns (string memory) { return "foundry/data/atlas_16195_metacall.hex"; }

    // the 11 borrowers 0xD12810B1 liquidated in this metacall (Morpho Liquidate logs), $4.73M repaid, 73.43 cbBTC
    function _borrowers() internal pure override returns (address[] memory b) {
        b = new address[](11);
        b[0]  = 0x5A73669A3B9A1381439DFD9F0D998529009eA27a;
        b[1]  = 0x0dd949ec28c59476D0b29292a048D75939f0C090;
        b[2]  = 0x746255CCc4dEf2be86147d36E477c57f68A18de7;
        b[3]  = 0x8be894Eba24BFdb363483Fcb68356cFd7245f0aE;
        b[4]  = 0xF0833a00325236Dfb4911223762e3C1452FB5C40;
        b[5]  = 0x618f77878667b51fF96e2Fd16a6e971A316b7860;
        b[6]  = 0x6B0739e0D391a37cd553484B87DE783A5236a050;
        b[7]  = 0x7A93AE4Ceed156850C51b50C2F28cf2B79Fb76Af;
        b[8]  = 0x7412C74cDa2759De98243b3ab369020976bcbdA8;
        b[9]  = 0x348C98ca8c8Dadf39a9C216e961ec5B23ad49Ae4;
        b[10] = 0xF5a0165031b4329D7313A6b68AA7e716D226c712;
    }

    /// route variants (winner 0xD12810B1 split 73.43 cbBTC: 6.1% Uni cbBTC/USDC, 4.9% Aero CL cbBTC/USDC,
    /// 60.4% Uni cbBTC/WETH 0.05%, 18.3% Aero CL cbBTC/WETH, 10.4% Uni cbBTC/WETH 0.3%; all WETH → USDC in Uni 0.3%)
    ///  0: 100% Uni cbBTC/WETH 0.05%; buy-back USDC 100% Uni WETH/USDC 0.3%
    ///  1: winner split; buy-back 100% Uni WETH/USDC 0.3%
    ///  2: winner split; buy-back 50% Aero CL WETH/USDC (0x4a7af46b, 0.0445%) + rest Uni 0.3%
    ///  3: winner split without the direct-USDC legs (all into WETH); buy-back 100% Uni 0.3%
    ///  4: winner split; buy-back 30% Aero CL 0x4a7af46b + rest Uni 0.3%
    function _route(uint256 v) internal pure override returns (AtlasSolverV3.Leg[] memory s, AtlasSolverV3.BuyLeg[] memory b) {
        if (v == 0) {
            s = new AtlasSolverV3.Leg[](1);
            s[0] = AtlasSolverV3.Leg(0, _hop(P_UNI_BTC_WETH_005, WETH));
            b = new AtlasSolverV3.BuyLeg[](1);
            b[0] = AtlasSolverV3.BuyLeg(P_UNI_WETH_USDC_03, 0);
            return (s, b);
        }
        if (v == 3) {
            s = new AtlasSolverV3.Leg[](3);
            s[0] = AtlasSolverV3.Leg(7135, _hop(P_UNI_BTC_WETH_005, WETH));
            s[1] = AtlasSolverV3.Leg(1827, _hop(P_AERO_BTC_WETH, WETH));
            s[2] = AtlasSolverV3.Leg(0, _hop(P_UNI_BTC_WETH_03, WETH));
        } else {
            s = new AtlasSolverV3.Leg[](5);
            s[0] = AtlasSolverV3.Leg(611, _hop(P_UNI_BTC_USDC_005, USDC));
            s[1] = AtlasSolverV3.Leg(486, _hop(P_AERO_BTC_USDC, USDC));
            s[2] = AtlasSolverV3.Leg(6037, _hop(P_UNI_BTC_WETH_005, WETH));
            s[3] = AtlasSolverV3.Leg(1827, _hop(P_AERO_BTC_WETH, WETH));
            s[4] = AtlasSolverV3.Leg(0, _hop(P_UNI_BTC_WETH_03, WETH));
        }
        if (v == 2 || v == 4) {
            b = new AtlasSolverV3.BuyLeg[](2);
            b[0] = AtlasSolverV3.BuyLeg(P_AERO_WETH_USDC, v == 2 ? 5000 : 3000);
            b[1] = AtlasSolverV3.BuyLeg(P_UNI_WETH_USDC_03, 0);
        } else {
            b = new AtlasSolverV3.BuyLeg[](1);
            b[0] = AtlasSolverV3.BuyLeg(P_UNI_WETH_USDC_03, 0);
        }
    }

    // ── scenarios ─────────────────────────────────────────────────────────────
    // capacity = bid 1 wei, solo → WETH left. 73.43 cbBTC seized; the leg sells 10 cbBTC.

    function test_A0_leg_off_equals_v1() public { _run(1, 0, false, "A0"); }   // V1 C1 = 71.2300 ETH

    function test_A1_leg_on() public {
        Res memory off = _run(1, 0, false, "A1off");
        Res memory on = _runAgg(1, 0, false, "A1on", Agg(10e8, 20, false, true));   // 0.20% under the oracle
        console.log("A1 capacity gain (wei)", int256(on.wethLeft) - int256(off.wethLeft));
        require(on.wethLeft > off.wethLeft, "leg must add capacity");
    }

    function test_A2_router_reverts_falls_back() public {
        Res memory off = _run(1, 0, false, "A2off");
        Res memory r = _runAgg(1, 0, false, "A2", Agg(10e8, 20, true, true));
        require(r.won, "fallback must still solve");
        _near(r.wethLeft, off.wethLeft);
    }

    function test_A3_router_not_whitelisted_falls_back() public {
        Res memory off = _run(1, 0, false, "A3off");
        Res memory r = _runAgg(1, 0, false, "A3", Agg(10e8, 20, false, false));
        require(r.won, "fallback must still solve");
        _near(r.wethLeft, off.wethLeft);
    }

    function test_A4_amount_over_seized_falls_back() public {
        Res memory off = _run(1, 0, false, "A4off");
        Res memory r = _runAgg(1, 0, false, "A4", Agg(100e8, 20, false, true));
        require(r.won, "fallback must still solve");
        _near(r.wethLeft, off.wethLeft);
    }

    /// real auction, ours first at winner + 0.2% with the leg → we win
    function test_W2_beat_winner_with_leg() public {
        Res memory r = _runAgg(1, 10_020, true, "W2", Agg(10e8, 20, false, true));
        require(r.won, "we did not win");
    }

    /// the risk: the bid needs the leg, the router reverts at execution → fallback cannot pay → our op fails, the
    /// real winner settles, we pay our gas from the bond
    function test_R1_leg_needed_but_stale() public {
        Res memory on = _runAgg(1, 0, false, "R1cap", Agg(10e8, 20, false, true));
        Res memory off = _run(1, 0, false, "R1off");
        // bid between the two capacities, as a fraction of the real winner's bid (63.07 ETH)
        uint256 mid = (on.wethLeft + off.wethLeft) / 2;
        uint256 bps = mid * 10_000 / 63_070_000_000_000_000_000;
        Res memory r = _runAgg(1, bps, true, "R1", Agg(10e8, 20, true, true));
        require(!r.won, "fallback should not pay a leg-only bid");
        console.log("R1 bond spent (wei)", r.bondSpent);
    }

    function _near(uint256 a, uint256 b) internal pure {
        uint256 d = a > b ? a - b : b - a;
        require(d < 0.005 ether, "fallback capacity differs from leg-off");
    }
}
