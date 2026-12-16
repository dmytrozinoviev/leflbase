// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * MorphoLiteLiquidatorV3 на моках (сессия 4, без сети): размер от ядра (16.12; `check` — зеркало `shot_seized`,
 * в т.ч. при цене ниже цены размера и процентах), прибыль копится на контракте и не продаётся следующим выстрелом,
 * вывод owner'ом, ProfitTooLow, маршрут (доли ног, два хопа, BadHop), права и колбэки, 0 → BatchSkipped, здоровая
 * позиция → откат внутри Morpho.
 * Мок Morpho повторяет математику Morpho Blue `liquidate` (seizedAssets | repaidShares → repaidAssets, колбэк, затем
 * transferFrom); сверка с настоящим Morpho — форк-тест на блоках пролива 03–06.12 (с сервера).
 *
 *   forge test -vv
 */

import {MorphoLiteLiquidatorV3, MarketParams} from "../src/MorphoLiteLiquidatorV3.sol";

interface Vm {
    function prank(address) external;
    function expectRevert(bytes4) external;
    function expectRevert() external;
    function deal(address, uint256) external;
}

library console {
    address constant CONSOLE = 0x000000000000000000636F6e736F6c652e6c6f67;
    function log(string memory s, uint256 v) internal view {
        (bool ok,) = CONSOLE.staticcall(abi.encodeWithSignature("log(string,uint256)", s, v)); ok;
    }
}

contract Token {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    function mint(address to, uint256 a) external { balanceOf[to] += a; }
    function transfer(address to, uint256 a) external returns (bool) {
        balanceOf[msg.sender] -= a; balanceOf[to] += a; return true;
    }
    function approve(address s, uint256 a) external returns (bool) { allowance[msg.sender][s] = a; return true; }
    function transferFrom(address f, address t, uint256 a) external returns (bool) {
        allowance[f][msg.sender] -= a; balanceOf[f] -= a; balanceOf[t] += a; return true;
    }
}

contract Oracle {
    uint256 public price;
    function set(uint256 p) external { price = p; }
}

interface ILiqCallback { function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external; }
interface ISwapCallback { function uniswapV3SwapCallback(int256, int256, bytes calldata) external; }

/// Morpho Blue в объёме liquidate: позиции, итоги рынка, extSloads по настоящей раскладке слотов.
contract MockMorpho {
    uint256 constant WAD = 1e18;
    uint256 constant SCALE = 1e36;
    uint256 constant VS = 1e6;
    uint256 constant VA = 1;
    mapping(bytes32 => bytes32) public word;
    mapping(bytes32 => uint128[2]) public totals;          // id → [totalBorrowAssets, totalBorrowShares]

    function slotOf(bytes32 id, address b) public pure returns (bytes32) {
        return bytes32(uint256(keccak256(abi.encode(b, keccak256(abi.encode(id, uint256(2)))))) + 1);
    }
    function setPosition(bytes32 id, address b, uint256 bs, uint256 col) public {
        word[slotOf(id, b)] = bytes32((col << 128) | bs);
    }
    function position(bytes32 id, address b) public view returns (uint256 bs, uint256 col) {
        uint256 v = uint256(word[slotOf(id, b)]);
        return (uint128(v), v >> 128);
    }
    function setTotals(bytes32 id, uint128 tba, uint128 tbs) external { totals[id] = [tba, tbs]; }
    function market(bytes32 id) external view returns (uint128, uint128, uint128, uint128, uint128, uint128) {
        return (0, 0, totals[id][0], totals[id][1], 0, 0);
    }
    function extSloads(bytes32[] calldata s) external view returns (bytes32[] memory r) {
        r = new bytes32[](s.length);
        for (uint256 i; i < s.length; ++i) r[i] = word[s[i]];
    }
    function _mdu(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return (x * y + d - 1) / d; }
    function _mdd(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return x * y / d; }

    function liquidate(MarketParams calldata mp, address b, uint256 seized, uint256 shares, bytes calldata data)
        external returns (uint256, uint256)
    {
        require((seized == 0) != (shares == 0), "exactly one zero");
        bytes32 id = keccak256(abi.encode(mp));
        uint256 price = Oracle(mp.oracle).price();
        (uint256 bs, uint256 col) = position(id, b);
        uint256 tba = totals[id][0];
        uint256 tbs = totals[id][1];
        uint256 borrowed = _mdu(bs, tba + VA, tbs + VS);
        require(_mdd(_mdd(col, price, SCALE), mp.lltv, WAD) < borrowed, "healthy");
        uint256 lif = WAD * WAD / (WAD - 0.3e18 * (WAD - mp.lltv) / WAD);
        if (lif > 1.15e18) lif = 1.15e18;
        if (seized > 0) {
            uint256 quoted = _mdu(seized, price, SCALE);
            shares = _mdu(_mdu(quoted, WAD, lif), tbs + VS, tba + VA);          // wDivUp → toSharesUp
        } else {
            seized = _mdd(_mdd(_mdd(shares, tba + VA, tbs + VS), lif, WAD), SCALE, price);
        }
        uint256 repaid = _mdu(shares, tba + VA, tbs + VS);                    // toAssetsUp
        setPosition(id, b, bs - shares, col - seized);                         // underflow = как в Morpho
        totals[id] = [uint128(tba - repaid), uint128(tbs - shares)];
        Token(mp.collateralToken).transfer(msg.sender, seized);
        if (data.length > 0) ILiqCallback(msg.sender).onMorphoLiquidate(repaid, data);
        Token(mp.loanToken).transferFrom(msg.sender, address(this), repaid);
        return (seized, repaid);
    }
}

