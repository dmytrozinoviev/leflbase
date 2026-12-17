// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * Калибровка газа ноги роутера (3б, 17.12): газ вызова пула `swap` с колбэком (и gauge у SlipStream) против числа
 * пересечённых инициализированных тиков — по площадкам, на форке свежего блока. Модель роутера `dex/router.py`
 * `GAS_HOP`: газ = a + b·тики; uniswap и slipstreamN сняты реплеем пролива (G18), pancake (n=2) и старые slipstream* —
 * этим тестом. Контроль метода — uniswap и slipstreamN против G18.
 *
 * Для каждого пула и доли f из FRACS: снимок → пул сам отдаёт пробе f своего баланса входного токена (prank, отдельная
 * tx) → проба зовёт `swap` (exact input, без предела цены) и меряет gasleft вокруг него → откат снимка. Тики до/после —
 * отдельными вызовами (`--isolate`: каждый вызов — своя tx, пул в замере холодный, как в выстреле). Пересечённые тики —
 * инициализированные между тиком до и после (по tickBitmap).
 *
 * Только с сервера (бесключевой узел, малыми дозами); на цепь ничего не шлём:
 *   FOUNDRY_PROFILE=fork FORK_URL=… GASHOP_POOLS=../research/gas_hop/pools.json \
 *     forge test --match-path test/GasHop.fork.t.sol --isolate -vv
 * Вывод — строки `GASHOP venue pool dir frac gas ticks t0 t1 spacing` → `research/gas_hop/fit.py` (17.12 вечер: t0/t1/spacing —
 * сдвиг цены и число слов битовой карты, которые прошёл своп: газ растёт с объёмом при тех же тиках). Без FORK_URL тест
 * ничего не делает.
 */

interface VmG {
    function envOr(string calldata, string calldata) external view returns (string memory);
    function envOr(string calldata, uint256) external view returns (uint256);
    function readFile(string calldata) external view returns (string memory);
    function parseJsonAddressArray(string calldata, string calldata) external pure returns (address[] memory);
    function parseJsonStringArray(string calldata, string calldata) external pure returns (string[] memory);
    function createSelectFork(string calldata, uint256) external returns (uint256);
    function createSelectFork(string calldata) external returns (uint256);
    function prank(address) external;
    function snapshotState() external returns (uint256);
    function revertToState(uint256) external returns (bool);
    function toString(uint256) external pure returns (string memory);
    function toString(int256) external pure returns (string memory);
    function toString(address) external pure returns (string memory);
}

library glog {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string)", s)); ok;
    }
}

interface IERC20G {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
}

interface IPoolG {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function tickSpacing() external view returns (int24);
    function tickBitmap(int16) external view returns (uint256);
    function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256);
}

contract SwapProbe {
    uint160 constant MIN_P = 4295128740;
    uint160 constant MAX_P = 1461446703485210103287273052203988822378723970341;
    address pool;

    function swap(address p, bool zeroForOne, uint256 amount) external returns (uint256 used) {
        pool = p;
        uint256 g0 = gasleft();
        IPoolG(p).swap(address(this), zeroForOne, int256(amount), zeroForOne ? MIN_P : MAX_P, abi.encode(zeroForOne));
        used = g0 - gasleft();
    }

    function _pay(int256 a0, int256 a1, bytes calldata data) internal {
        require(msg.sender == pool, "pool");
        bool zeroForOne = abi.decode(data, (bool));
        if (zeroForOne) IERC20G(IPoolG(msg.sender).token0()).transfer(msg.sender, uint256(a0));
        else IERC20G(IPoolG(msg.sender).token1()).transfer(msg.sender, uint256(a1));
    }

    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata d) external { _pay(a0, a1, d); }
    function pancakeV3SwapCallback(int256 a0, int256 a1, bytes calldata d) external { _pay(a0, a1, d); }
}

