// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * ATLAS-SOLVER HOLD (15.11.2026) — AtlasSolverV2 mode HOLD inside REAL Atlas metacalls of the 14.11 pour.
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --isolate --mc AtlasSolverV2Hold -vv
 *
 * Same harness as AtlasSolverV1Round16195 (real userOp + dAppOp, our solverOp first, bundler pranked as dAppOp.from).
 * The solver contract gets own USDC (taken from Morpho's balance with a prank — fork only). Mode HOLD: the seized
 * collateral goes into our Morpho position, the loan is borrowed up to LTV 75%, the bid is bought with USDC.
 * Then the keeper unwinds the position in N chunks ON THE SAME BLOCK (worst case: no arbitrage refills the pools
 * between chunks) and we measure the final equity against the own USDC we put in.
 */

import {AtlasSolverV2, MarketParams} from "../src/AtlasSolverV2.sol";
import {Vm, console, UserOperation, SolverOperation, DAppOperation, IAtlasFull, IAtlasVerification}
    from "./AtlasSolverV1Round16195.fork.t.sol";

interface IERC20h {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
}
interface IMorphoView {
    function position(bytes32, address) external view returns (uint256, uint128, uint128);
    function market(bytes32) external view returns (uint128, uint128, uint128, uint128, uint128, uint128);
}
interface IOracleH { function price() external view returns (uint256); }

abstract contract HoldForkBase {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);
    IAtlasFull constant ATLAS = IAtlasFull(0x583dcFef0D240DC80753F0F0B26513feE27D9B77);
    IAtlasVerification constant VERIF = IAtlasVerification(0x6e1886aEca75160BAa5610B7c1D3a895198C61cf);
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant WETH   = 0x4200000000000000000000000000000000000006;
    address constant USDC   = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant CBBTC  = 0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf;
    address constant IRM    = 0x46415998764C29aB2a25CbeA6254146D50D22687;
    address constant P_WETH_USDC_03  = 0x6c561B446416E1A00E8E93E221854d6eA4171372;   // bid swap (deep)
    address constant P_WETH_USDC_005 = 0xd0b53D9277642d899DF5C87A3966A349A798F224;
    address constant P_BTC_USDC_AERO = 0x42609aA1E58C5dD7E5a012DC74118fFf975F0Eac;
    address constant P_BTC_USDC_UNI  = 0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef;
    address constant P_BTC_WETH_UNI  = 0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1;
    uint256 constant PK = 0xA77A5;

    function _tx() internal pure virtual returns (bytes32);
    function _gasPrice() internal pure virtual returns (uint256);
    function _file() internal pure virtual returns (string memory);
    function _borrowers() internal pure virtual returns (address[] memory);
    function _mp() internal pure virtual returns (MarketParams memory);
    function _ethUsd6() internal pure virtual returns (uint256);              // USDC (6dp) per 1 ETH, rough
    function _legs() internal pure virtual returns (AtlasSolverV2.Leg[] memory);

    function _hop1(address pool, address out) internal pure returns (AtlasSolverV2.Hop[] memory h) {
        h = new AtlasSolverV2.Hop[](1); h[0] = AtlasSolverV2.Hop(pool, out);
    }
    function _hop2(address p1, address o1, address p2, address o2) internal pure returns (AtlasSolverV2.Hop[] memory h) {
        h = new AtlasSolverV2.Hop[](2); h[0] = AtlasSolverV2.Hop(p1, o1); h[1] = AtlasSolverV2.Hop(p2, o2);
    }
    function _forwarder(bytes memory data) internal pure returns (address f) {
        assembly ("memory-safe") { f := shr(96, shl(96, mload(add(data, 36)))) }
    }

    struct Res { bool won; uint256 gas; uint256 col; uint256 debt; uint256 ownUsed; int256 profitUsd6; }

    /// bidBps vs the real winner's bid; ownUsd6 = own USDC on the contract; chunks = unwind steps (0 = none)
    function _run(uint256 bidBps, uint256 ownUsd6, uint256 chunks, string memory tag) internal returns (Res memory r) {
        vm.createSelectFork(vm.envString("FORK_URL"), _tx());
        bytes memory cd = vm.parseBytes(vm.readFile(_file()));
        bytes memory args = new bytes(cd.length - 4);
        for (uint256 i = 0; i < args.length; ++i) args[i] = cd[i + 4];
        (UserOperation memory u, SolverOperation[] memory real, DAppOperation memory d,) =
            abi.decode(args, (UserOperation, SolverOperation[], DAppOperation, address));

        address signer = vm.addr(PK);
        AtlasSolverV2 solver = new AtlasSolverV2(MORPHO, address(ATLAS), WETH);
        _solverCache = address(solver);
        solver.setSigner(signer, true);
        solver.setKeeper(address(this), true);
        vm.deal(signer, 1 ether);
        vm.prank(signer);
        ATLAS.depositAndBond{value: 0.5 ether}(0.5 ether);
        vm.prank(MORPHO);
        IERC20h(USDC).transfer(address(solver), ownUsd6);

        uint256 bid = real[0].bidAmount * bidBps / 10_000;
        SolverOperation memory op;
        {
            MarketParams memory mp = _mp();
            // bid + up to 0.2 ETH Atlas gas, in USDC with 5% slack
            uint256 bidLoan = (bid + 0.2 ether) * _ethUsd6() / 1e18 * 105 / 100;
            AtlasSolverV2.Plan memory p = AtlasSolverV2.Plan(mp, _borrowers(), 0, 0, new AtlasSolverV2.Leg[](0),
                new AtlasSolverV2.BuyLeg[](0), 0, 1, 7500, mp.loanToken == WETH ? 0 : bidLoan, P_WETH_USDC_03);
            op = SolverOperation({
                from: signer, to: address(ATLAS), value: 0, gas: 6_000_000, maxFeePerGas: real[0].maxFeePerGas,
                deadline: real[0].deadline, solver: address(solver), control: real[0].control,
                userOpHash: real[0].userOpHash, bidToken: address(0), bidAmount: bid, data: abi.encode(p), signature: ""
            });
            (uint8 sv, bytes32 sr, bytes32 ss) = vm.sign(PK, VERIF.getSolverPayload(op));
            op.signature = abi.encodePacked(sr, ss, sv);
        }
        SolverOperation[] memory ops = new SolverOperation[](1 + real.length);
        ops[0] = op;
        for (uint256 i = 0; i < real.length; ++i) ops[i + 1] = real[i];
        d.callChainHash = keccak256(abi.encodePacked(abi.encode(u), abi.encode(ops)));
        vm.mockCall(_forwarder(u.data), abi.encodeWithSignature("isAuthorizedSender(address)", d.from), abi.encode(true));
        vm.txGasPrice(_gasPrice());
        vm.prank(d.from, d.from);
        uint256 g = gasleft();
        ATLAS.metacall{gas: 15_000_000}(u, ops, d, address(0));
        r.gas = g - gasleft();

        bytes32 id = keccak256(abi.encode(_mp()));
        (r.col, r.debt) = _pos(id);
        r.won = r.col > 0;
        uint256 usdcNow = IERC20h(USDC).balanceOf(address(solver));
        r.ownUsed = ownUsd6 > usdcNow ? ownUsd6 - usdcNow : 0;
        console.log(string.concat(tag, " real winner bid (wei)"), real[0].bidAmount);
        console.log(string.concat(tag, " our bid (wei)"), bid);
        console.log(string.concat(tag, " won"), r.won);
        console.log(string.concat(tag, " metacall gas"), r.gas);
        console.log(string.concat(tag, " held collateral (raw)"), r.col);
        console.log(string.concat(tag, " debt (loan raw)"), r.debt);
        console.log(string.concat(tag, " own USDC used (6dp)"), r.ownUsed);
        if (!r.won || chunks == 0) return r;

        // ── unwind in chunks on the same block (worst case) ──
        MarketParams memory m = _mp();
        uint256 price = IOracleH(m.oracle).price();
        uint256 step = r.col / chunks;
        for (uint256 k = 0; k < chunks; ++k) {
            (uint256 c, uint256 dbt) = _pos(id);
            uint256 amt = k == chunks - 1 ? c : step;
            uint256 val = amt * price / 1e36;                       // loan units at the oracle
            uint256 rep = k == chunks - 1 ? (dbt == 0 ? 0 : dbt + 1) : (val * 90 / 100 < dbt ? val * 90 / 100 : (dbt == 0 ? 0 : dbt + 1));
            solver.unwind(m, amt, _legs(), rep, 0);
        }
        (uint256 c2, uint256 d2) = _pos(id);
        uint256 usdcEnd = IERC20h(USDC).balanceOf(address(solver));
        uint256 wethEnd = IERC20h(WETH).balanceOf(address(solver)) + address(solver).balance;
        // equity vs own USDC put in (WETH at the rough ETH price; debt must be 0)
        r.profitUsd6 = int256(usdcEnd) + int256(wethEnd * _ethUsd6() / 1e18) - int256(ownUsd6) - int256(d2);
        console.log(string.concat(tag, " after unwind: collateral left"), c2);
        console.log(string.concat(tag, " after unwind: debt left"), d2);
        console.log(string.concat(tag, " after unwind: USDC (6dp)"), usdcEnd);
        console.log(string.concat(tag, " after unwind: WETH (wei)"), wethEnd);
        console.log(string.concat(tag, " NET PROFIT vs own USDC (6dp)"), r.profitUsd6);
    }

    function _pos(bytes32 id) internal view returns (uint256 col, uint256 debt) {
        (, uint128 bsh, uint128 c) = IMorphoView(MORPHO).position(id, _solverAddr());
        (,, uint128 tba, uint128 tbs,,) = IMorphoView(MORPHO).market(id);
        col = c;
        debt = (uint256(bsh) * (uint256(tba) + 1) + (uint256(tbs) + 1e6) - 1) / (uint256(tbs) + 1e6);
    }

    address internal _solverCache;
    function _solverAddr() internal view returns (address) { return _solverCache; }

    receive() external payable {}
}

