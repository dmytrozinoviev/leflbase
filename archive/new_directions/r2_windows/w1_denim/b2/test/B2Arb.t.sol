// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {B2Arb, IV3Pool, IERC20} from "../src/B2Arb.sol";

interface Vm {
    function deal(address who, uint256 v) external;
    function store(address target, bytes32 slot, bytes32 value) external;
    function prank(address) external;
    function expectRevert() external;
}

contract Mover {
    address t0; address t1;
    constructor(address a, address b) { t0 = a; t1 = b; }
    function move(address pool, bool zf, int256 amt) external {
        IV3Pool(pool).swap(address(this), zf, amt, zf ? 4295128740 : 1461446703485210103287273052203988822378723970341, "");
    }
    function _pay(int256 d0, int256 d1) internal {
        if (d0 > 0) IERC20(t0).transfer(msg.sender, uint256(d0));
        if (d1 > 0) IERC20(t1).transfer(msg.sender, uint256(d1));
    }
    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external { _pay(d0, d1); }
    function pancakeV3SwapCallback(int256 d0, int256 d1, bytes calldata) external { _pay(d0, d1); }
}

contract B2ArbTest {
    Vm constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant WETH = 0x4200000000000000000000000000000000000006;
    address constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address constant A = 0x72AB388E2E2F6FaceF59E3C3FA2C4E29011c2D38; // pancake3 0.01%
    address constant B = 0xb4CB800910B228ED3d0834cF79D697127BBB00e5; // uniswap3 0.01%

    function _fund(address who) internal {
        // WETH balanceOf slot 3 (mapping), USDC balances slot 9
        vm.store(WETH, keccak256(abi.encode(who, uint256(3))), bytes32(uint256(1000 ether)));
        vm.store(USDC, keccak256(abi.encode(who, uint256(9))), bytes32(uint256(5_000_000e6)));
    }

    function _run(bool pushUp, bool onA) internal returns (uint256 profit, address tIn) {
        address[] memory cs = new address[](0);
        B2Arb x = new B2Arb(cs);
        Mover m = new Mover(WETH, USDC);
        _fund(address(m));
        address moved = onA ? A : B;
        // pushUp: price (USDC per WETH) up on `moved` → buy WETH with USDC (zf=false)
        m.move(moved, !pushUp, pushUp ? int256(20_000e6) : int256(12 ether));
        uint160 sa = x.sqrtOf(A); uint160 sb = x.sqrtOf(B);
        bool zf = sa > sb;                       // A expensive → sell token0 (WETH) on A
        tIn = zf ? WETH : USDC;
        uint256 b0 = IERC20(tIn).balanceOf(address(x));
        x.arb(A, B, WETH, USDC, zf, zf ? 50 ether : 100_000e6, zf ? 1_000_100 : 999_900, 0);
        profit = IERC20(tIn).balanceOf(address(x)) - b0;
        require(profit > 0, "no profit");
        // after arb: prices close
        uint160 sa2 = x.sqrtOf(A); uint160 sb2 = x.sqrtOf(B);
        uint256 gap = sa2 > sb2 ? uint256(sa2 - sb2) * 1e6 / sb2 : uint256(sb2 - sa2) * 1e6 / sb2;
        emit Gap(gap, gasleft());
    }

    event Gap(uint256 gapPpm, uint256 g);
    event Res(string what, uint256 profit, address tok);

    function testUpA() public { (uint256 p, address t) = _run(true, true); emit Res("upA", p, t); }
    function testDownA() public { (uint256 p, address t) = _run(false, true); emit Res("downA", p, t); }
    function testUpB() public { (uint256 p, address t) = _run(true, false); emit Res("upB", p, t); }
    function testDownB() public { (uint256 p, address t) = _run(false, false); emit Res("downB", p, t); }

    function testMinProfitReverts() public {
        address[] memory cs = new address[](0);
        B2Arb x = new B2Arb(cs);
        Mover m = new Mover(WETH, USDC);
        _fund(address(m));
        m.move(A, false, int256(200_000e6));
        vm.expectRevert();
        x.arb(A, B, WETH, USDC, true, 50 ether, 1_000_100, 1000 ether);
    }

    function testNotCaller() public {
        address[] memory cs = new address[](0);
        B2Arb x = new B2Arb(cs);
        vm.prank(address(0xBEEF));
        vm.expectRevert();
        x.arb(A, B, WETH, USDC, true, 1 ether, 1_000_100, 0);
    }
}