contract GasHopFork {
    VmG constant vm = VmG(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256[6] FRACS_BP = [uint256(5), 20, 50, 100, 300, 1000];  // доля баланса входного токена пула, б.п.

    function _tick(address p) internal view returns (int24 t) {
        (bool ok, bytes memory r) = p.staticcall(abi.encodeWithSignature("slot0()"));
        require(ok && r.length >= 64, "slot0");
        (, t) = abi.decode(r, (uint160, int24));
    }

    /// Инициализированные тики t, пересечённые при движении from → to (вниз: to < t ≤ from; вверх: from < t ≤ to).
    function _crossed(address p, int24 from, int24 to) internal view returns (uint256 n) {
        int24 sp = IPoolG(p).tickSpacing();
        int24 lo = from < to ? from : to;
        int24 hi = from < to ? to : from;
        for (int24 c = _floor(lo, sp) + sp; c <= hi; ) {             // кандидаты (lo, hi], кратные sp
            int24 comp = c / sp;
            int16 w = int16(comp >> 8);                               // >> — арифметический: пол и для отрицательных
            uint256 bits = IPoolG(p).tickBitmap(w);
            uint8 b = uint8(uint24(comp - int24(w) * 256));
            if (bits == 0) {                                          // пустое слово — прыжок к следующему
                c = (int24(w) + 1) * 256 * sp;
                continue;
            }
            if ((bits >> b) & 1 == 1) n++;
            c += sp;
            if (n > 5000) break;
        }
    }

    function _floor(int24 t, int24 sp) internal pure returns (int24) {
        int24 q = t / sp;
        if (t < 0 && t % sp != 0) q--;
        return q * sp;
    }

    function test_gas_hop() external {
        string memory url = vm.envOr("FORK_URL", string(""));
        if (bytes(url).length == 0) return;
        uint256 blk = vm.envOr("FORK_BLOCK", uint256(0));
        if (blk == 0) vm.createSelectFork(url); else vm.createSelectFork(url, blk);
        string memory js = vm.readFile(vm.envOr("GASHOP_POOLS", string("../research/gas_hop/pools.json")));
        address[] memory pools = vm.parseJsonAddressArray(js, ".pools");
        string[] memory venues = vm.parseJsonStringArray(js, ".venues");
        SwapProbe probe = new SwapProbe();
        for (uint256 i = 0; i < pools.length; i++) {
            address p = pools[i];
            for (uint256 dir = 0; dir < 2; dir++) {
                bool zeroForOne = dir == 0;
                address tin = zeroForOne ? IPoolG(p).token0() : IPoolG(p).token1();
                uint256 bal = IERC20G(tin).balanceOf(p);
                if (bal == 0) continue;
                int24 t0 = _tick(p);
                for (uint256 k = 0; k < FRACS_BP.length; k++) {
                    uint256 amt = bal * FRACS_BP[k] / 10000;
                    if (amt == 0) continue;
                    uint256 snap = vm.snapshotState();
                    vm.prank(p);
                    try IERC20G(tin).transfer(address(probe), amt) returns (bool) {} catch { vm.revertToState(snap); continue; }
                    try probe.swap(p, zeroForOne, amt) returns (uint256 used) {
                        int24 t1 = _tick(p);
                        uint256 n = _crossed(p, t0, t1);
                        glog.log(string.concat("GASHOP ", venues[i], " ", vm.toString(p), " ", vm.toString(dir), " ",
                                               vm.toString(FRACS_BP[k]), " ", vm.toString(used), " ", vm.toString(n), " ",
                                               vm.toString(int256(t0)), " ", vm.toString(int256(t1)), " ",
                                               vm.toString(int256(IPoolG(p).tickSpacing()))));
                    } catch {
                        glog.log(string.concat("GASHOP_FAIL ", venues[i], " ", vm.toString(p), " ", vm.toString(dir), " ",
                                               vm.toString(FRACS_BP[k])));
                    }
                    vm.revertToState(snap);
                }
            }
        }
    }
}