/// V3-пул с фиксированным курсом: out = in × num / den (в единицах токенов), оплата — через колбэк.
contract MockPool {
    address public token0;
    address public token1;
    uint256 num0to1; uint256 den0to1;
    constructor(address a, address b, uint256 num, uint256 den) {
        // курс задаётся «a → b»; храним как token0 → token1
        (token0, token1) = a < b ? (a, b) : (b, a);
        (num0to1, den0to1) = a < b ? (num, den) : (den, num);
    }
    function swap(address to, bool z, int256 amt, uint160, bytes calldata data) external returns (int256, int256) {
        uint256 inA = uint256(amt);
        uint256 out = z ? inA * num0to1 / den0to1 : inA * den0to1 / num0to1;
        (address tin, address tout) = z ? (token0, token1) : (token1, token0);
        uint256 before = Token(tin).balanceOf(address(this));
        Token(tout).transfer(to, out);
        (int256 a0, int256 a1) = z ? (int256(inA), -int256(out)) : (-int256(out), int256(inA));
        ISwapCallback(msg.sender).uniswapV3SwapCallback(a0, a1, data);
        require(Token(tin).balanceOf(address(this)) >= before + inA, "not paid");
        return (a0, a1);
    }
}

contract MorphoLiteV3Test {
    Vm constant vm = Vm(0x7109709ECfa91a80626fF3989D68f67F5b1DD12D);

    MockMorpho morpho;
    Token btc;      // залог, 8 знаков
    Token usdc;     // долг, 6 знаков
    Token weth;     // промежуточный, 18 знаков
    Oracle oracle;
    MockPool pBtcUsdc;
    MockPool pBtcWeth;
    MockPool pWethUsdc;
    MorphoLiteLiquidatorV3 lite;
    MarketParams mp;
    bytes32 id;
    address constant B = address(0xB0B);
    address constant OP = address(0x0FE);

    uint256 constant PX = 55_000e6 * 1e36 / 1e8;     // 1 BTC = $55k в масштабе Morpho (заём за залог)

    event BatchLiquidated(bytes32 indexed, uint256, uint256, uint256, uint256, uint256);

    function setUp() public {
        morpho = new MockMorpho();
        btc = new Token();
        usdc = new Token();
        weth = new Token();
        oracle = new Oracle();
        oracle.set(PX);
        mp = MarketParams(address(usdc), address(btc), address(oracle), address(0x1), 0.86e18);
        id = keccak256(abi.encode(mp));
        // долг 50 000 USDC (shares = assets × 1e6, как у Morpho на старте), залог 1 BTC: при $55k HF < 1
        morpho.setTotals(id, 1_000_000e6, 1_000_000e6 * 1e6);
        morpho.setPosition(id, B, 50_000e6 * 1e6, 1e8);
        btc.mint(address(morpho), 10e8);
        // пулы: BTC→USDC по $55k − 0.1%, BTC→WETH 1:20, WETH→USDC по $2 745 (≈ −0.2% к прямому)
        pBtcUsdc = new MockPool(address(btc), address(usdc), 54_945e6, 1e8);
        pBtcWeth = new MockPool(address(btc), address(weth), 20e18, 1e8);
        pWethUsdc = new MockPool(address(weth), address(usdc), 2_745e6, 1e18);
        usdc.mint(address(pBtcUsdc), 10_000_000e6);
        weth.mint(address(pBtcWeth), 1_000e18);
        usdc.mint(address(pWethUsdc), 10_000_000e6);
        lite = new MorphoLiteLiquidatorV3(address(morpho));
        lite.setOperator(OP, true);
        lite.approveMorpho(address(usdc), true);
    }

    function _route1(address pool) internal view returns (bytes memory) {
        return abi.encodePacked(uint16(0), uint8(1), pool, address(usdc));
    }

    function _eq(uint256 a, uint256 b, string memory what) internal pure {
        require(a == b, what);
    }

    // ── размер ─────────────────────────────────────────────────────────────────────────────────────

    uint256 constant KEEP = 1e18 - 0.002e18;          // seizedAssets от ядра: × (1 − SAFETY)

    function _full() internal view returns (uint256) { return lite.check(mp, B, 0); }

    function test_full_repay_profit_kept_then_withdrawn() public {
        uint256 s0 = _full();
        require(s0 > 0.9e8 && s0 < 0.96e8, "full seize x (1 - SAFETY) ~0.95 BTC");
        uint256 before = usdc.balanceOf(address(this));
        vm.prank(OP);
        uint256 g = gasleft();
        lite.liquidate(mp, B, s0, 1e6, _route1(address(pBtcUsdc)));
        console.log("gas full, one V3 leg (mocks)", g - gasleft());
        (uint256 bs, uint256 col) = morpho.position(id, B);
        _eq(col, 1e8 - s0, "seized exactly what the engine passed");
        require(bs > 0 && bs < 50_000e6 * 1e6 / 400, "debt dust <= 0.25% (by seized, not by shares)");
        _eq(usdc.balanceOf(address(this)), before, "no transfer to the owner in the shot (16.12)");
        uint256 profit = usdc.balanceOf(address(lite));                 // прибыль лежит на контракте
        console.log("profit USDC (6 dec)", profit);
        require(profit > 2_000e6 && profit < 2_200e6, "profit ~ LIF premium - pool fee");
        _eq(btc.balanceOf(address(lite)), 0, "no collateral dust");
        lite.withdraw(address(usdc), 0);                                // owner = этот тест (деплоил)
        _eq(usdc.balanceOf(address(this)) - before, profit, "owner takes the kept profit");
        _eq(usdc.balanceOf(address(lite)), 0, "withdraw all");
    }

    function test_max_seized_takes_a_piece() public {
        uint256 cap = 0.3e8;
        _eq(lite.check(mp, B, cap), cap, "piece below full: as is");
        vm.prank(OP);
        lite.liquidate(mp, B, cap, 0, _route1(address(pBtcUsdc)));
        (uint256 bs, uint256 col) = morpho.position(id, B);
        _eq(col, 1e8 - cap, "borrower keeps the rest of collateral");
        // погашено ≈ 0.3 × 55 000 / LIF(1.0438) ≈ 15 807 USDC
        uint256 left = bs / 1e6;
        require(left > 34_100e6 && left < 34_300e6, "debt left ~34.2k");
    }

    function test_max_seized_above_position_is_full() public view {
        _eq(lite.check(mp, B, 5e8), _full(), "cap above: full x (1 - SAFETY)");
    }

    function test_collateral_bound() public {
        address c = address(0xC0C);
        morpho.setPosition(id, c, 50_000e6 * 1e6, 0.9e8);               // залог $49.5k < долг × LIF
        _eq(lite.check(mp, c, 0), 0.9e8 * KEEP / 1e18, "seize collateral x (1 - SAFETY)");
        _eq(lite.check(mp, c, 0.5e8), 0.5e8, "cap below collateral-bound size");
    }

    /// 16.12: размер от ядра при цене исполнения НИЖЕ цены размера (заранее) и с процентами — Morpho списывает
    /// меньше долей, переполнения нет: полный кусок, посчитанный по цене $55k, проходит при $50k и +0.2% процентов.
    function test_engine_size_survives_lower_price_and_interest() public {
        uint256 s0 = _full();
        oracle.set(PX * 50 / 55);
        morpho.setTotals(id, 1_002_000e6, 1_000_000e6 * 1e6);
        MockPool p50 = new MockPool(address(btc), address(usdc), 49_950e6, 1e8);
        usdc.mint(address(p50), 10_000_000e6);
        vm.prank(OP);
        lite.liquidate(mp, B, s0, 0, _route1(address(p50)));
        (uint256 bs, uint256 col) = morpho.position(id, B);
        _eq(col, 1e8 - s0, "seized as passed");
        require(bs > 0, "debt shares left, no underflow");
    }

    function test_zero_skips_and_healthy_check_is_zero() public {
        vm.prank(OP);
        lite.liquidate(mp, B, 0, 0, _route1(address(pBtcUsdc)));       // 0 → BatchSkipped, без вызова Morpho
        (uint256 bs,) = morpho.position(id, B);
        _eq(bs, 50_000e6 * 1e6, "untouched");
        oracle.set(PX * 2);
        _eq(lite.check(mp, B, 0.3e8), 0, "healthy: 0 even with cap");
    }

    /// 16.12: здоровую позицию контракт больше не проверяет — откат внутри Morpho (газ платится). В бою такую tx не
    /// пускают условия раунда validity tx; тест фиксирует поведение.
    function test_healthy_reverts_in_morpho() public {
        uint256 s0 = _full();
        oracle.set(PX * 2);
        vm.prank(OP);
        vm.expectRevert();
        lite.liquidate(mp, B, s0, 0, _route1(address(pBtcUsdc)));
    }

    // ── прибыль и маршрут ──────────────────────────────────────────────────────────────────────────

    function test_profit_too_low_reverts() public {
        MockPool bad = new MockPool(address(btc), address(usdc), 50_000e6, 1e8);   // пул на 9% ниже оракула
        usdc.mint(address(bad), 10_000_000e6);
        uint256 s0 = _full();
        vm.prank(OP);
        vm.expectRevert();
        lite.liquidate(mp, B, s0, 0, _route1(address(bad)));
    }

    function test_min_profit_enforced() public {
        uint256 s0 = _full();
        vm.prank(OP);
        vm.expectRevert();
        lite.liquidate(mp, B, s0, 3_000e6, _route1(address(pBtcUsdc)));    // прибыль ≈ 2.1k < 3k
    }

    function test_two_legs_and_two_hops() public {
        bytes memory route = abi.encodePacked(
            uint16(5000), uint8(1), address(pBtcUsdc), address(usdc),                              // 50% прямо
            uint16(0), uint8(2), address(pBtcWeth), address(weth), address(pWethUsdc), address(usdc)   // остаток через WETH
        );
        uint256 before = usdc.balanceOf(address(this));
        uint256 s0 = _full();
        vm.prank(OP);
        uint256 g = gasleft();
        lite.liquidate(mp, B, s0, 1e6, route);
        console.log("gas two legs, 3 swaps (mocks)", g - gasleft());
        require(usdc.balanceOf(address(lite)) > 0 && usdc.balanceOf(address(this)) == before, "profit kept");
        _eq(btc.balanceOf(address(lite)), 0, "all collateral sold");
        _eq(weth.balanceOf(address(lite)), 0, "no WETH dust");
    }

    function test_bad_hop_reverts() public {
        bytes memory route = abi.encodePacked(uint16(0), uint8(1), address(pBtcWeth), address(weth));
        uint256 s0 = _full();
        vm.prank(OP);
        vm.expectRevert(MorphoLiteLiquidatorV3.BadHop.selector);
        lite.liquidate(mp, B, s0, 0, route);
    }

    function test_collateral_bound_piece_leaves_collateral() public {
        address c = address(0xC0C);
        morpho.setPosition(id, c, 50_000e6 * 1e6, 0.9e8);
        vm.prank(OP);
        lite.liquidate(mp, c, 0.5e8, 0, _route1(address(pBtcUsdc)));
        (uint256 bs, uint256 col) = morpho.position(id, c);
        _eq(col, 0.4e8, "piece of a collateral-bound position");
        require(bs > 0, "no bad debt: debt remains with collateral");
    }

    /// 16.12: прибыль копится; токен займа одного рынка — залог другого. Лежащий на контракте BTC (прибыль рынка с
    /// займом в BTC) не продаётся выстрелом по рынку с залогом BTC: продаётся только изъятое в этом вызове.
    function test_kept_balance_of_collateral_token_is_not_sold() public {
        btc.mint(address(lite), 2e8);                                   // «прибыль» в BTC с другого рынка
        uint256 poolBtc = btc.balanceOf(address(pBtcUsdc));
        uint256 s0 = _full();
        vm.prank(OP);
        lite.liquidate(mp, B, s0, 1e6, _route1(address(pBtcUsdc)));
        _eq(btc.balanceOf(address(lite)), 2e8, "kept BTC untouched");
        (, uint256 col) = morpho.position(id, B);
        _eq(btc.balanceOf(address(pBtcUsdc)) - poolBtc, 1e8 - col, "pool got exactly the seized collateral");
    }

    function test_withdraw_eth_reverts_when_owner_refuses() public {
        vm.deal(address(lite), 1 ether);                              // owner = этот тест, receive() нет
        vm.expectRevert(MorphoLiteLiquidatorV3.EthSendFailed.selector);
        lite.withdrawETH();
    }

    // ── права и колбэки ────────────────────────────────────────────────────────────────────────────

    function test_only_operator() public {
        vm.prank(address(0xBAD));
        vm.expectRevert(MorphoLiteLiquidatorV3.NotOperator.selector);
        lite.liquidate(mp, B, 0, 0, _route1(address(pBtcUsdc)));
    }

    function test_only_owner_admin() public {
        vm.prank(OP);
        vm.expectRevert(MorphoLiteLiquidatorV3.NotOwner.selector);
        lite.setOperator(address(0xBAD), true);
    }

    function test_morpho_callback_only_inside_our_call() public {
        vm.prank(address(morpho));
        vm.expectRevert(MorphoLiteLiquidatorV3.BadCallback.selector);
        lite.onMorphoLiquidate(1, abi.encodePacked(address(btc), address(usdc), uint256(0)));
        vm.expectRevert(MorphoLiteLiquidatorV3.BadCallback.selector);
        lite.onMorphoLiquidate(1, abi.encodePacked(address(btc), address(usdc), uint256(0)));
    }

    function test_swap_callback_only_expected_pool() public {
        btc.mint(address(lite), 1e8);
        vm.prank(address(pBtcUsdc));
        vm.expectRevert(MorphoLiteLiquidatorV3.BadCallback.selector);
        lite.uniswapV3SwapCallback(int256(1e8), 0, abi.encode(address(btc)));
    }
}