abstract contract CbBtcRound is HoldForkBase {
    function _mp() internal pure override returns (MarketParams memory) {
        return MarketParams(USDC, CBBTC, 0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9, IRM, 860000000000000000);
    }
    function _ethUsd6() internal pure override returns (uint256) { return 1_870e6; }
    function _legs() internal pure override returns (AtlasSolverV2.Leg[] memory s) {
        s = new AtlasSolverV2.Leg[](3);
        s[0] = AtlasSolverV2.Leg(4000, _hop1(P_BTC_USDC_AERO, USDC));
        s[1] = AtlasSolverV2.Leg(3000, _hop1(P_BTC_USDC_UNI, USDC));
        s[2] = AtlasSolverV2.Leg(0, _hop2(P_BTC_WETH_UNI, WETH, P_WETH_USDC_005, USDC));
    }
}

contract AtlasSolverV2Hold57379618 is CbBtcRound {
    // cbBTC/USDC, winner 0xed989ee2 8.246 ETH, 20 liquidations, $377k repaid
    function _tx() internal pure override returns (bytes32) { return 0x5420ed14c4d4ebb730495eff6b6ca674bee87f1211b0200e3ef81f7ce9e136d1; }
    function _gasPrice() internal pure override returns (uint256) { return 0x37e71c6ed; }
    function _file() internal pure override returns (string memory) { return "foundry/data/atlas_57379618_metacall.hex"; }
    function _borrowers() internal pure override returns (address[] memory) { return _b57379618(); }
    function test_H1_win_and_unwind() public {
        Res memory r = _run(10_100, 150_000e6, 5, "H1");
        require(r.won, "HOLD did not win at winner+1%");
    }
    function _b57379618() internal pure returns (address[] memory b) {
        b = new address[](20);
        b[0] = 0xb9A97443Aff58468cAf2e2b58a3aBde5B6Db9da1;
        b[1] = 0x0404e781405b4935fc1cB1EdF8C78A768FA9C2f6;
        b[2] = 0x1b5f91B79F7F6887fcf42e2146CEB124B391cDBf;
        b[3] = 0x7af28fb6195217c728184EfCC554B18aD2a11a44;
        b[4] = 0x6c2A9a8BbC957aE43415BE3492DD05e47fc209d1;
        b[5] = 0x4663CCF8c0108eBCB1cF2283626f987C1382d0b3;
        b[6] = 0xc2D82d1A6025dc91e125bCBd65eF0eFD03593193;
        b[7] = 0x5B86ac4C3B3456342E04C1a9558239cd5F2c0086;
        b[8] = 0xA2662F7A81D11C5a4efFC371EDB102aA0FE12D3d;
        b[9] = 0x4B074710C08E01F9843e4AcA7D20475175166319;
        b[10] = 0x23705668A0e96C3F811179a82149daD51dCC164A;
        b[11] = 0xC09630A1Bd1e3805aF01B279cc195CC012247CC6;
        b[12] = 0xeD36E020bc0e439cfc2253F0Fb82B420233B5818;
        b[13] = 0x088Ba8203a088288CeE839fecE509F51f8b27Eb7;
        b[14] = 0x59A7511be13bCA8290180F313cc2491666d5500d;
        b[15] = 0x6Ff6D6D4535A1A974668697D4ad7a337558250b1;
        b[16] = 0xF904Ad4a129DB3777B2785311CD882aF7FeD63e8;
        b[17] = 0x5C9a1CC15bCf5489eEe2BC1Bf02EcBF05EC51deb;
        b[18] = 0x2bF56803F87996BB5f683Dd7d481c75E70d5285b;
        b[19] = 0x364533DB92257FB52699f9ee897e7066CC83EC25;
    }
}

