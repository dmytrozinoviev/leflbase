// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * V6 fork test — replay of the 30.10 18:53 cbBTC/USDC Atlas unlock (block 53298519).
 *
 *   FORK_URL=<archive Base RPC> forge test --match-contract MorphoBatchLiquidatorV6ForkTest --isolate -vv
 *
 * Atlas metacall 0x86389950 (idx 289) unlocked the cbBTC/tBTC feed and liquidated 33 positions itself;
 * 0x4Da50cDa took 28 more in idx 300–301 (0x746fd203, 0x4256a9d1), 0x20f63594 and others 22 singles.
 * Our plan that round had exactly these 83 candidates (would_fire=83).
 * Free archive nodes cannot replay the 300 txs before the metacall (fork-by-tx-hash → 429), so the fork is
 * the END of 53298518 with block/ts of 53298519, and the unlock is the oracle answer it produced:
 * Morpho oracle 0x663BECd1 price() 7.64534935580e38 → 7.62164200e38 (×0.996899, = SVR_SCHED mult).
 *   afterUnlock: mocked new price, candidates = the 50 Atlas left → the batch takes them.
 *   fullRound:   mocked new price, all 83 → what one batch does with the whole round.
 *   beforeUnlock: old price → nothing liquidatable, the standing shot is a cheap no-op.
 */

import {MorphoBatchLiquidatorV6, MarketParams} from "../src/MorphoBatchLiquidatorV6.sol";

struct VmLog { bytes32[] topics; bytes data; address emitter; }

