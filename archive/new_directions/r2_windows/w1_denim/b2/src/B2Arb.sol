// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// W1 B2 (20.11.2026): two-pool v3-style arb without inventory, fired by a standing validity tx.
/// arb(): swap on pool A toward B's current price (limit computed on-chain from B.slot0), pay A inside its
/// callback with the output of an exact-input swap on B. Reverts unless tokenIn left over >= minProfit.
/// Profit stays here; withdraw() by owner only. Works with Uniswap v3 and Pancake v3 callbacks.
interface IV3Pool {
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96, bytes calldata data)
        external returns (int256 amount0, int256 amount1);
}

interface IERC20 {
    function transfer(address to, uint256 v) external returns (bool);
    function balanceOf(address a) external view returns (uint256);
}

contract B2Arb {
    uint160 internal constant MIN_SQRT = 4295128739 + 1;
    uint160 internal constant MAX_SQRT = 1461446703485210103287273052203988822378723970342 - 1;

    address public immutable owner;
    mapping(address => bool) public caller;

    address transient expect;   // pool whose callback we accept right now
    address transient poolB;
    address transient tIn;      // tokenIn of A (profit token)
    address transient tOut;     // tokenOut of A (= tokenIn of B)
    bool transient zfA;
    uint256 transient minP;

    error NotCaller();
    error BadCallback();
    error NoProfit(uint256 got, uint256 owed);

    constructor(address[] memory callers) {
        owner = msg.sender;
        caller[msg.sender] = true;
        for (uint256 i; i < callers.length; i++) caller[callers[i]] = true;
    }

    function setCaller(address c, bool on) external {
        if (msg.sender != owner) revert NotCaller();
        caller[c] = on;
    }

    function sqrtOf(address pool) public view returns (uint160 s) {
        (bool ok, bytes memory r) = pool.staticcall(abi.encodeWithSignature("slot0()"));
        require(ok && r.length >= 32, "slot0");
        s = uint160(uint256(bytes32(r)));
    }

    function liqOf(address pool) public view returns (uint256 l) {
        (bool ok, bytes memory r) = pool.staticcall(abi.encodeWithSignature("liquidity()"));
        require(ok && r.length >= 32, "liq");
        l = uint256(bytes32(r));
    }

    /// zf: direction on A (true = sell token0 on A, i.e. A's price is above B's).
    /// kPpm: A's sqrt-price limit = sqrtB * kPpm / 1e6 (≈ 1e6 ± half the fee sum, so A stops at B's price net of fees).
    function arb(address A, address B, address t0, address t1, bool zf, uint256 maxIn, uint256 kPpm, uint256 minProfit)
        external
    {
        if (!caller[msg.sender]) revert NotCaller();
        // stop A where both pools meet: in-tick constant-L split → weighted mean of sqrtA and fee-adjusted sqrtB
        uint256 sb = uint256(sqrtOf(B)) * kPpm / 1e6;
        uint256 la = liqOf(A);
        uint256 lb = liqOf(B);
        uint160 lim = uint160((la * uint256(sqrtOf(A)) + lb * sb) / (la + lb));
        expect = A;
        poolB = B;
        zfA = zf;
        (tIn, tOut) = zf ? (t0, t1) : (t1, t0);
        minP = minProfit;
        IV3Pool(A).swap(address(this), zf, int256(maxIn), lim, "");
        expect = address(0);
    }

    function _cb(int256 d0, int256 d1) internal {
        address p = expect;
        if (msg.sender != p || p == address(0)) revert BadCallback();
        bool zf = zfA;
        if (p != poolB) {
            // callback of A: we owe tokenIn, received tokenOut
            uint256 owed = uint256(zf ? d0 : d1);
            uint256 got = uint256(-(zf ? d1 : d0));
            address A = p;
            expect = poolB;
            (int256 b0, int256 b1) = IV3Pool(poolB).swap(address(this), !zf, int256(got), zf ? MAX_SQRT : MIN_SQRT, "");
            uint256 back = uint256(-(zf ? b0 : b1));
            if (back < owed + minP) revert NoProfit(back, owed);
            expect = A;
            require(IERC20(tIn).transfer(A, owed), "payA");
        } else {
            // callback of B: pay B tokenOut of A (B's input)
            uint256 owe = uint256(zf ? d1 : d0);
            require(IERC20(tOut).transfer(p, owe), "payB");
            expect = address(0);
        }
    }

    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external { _cb(d0, d1); }
    function pancakeV3SwapCallback(int256 d0, int256 d1, bytes calldata) external { _cb(d0, d1); }

    function withdraw(address token, address to) external {
        if (msg.sender != owner) revert NotCaller();
        uint256 b = IERC20(token).balanceOf(address(this));
        if (b > 0) require(IERC20(token).transfer(to, b), "wd");
    }
}