contract AtlasSolverV2Hold57399579 is CbBtcRound {
    // cbBTC/USDC, winner 0x91d68269 44.126 ETH, 36 liquidations, $2.14M repaid
    function _tx() internal pure override returns (bytes32) { return 0xf64ed2a6b2e8a50ec9e8bf2956937f407b1060825b9913633e5d4c6ed8dadcdb; }
    function _gasPrice() internal pure override returns (uint256) { return 0x37e6509bd; }
    function _file() internal pure override returns (string memory) { return "foundry/data/atlas_57399579_metacall.hex"; }
    function _borrowers() internal pure override returns (address[] memory) { return _b57399579(); }
    function test_H2_win_and_unwind() public {
        Res memory r = _run(10_100, 700_000e6, 10, "H2");
        require(r.won, "HOLD did not win at winner+1%");
    }
    function _b57399579() internal pure returns (address[] memory b) {
        b = new address[](36);
        b[0] = 0x64DEe823DB2A87135E58b4C37a8580AF6f10551E;
        b[1] = 0x811B4053E40873b23970f6Dcf901beC53e0FdE5b;
        b[2] = 0xFAE33055404e907bf22182eAbcf8855202eABAdc;
        b[3] = 0x1c9dC01810730e535d8055a0f4A1042185aeEf19;
        b[4] = 0xb0360DAe94ff919Fe4F94c4AD365a864ebD609C5;
        b[5] = 0x5FfBff21Ccc992B7CBA4D252A1b51d82dE2839b5;
        b[6] = 0xc06911AD27Ed0776368Bc48a487FAAB3deCa5398;
        b[7] = 0x7bd993bDE0Ce6F191CFA3550A5f682E1CB623d65;
        b[8] = 0x5E5C321efb9086e06EA24b792FBf77B34af27D88;
        b[9] = 0x36689360121C8f82cAC6dadd714E6d1D7b7a18FA;
        b[10] = 0xEF129F60C68c8aFEB58Ca23F77FEF3a8EAabb875;
        b[11] = 0x067924498fb90C13374885A5eB27Abefcf95195F;
        b[12] = 0x05F450233a0d4d4B420BcDfcDa302800867ec378;
        b[13] = 0xaef2dec8d98Ba144e12818F33695aeE39beaaaC7;
        b[14] = 0xFD74A01b55D20EFc71364815bcD1EC7C72564CD2;
        b[15] = 0x19764D69e505842bC172d598565cCE4f9aA5d51E;
        b[16] = 0xDeaCbC92b55629055f88b77d67312ee7F5857e24;
        b[17] = 0xe51412F45D51053c2039898bF4a2B8A1465717f0;
        b[18] = 0x71743e562CD04e79BEE0d118cf9367b762D438f0;
        b[19] = 0x85C795adBaA7F795008D454044e6455198A70Edb;
        b[20] = 0x68D06A9E57A9EC0db08B0DF6E0DE1e3D1E186716;
        b[21] = 0xF5A46cC0d280Dab56AB894490818819E3f9F0750;
        b[22] = 0x76f4cf02c53EEA782F3749dE5123829930983b7A;
        b[23] = 0xe2b156ea91Eb1106984EFEdcf1F01d5180C48c95;
        b[24] = 0x3859048fE68d0cA87F2FfDF0479f052b34B0526c;
        b[25] = 0xC5615c0f1c27a7DEB9D26dfdD5F43D1225F9641f;
        b[26] = 0x1Bb575a57ccAF0ab4995349D8d8bBB30C462dFa2;
        b[27] = 0xDB464D9cf0C2bE22eDD2D51E4C7ad6f62B1C23E2;
        b[28] = 0x7990D3075Fd6C61F11c1D4796254681Fb28529D1;
        b[29] = 0xfA35489d5CD22d108Ef75B13d48D74baa1688544;
        b[30] = 0xfd38D1Df188Ff3868424B04f09691CEd6196f6E9;
        b[31] = 0x3f4466C58EE931369d33c3f2d9945f897AA8DA68;
        b[32] = 0xa30E9bb765BD2Ac4656981E5218182Ae45D3241e;
        b[33] = 0xf36582074F408c1bB84C6f71443e255eEFdFb523;
        b[34] = 0x7654C291155e0cDF3884bFC23719bB59b859f6C1;
        b[35] = 0x6f665215F01b5e99FE6Ab07bb07647f126c43616;
    }
}