interface Vm {
    function envString(string calldata) external view returns (string memory);
    function createSelectFork(string calldata url, uint256 blockNumber) external returns (uint256);
    function warp(uint256) external;
    function roll(uint256) external;
    function mockCall(address callee, bytes calldata data, bytes calldata returnData) external;
    function recordLogs() external;
    function getRecordedLogs() external returns (VmLog[] memory);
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

contract MorphoBatchLiquidatorV6ForkTest {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant ORACLE = 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    uint256 constant LLTV   = 0.86e18;
    bytes32 constant MARKET_ID = 0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836;
    address constant P_CBBTC_USDC_SS3 = 0x160D7E9d948B16c163332a277b393c288408eb12;  // SlipStream ts50

    uint256 constant FORK_BLOCK = 53298518;
    uint256 constant TS_519     = 1793386385;
    uint256 constant PRICE_NEW  = 762164200000000000000000000000000000000;

    bytes32 constant T_BATCH = keccak256("BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)");
    bytes32 constant T_SKIP  = keccak256("BatchSkipped(bytes32,uint8,uint256,uint256,uint256)");

    function _mp() internal pure returns (MarketParams memory) {
        return MarketParams(USDC, CBBTC, ORACLE, IRM, LLTV);
    }

    function _candidates() internal pure returns (address[] memory c) {
        address[33] memory atlas = [
            0xB3f2135cb6C942F254F6D8A3890b00BEe24209F9,
            0x9CcC9bE4036b483B9E3783926703f223676eE442,
            0x8f1cAC127e9B95F51F8A22AcFa288a488F1bF342,
            0x59A7511be13bCA8290180F313cc2491666d5500d,
            0x125F4D901891532F0B0cFB300D62b781c5981eB7,
            0x4C150a8535C77f0bB98eC5606b249993972416BB,
            0x3d3603e319F1EE75F55050Fe1e583e8d80C57fa9,
            0x787F0D389a58b446b2d8338C557FDA658479967A,
            0x7A05eDbBbC72023826421E1e7C0FD56ee6c77C98,
            0xc2bEC69d223835F295E8179BD4256948A09a7442,
            0xaF59C87Dda1566CBfe4b8ACc1822Ff2f550F4EEd,
            0xCE4141624ccEC348a526c8Dc54a69DcCC458b93a,
            0xa51Ce4459f8E7f36c6e0fD65F8245a2a51CFc937,
            0x68248Cc87d80e8778A62f54dED59373aBb9441db,
            0x82326B3Ab3aeCDd1d95E072c468d5c94fFFDc399,
            0x54abEC89C78ddf7c1014Dd8553a66F2fDbF08615,
            0xa7a3990D41F0214c50c8198A4760C8D3cEC1403b,
            0x6cc7FE0ca06E345c994441AE6890199Bf25E0682,
            0x983828b4139e0B0F1d4f014A0DB41be93E7A98B3,
            0x8fc1Da86d0e8A9c4B9B3711C1f66e687f8938b7E,
            0xf5109EA5024D583782AC1927A4aB4E8445A68E01,
            0xEeAD5b07b0d83e11e83e1cEEB8a433e0C793d713,
            0xbA501E62397832552072f1333b1Ed3E29122a8e3,
            0x41850354DD88A3Dab514d1fa501Ae7e72195128F,
            0xD5c4E36B99F5c374F3C0dc8BEd56aAD1fD5741cd,
            0x2a3857c6ABBB57B70cea9F7E4763aedF826B944e,
            0x25e089B9752ADdf3D4B0cFa4928B577cB54E95eF,
            0x8470f963853Fdf63801140c9d5c39eEf9a83bc4F,
            0xcE53f892d3aE3B56a7d9bf312521B107b6777e32,
            0x9ced312eAecb23aED03a7247FA606B3De12F2391,
            0x1591013993bAeff780fEC1442b29D05610857260,
            0x33F76424110d6000D84CE084d3343D62461cc7b8,
            0x75D784c197E88f2Aa428e906044c16a1081AACb8
        ];
        address[28] memory da = [
            0x5215a5F5cc2739930E892f24a171aF410166d250,
            0x3C13894398D00A2c1c36f06bb31c47386F15Cb02,
            0x694A312161973C3E86C85D8277b2114398A947FC,
            0x32EA409A27643E3eb9CE6A07B235a7E128067CB8,
            0x50BA1E08352Be1eAddb28d8Ddc79A0677584cC6E,
            0xF9642425392E877bc9190f8a16325bdF5553280e,
            0x15979FCD652051c2F108d685eB4C7A7c7442eC9F,
            0x917648eBE5aA381D3EF2EC9B6F51bE6C7b600245,
            0xf85ed7b965663B934EB1aDE923F8d3D22e3f8F87,
            0x32e4cA6943Cd30B537C633974541dA7CdaEEec06,
            0xF1A9BD0F04015782240A0a37ACe7e553B0aDe9d4,
            0x99201f35F06B0221bC7C4acd0B7BF0e186c2DC76,
            0x9Bc5dE7B3d40F1A70250c639F7631342CbB7517a,
            0xB4724d848AC35D7D7BA915cDB08Acf93bb3C6878,
            0x1d34F7fa115Fb91E83930156760cc43794C69757,
            0xDa231c874610D706099de876bb14b533f53Ae81c,
            0xD97516364D0632A45f18Cbf64D4f506b0D27C1ba,
            0xD6C86dAa64011D3A46ECAaae2800aF67C7586a6A,
            0xa7A2674A1c98152579eCa4a2Df7D5d39eD9F62F9,
            0x30Fb1eEe6184E8bfee765df54c088068EFe5F0d7,
            0xaD52DEb829B15Fb55Eb2199a01E7E52fbCc16D4F,
            0xc1a3728908C047bCd805e870b418700660DB4F32,
            0x9Fb73f125700A263d0201b1E698D511fb314def3,
            0x22F1b2587674f497efc5474aD9a88118168A5dd1,
            0x96Ee82dF74D051C4b94436fDcdD7663bbd2Ba9D5,
            0x4a1CEe26a26Ea6Ae31838c34aBB699c85655754D,
            0x77A5741A6B25f5Ed47C03F7dCf50a1458cb7B0eb,
            0x535b2Bd7A9b32111952c739346D100368950e258
        ];
        address[22] memory rest = [
            0x7e887B4e5E8D6AC2c74761281D8D3Ab78Db83496,
            0x1a783bEB9F2C88d629E06Fa3f8470EC07003E953,
            0x37b06E9E6a6D51932AC6142EE68f956488FD98A8,
            0xb85d12C3e91fA9744d66B51e5Cb922E0EA266A8e,
            0x4D4218237c980A1c7D08D51579295D5Be4B98Ada,
            0x5bC24ACa45803f1C97c6E48269D2f756C59e1B5C,
            0x77e13Dc9C75310FC395fA3B37358ba22b21a9888,
            0x4fe90fc71525983f7FE5B715F6c7d605AAA48AAd,
            0xd3e1d7e8E5b858A94b515F8eAd4870b9279daD26,
            0x1E275471086b5E3CaA52fCfD6e2Fe19006100230,
            0xbB0Cd38033ab97481E024E608e149A27c556A889,
            0xa6170E121c548C06d15FD3BA3CFCdfec57835aD2,
            0xD431ea310835002d3E3872BBf1Db6BBf71fA50F6,
            0xd064E3d023d57bEe8F0fB3cA8F3E57aA53A14DfB,
            0xd4d42c311eB293AA2385E014ca9862D7806377be,
            0x1227C945FC4eeE62B0a22D24Fda72cFc70B30C98,
            0x678f3EBf9E40b02b064aD10C42bCf62682Fc5A79,
            0x9E464b45e593696Bb57b64FE90165025Ff5a7D99,
            0xE508726A056eb6f3BBf750fC740C724f38370817,
            0xa7F6508D95C9946596e7EE3F187e17e330012513,
            0x2E3BC2e310dcE565F96790EBAee408bD254D1959,
            0x54D578856543e850Ff4E4c500bFaBF72D82aa4af
        ];
        c = new address[](83);
        uint256 k;
        for (uint256 i = 0; i < 33; ++i) c[k++] = atlas[i];
        for (uint256 i = 0; i < 28; ++i) c[k++] = da[i];
        for (uint256 i = 0; i < 22; ++i) c[k++] = rest[i];
    }

    function _legs() internal pure returns (MorphoBatchLiquidatorV6.Leg[] memory legs) {
        legs = new MorphoBatchLiquidatorV6.Leg[](1);
        legs[0].amountIn = 0;
        legs[0].hops = new MorphoBatchLiquidatorV6.Hop[](1);
        legs[0].hops[0] = MorphoBatchLiquidatorV6.Hop(0, P_CBBTC_USDC_SS3, USDC, "");
    }

    function _fork(bool unlocked) internal {
        vm.createSelectFork(vm.envString("FORK_URL"), FORK_BLOCK);
        vm.roll(FORK_BLOCK + 1);
        vm.warp(TS_519);
        if (unlocked) vm.mockCall(ORACLE, abi.encodeWithSignature("price()"), abi.encode(PRICE_NEW));
    }

    function _leftovers() internal pure returns (address[] memory l) {
        address[] memory c = _candidates();
        l = new address[](50);
        for (uint256 i = 0; i < 50; ++i) l[i] = c[33 + i];
    }

    function _deploy() internal returns (MorphoBatchLiquidatorV6 v6) {
        v6 = new MorphoBatchLiquidatorV6(MORPHO);
        v6.approveMorpho(USDC, true);
    }

    /// extSloads slot layout == Morpho.position() (borrowShares low, collateral high)
    function test_slotLayoutMatchesPosition() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        address[] memory c = _candidates();
        (MorphoBatchLiquidatorV6.Item[] memory items, uint256 n,,) = v6.checkBatch(_mp(), c, 0);
        require(n > 0, "nothing planned");
        for (uint256 i = 0; i < n; ++i) {
            (, uint128 bs, uint128 col) = IMorphoView(MORPHO).position(MARKET_ID, items[i].borrower);
            require(bs > 0 && col > 0, "planned an empty position");
            require(items[i].repaidShares == bs || items[i].seized == col, "sizing mismatch");
        }
    }

