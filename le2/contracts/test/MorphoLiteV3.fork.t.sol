// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MorphoLiteLiquidatorV3 на форке блоков пролива 03–06.12 (сессия 4): настоящий Morpho Blue и пулы, состояние — прямо
 * перед tx победителя (`createSelectFork(url, tx)` повторяет его блок до неё). Для каждого вектора
 * (`research/pour_0306_s2/fork_vectors.py`): Lite V3 от owner, наш оператор берёт ту же цель тем же маршрутом
 * (пулы победителя), `maxSeized` = изъятое победителем; затем — кусок `maxSeized / 2` на том же состоянии.
 * Меряем газ (исполнение + intrinsic 21000 + calldata) против победителя и плана (≤ 300k на ногу), прибыль owner'у.
 * Один раз — `withdrawETH` на owner `0x567E0065…` (EIP-7702 с 07.11: приём ETH — код делегата).
 *
 * Только на сервере (архивный узел, бесключевой, малыми дозами); профиль fork — EVM prague, --isolate — каждый вызов
 * отдельной tx (иначе слоты, прочитанные до замера, тёплые по EIP-2929 и газ занижен на ≈20–30k, ревью 15.12):
 *   FOUNDRY_PROFILE=fork FORK_URL=https://base-rpc.publicnode.com FORK_VECTORS=../research/pour_0306_s2/data/vectors.json \
 *     forge test --match-path test/MorphoLiteV3.fork.t.sol --isolate -vv
 * Без FORK_URL тест ничего не делает (локальный `forge test` — только моки).
 * `test_fork_gas_split` (16.12, вопрос (в) ревью): Old (размер в контракте, 94066ff) против текущей (размер от ядра);
 * обе переводят прибыль owner в выстреле. Old−New = цена «размера в контракте» (16.12: 11.4k p50). Перевод прибыли
 * (28.1k) мерили тем же тестом с вариантом «прибыль на контракте» — владелец его отклонил, вариант удалён.
 */

import {MorphoLiteLiquidatorV3, MarketParams} from "../src/MorphoLiteLiquidatorV3.sol";
import {MorphoLiteLiquidatorV3Old} from "./variants/LiteV3Old.sol";

interface VmF {
    function envOr(string calldata, string calldata) external view returns (string memory);
    function readFile(string calldata) external view returns (string memory);
    function parseJsonUint(string calldata, string calldata) external pure returns (uint256);
    function parseJsonBytes32(string calldata, string calldata) external pure returns (bytes32);
    function parseJsonAddress(string calldata, string calldata) external pure returns (address);
    function parseJsonAddressArray(string calldata, string calldata) external pure returns (address[] memory);
    function parseJsonBoolArray(string calldata, string calldata) external pure returns (bool[] memory);
    function createSelectFork(string calldata, bytes32) external returns (uint256);
    function prank(address) external;
    function startPrank(address) external;
    function stopPrank() external;
    function deal(address, uint256) external;
    function snapshotState() external returns (uint256);
    function revertToState(uint256) external returns (bool);
    function toString(uint256) external pure returns (string memory);
    function lastCallGas() external view returns (Gas memory);
}

struct Gas { uint64 gasLimit; uint64 gasTotalUsed; uint64 gasMemoryUsed; int64 gasRefunded; uint64 gasRemaining; }

library clog {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string)", s)); ok;
    }
}

interface IMorphoView {
    function idToMarketParams(bytes32) external view returns (address, address, address, address, uint256);
}

interface IPoolTokens {
    function token0() external view returns (address);
    function token1() external view returns (address);
}

interface IBal {
    function balanceOf(address) external view returns (uint256);
}