contract AtlasSolverV2Hold57380010 is HoldForkBase {
    // WETH/USDC, winner 0x9cbb82b9 6.708 ETH, 8 liquidations
    function _tx() internal pure override returns (bytes32) { return 0x06a161b654a5accf62cd8a74f3b472cfd4aac9160266a344b892570f3ae5b7f4; }
    function _gasPrice() internal pure override returns (uint256) { return 0x37e854d96; }
    function _file() internal pure override returns (string memory) { return "foundry/data/atlas_57380010_metacall.hex"; }
    function _borrowers() internal pure override returns (address[] memory) { return _b57380010(); }
    function _mp() internal pure override returns (MarketParams memory) {
        return MarketParams(USDC, WETH, 0xFEa2D58cEfCb9fcb597723c6bAE66fFE4193aFE4, IRM, 860000000000000000);
    }
    function _ethUsd6() internal pure override returns (uint256) { return 1_870e6; }
    function _legs() internal pure override returns (AtlasSolverV2.Leg[] memory s) {
        s = new AtlasSolverV2.Leg[](2);
        s[0] = AtlasSolverV2.Leg(5000, _hop1(P_WETH_USDC_005, USDC));
        s[1] = AtlasSolverV2.Leg(0, _hop1(P_WETH_USDC_03, USDC));
    }
    function test_H3_win_and_unwind() public {
        Res memory r = _run(10_100, 100_000e6, 4, "H3");
        require(r.won, "HOLD did not win at winner+1%");
    }
    function _b57380010() internal pure returns (address[] memory b) {
        b = new address[](8);
        b[0] = 0xF91EE5d8e7644961933f71f385d301E469eed8f0;
        b[1] = 0xB3718Af5b1a1dcC118CDb5a1F91D241B63b1e5e5;
        b[2] = 0x5bc330c4B1519AFe990C970889DC0fEE9C8dB1cC;
        b[3] = 0xf39a51004e6491Aef7b4438fa3bC4b0c7F6BD8aa;
        b[4] = 0xe324686Ad7941EAeF07b6ad52a6ae6145da35dAD;
        b[5] = 0x4E02bfA9535876D054B5d7dc27f7602B6D2d2602;
        b[6] = 0x36Cc3FBaD3675565eF049999c2E2F374A40Db5D3;
        b[7] = 0xf83Bc2D8d36C354AfD8cD350eF8A1AB9Aa0C8B2f;
    }
}