    function test_afterUnlock_takesLeftovers() public {
        _fork(true);
        _run(_leftovers(), 20);
    }

    /// The whole round ($268k repaid, 3.6 cbBTC) through ONE SlipStream pool loses more to slippage than the
    /// premium: the profit check must revert the batch instead of paying for it. Size → routes is the
    /// engine's job (v5 router legs, here in bps).
    function test_fullRound_singlePool_revertsOnSlippage() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        (bool ok,) = address(v6).call(abi.encodeCall(
            MorphoBatchLiquidatorV6.batch, (_mp(), _candidates(), 0, 0, 0, 0, 0, _legs())));
        require(!ok, "single-pool sale of the full round must revert");
    }

    function _run(address[] memory c, uint256 minN) internal {
        MorphoBatchLiquidatorV6 v6 = _deploy();
        (, uint256 n, uint256 gross, uint256 repaid) = v6.checkBatch(_mp(), c, 0);
        console.log("planned", n);
        console.log("expected gross premium (USDC 6d)", gross);
        console.log("repaid total (USDC 6d)", repaid);

        uint256 ownerBefore = IERC20View(USDC).balanceOf(address(this));
        vm.recordLogs();
        uint256 g0 = gasleft();
        v6.batch(_mp(), c, 0, 0, 0, 0, 0, _legs());
        uint256 used = g0 - gasleft();
        uint256 got = IERC20View(USDC).balanceOf(address(this)) - ownerBefore;
        console.log("gas used", used);
        console.log("profit to owner (USDC 6d)", got);

        VmLog[] memory logs = vm.getRecordedLogs();
        uint256 liquidated;
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter == address(v6) && logs[i].topics[0] == T_BATCH) {
                (, liquidated,,,) = abi.decode(logs[i].data, (uint256, uint256, uint256, uint256, uint256));
            }
        }
        console.log("liquidated", liquidated);
        require(liquidated == n && n >= minN, "expected the round");
        require(got > 0, "no profit");
    }

    function test_minGross_skipsCheaply() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        address[] memory c = _candidates();
        vm.recordLogs();
        uint256 g0 = gasleft();
        v6.batch(_mp(), c, 0, type(uint128).max, 0, 0, 0, _legs());
        console.log("gas below-minGross skip", g0 - gasleft());
        require(_skipReason(address(v6)) == 2, "expected SKIP_BELOW_MIN_GROSS");
    }

    function test_beforeUnlock_isCheapNoop() public {
        _fork(false);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        address[] memory c = _candidates();
        vm.recordLogs();
        uint256 g0 = gasleft();
        v6.batch(_mp(), c, 0, 0, 0, 0, 0, _legs());
        console.log("gas no-op (83 candidates, before unlock)", g0 - gasleft());
        require(_skipReason(address(v6)) == 1, "expected SKIP_NONE_LIQUIDATABLE");
    }

    function test_priceGate_beforeUnlock_oneRead() public {
        _fork(false);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        address[] memory c = _candidates();
        uint256 gate = PRICE_NEW + PRICE_NEW / 10_000;      // round price + 1 bp
        vm.recordLogs();
        uint256 g0 = gasleft();
        v6.batch(_mp(), c, 0, 0, 0, 0, gate, _legs());
        console.log("gas price-gate skip (83 candidates, before unlock)", g0 - gasleft());
        require(_skipReason(address(v6)) == 4, "expected SKIP_PRICE_NOT_APPLIED");
    }

    function test_priceGate_afterUnlock_passes() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        uint256 gate = PRICE_NEW + PRICE_NEW / 10_000;
        uint256 before = IERC20View(USDC).balanceOf(address(this));
        v6.batch(_mp(), _leftovers(), 0, 0, 0, 0, gate, _legs());
        require(IERC20View(USDC).balanceOf(address(this)) > before, "gate must let the applied round through");
    }

    function test_profitFloor_reverts() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        address[] memory c = _candidates();
        (bool ok,) = address(v6).call(abi.encodeCall(
            MorphoBatchLiquidatorV6.batch, (_mp(), c, 0, 0, type(uint128).max, 0, 0, _legs())));
        require(!ok, "minProfit must revert");
    }

    function test_onlyOperator() public {
        _fork(true);
        MorphoBatchLiquidatorV6 v6 = _deploy();
        Stranger s = new Stranger();
        require(!s.tryBatch(v6, _mp(), _candidates(), _legs()), "stranger must be rejected");
    }

    function _skipReason(address v6) internal returns (uint8 reason) {
        VmLog[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; ++i) {
            if (logs[i].emitter == v6 && logs[i].topics[0] == T_SKIP) {
                (reason,,,) = abi.decode(logs[i].data, (uint8, uint256, uint256, uint256));
            }
        }
    }
}

contract Stranger {
    function tryBatch(MorphoBatchLiquidatorV6 v6, MarketParams memory mp, address[] memory c,
                      MorphoBatchLiquidatorV6.Leg[] memory legs) external returns (bool ok) {
        (ok,) = address(v6).call(abi.encodeCall(MorphoBatchLiquidatorV6.batch, (mp, c, 0, 0, 0, 0, 0, legs)));
    }
}