contract MorphoLiteV3ForkTest {
    VmF constant vm = VmF(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant MORPHO = 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb;
    address constant OWNER = 0x567E0065D5Dfa0B00Bd66A2A4916013Dc6d18bC6;
    address constant OP = address(0x0e2a);

    struct Run { bool ok; uint256 gas; uint256 profit; bytes4 err; uint256 seized; }

    function _s(uint256 v) internal pure returns (string memory) { return vm.toString(v); }

    function _route(address coll, address loan, address[] memory pools, bool[] memory zf1)
        internal view returns (bytes memory r, bool ok)
    {
        address tin = coll;
        r = abi.encodePacked(uint16(0), uint8(pools.length));
        for (uint256 i = 0; i < pools.length; i++) {
            address t0 = IPoolTokens(pools[i]).token0();
            address t1 = IPoolTokens(pools[i]).token1();
            address tout = zf1[i] ? t1 : t0;
            if ((zf1[i] ? t0 : t1) != tin) return (r, false);       // своп победителя не из нашей цепочки
            r = abi.encodePacked(r, pools[i], tout);
            tin = tout;
        }
        ok = tin == loan;
    }

    function _calldataGas(bytes memory d) internal pure returns (uint256 g) {
        for (uint256 i = 0; i < d.length; i++) g += d[i] == 0 ? 4 : 16;
    }

    function _try(MorphoLiteLiquidatorV3 lite, MarketParams memory mp, address b, uint256 maxSeized, bytes memory route)
        internal returns (Run memory x)
    {
        uint256 before = IBal(mp.loanToken).balanceOf(OWNER);             // прибыль — owner в выстреле
        x.seized = lite.check(mp, b, maxSeized);                         // 16.12: размер от ядра (зеркало shot_seized)
        bytes memory cd = abi.encodeCall(lite.liquidate, (mp, b, x.seized, 0, route));
        vm.prank(OP);
        (bool ok, bytes memory ret) = address(lite).call(cd);
        x.gas = vm.lastCallGas().gasTotalUsed + 21000 + _calldataGas(cd);   // исполнение вызова + intrinsic + calldata
        x.ok = ok;
        if (!ok && ret.length >= 4) x.err = bytes4(ret);
        x.profit = IBal(mp.loanToken).balanceOf(OWNER) - before;
    }

    function test_fork_vectors() public {
        string memory url = vm.envOr("FORK_URL", string(""));
        if (bytes(url).length == 0) return;
        string memory js = vm.readFile(vm.envOr("FORK_VECTORS", string("../research/pour_0306_s2/data/vectors.json")));
        uint256 n = vm.parseJsonUint(js, ".n");
        bool ethChecked;
        for (uint256 i = 0; i < n; i++) {
            string memory k = string.concat(".v[", _s(i), "]");
            vm.createSelectFork(url, vm.parseJsonBytes32(js, string.concat(k, ".tx")));
            MarketParams memory mp;
            (mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv) =
                IMorphoView(MORPHO).idToMarketParams(vm.parseJsonBytes32(js, string.concat(k, ".id")));
            (bytes memory route, bool rok) = _route(mp.collateralToken, mp.loanToken,
                vm.parseJsonAddressArray(js, string.concat(k, ".pools")), vm.parseJsonBoolArray(js, string.concat(k, ".zf1")));
            if (!rok) { clog.log(string.concat("v", _s(i), " SKIP route: swaps of winner are not coll->loan chain")); continue; }
            vm.prank(OWNER);
            MorphoLiteLiquidatorV3 lite = new MorphoLiteLiquidatorV3(MORPHO);
            vm.startPrank(OWNER);
            lite.setOperator(OP, true);
            lite.approveMorpho(mp.loanToken, true);
            vm.stopPrank();
            address b = vm.parseJsonAddress(js, string.concat(k, ".borrower"));
            uint256 seized = vm.parseJsonUint(js, string.concat(k, ".seized"));
            uint256 hops = vm.parseJsonAddressArray(js, string.concat(k, ".pools")).length;
            uint256 snap = vm.snapshotState();
            Run memory full = _try(lite, mp, b, seized, route);
            vm.revertToState(snap);
            Run memory half = _try(lite, mp, b, seized / 2, route);
            clog.log(string.concat("v", _s(i), " hops ", _s(hops), " winner_gas ", _s(vm.parseJsonUint(js, string.concat(k, ".gas"))),
                " | full ok ", full.ok ? "1" : "0", " gas ", _s(full.gas), " seized ", _s(full.seized), " profit ", _s(full.profit),
                " err ", _s(uint256(uint32(full.err))),
                " | half ok ", half.ok ? "1" : "0", " gas ", _s(half.gas), " seized ", _s(half.seized), " profit ", _s(half.profit),
                " err ", _s(uint256(uint32(half.err)))));
            if (!ethChecked) {
                ethChecked = true;
                vm.deal(address(lite), 0.01 ether);
                uint256 ob = OWNER.balance;
                vm.prank(OWNER);
                (bool eok,) = address(lite).call(abi.encodeCall(lite.withdrawETH, ()));
                clog.log(string.concat("withdrawETH -> owner (EIP-7702): ok ", eok ? "1" : "0", " owner_delta_wei ",
                    _s(OWNER.balance - ob), " owner_code_len ", _s(OWNER.code.length)));
            }
        }
    }
    function _shot(address lite, MarketParams memory mp, address b, uint256 x, bytes memory route)
        internal returns (bool ok, uint256 gas)
    {
        vm.startPrank(OWNER);
        MorphoLiteLiquidatorV3(lite).setOperator(OP, true);
        MorphoLiteLiquidatorV3(lite).approveMorpho(mp.loanToken, true);
        vm.stopPrank();
        bytes memory cd = abi.encodeWithSelector(MorphoLiteLiquidatorV3.liquidate.selector, mp, b, x, uint256(0), route);
        vm.prank(OP);
        (ok,) = lite.call(cd);
        gas = vm.lastCallGas().gasTotalUsed + 21000 + _calldataGas(cd);
    }

    function test_fork_gas_split() public {
        string memory url = vm.envOr("FORK_URL", string(""));
        if (bytes(url).length == 0) return;
        string memory js = vm.readFile(vm.envOr("FORK_VECTORS", string("../research/pour_0306_s2/data/vectors.json")));
        uint256 n = vm.parseJsonUint(js, ".n");
        for (uint256 i = 0; i < n; i++) {
            string memory k = string.concat(".v[", _s(i), "]");
            vm.createSelectFork(url, vm.parseJsonBytes32(js, string.concat(k, ".tx")));
            MarketParams memory mp;
            (mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv) =
                IMorphoView(MORPHO).idToMarketParams(vm.parseJsonBytes32(js, string.concat(k, ".id")));
            (bytes memory route, bool rok) = _route(mp.collateralToken, mp.loanToken,
                vm.parseJsonAddressArray(js, string.concat(k, ".pools")), vm.parseJsonBoolArray(js, string.concat(k, ".zf1")));
            if (!rok) continue;
            address b = vm.parseJsonAddress(js, string.concat(k, ".borrower"));
            uint256 cap = vm.parseJsonUint(js, string.concat(k, ".seized"));
            vm.startPrank(OWNER);
            address lNew = address(new MorphoLiteLiquidatorV3(MORPHO));
            address lOld = address(new MorphoLiteLiquidatorV3Old(MORPHO));
            vm.stopPrank();
            uint256 x = MorphoLiteLiquidatorV3(lNew).check(mp, b, cap);        // размер ядра (зеркало shot_seized)
            uint256 snap = vm.snapshotState();
            (bool o1, uint256 gOld) = _shot(lOld, mp, b, cap, route);         // старая: maxSeized = cap, размер сама
            vm.revertToState(snap);
            (bool o3, uint256 gNew) = _shot(lNew, mp, b, x, route);
            vm.revertToState(snap);
            clog.log(string.concat("split v", _s(i), " ok ", o1 ? "1" : "0", o3 ? "1" : "0",
                " old ", _s(gOld), " new ", _s(gNew)));
        }
    }
}
