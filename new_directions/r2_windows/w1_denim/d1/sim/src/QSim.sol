// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @notice eth_call-only multi-hop quoter for the W1 D1 paper detector. Placed at a dummy address via state override.
/// For every amount: runs the hops in order (distinct pools → independent state) and returns the final output.
/// kind 0 — Uniswap-v3-like pool (Uniswap v3, PancakeSwap v3, Aerodrome Slipstream): pool.swap → callback reverts with
///          (amountIn used, amountOut); a partial fill (price limit reached) returns 0.
/// kind 1 — Solidly pool (Aerodrome v2): pool.getAmountOut(amountIn, tokenIn) (fee included).
/// kind 2 — Uniswap-v2 pair: reserves, fee feeBps.
/// kind 3 — Uniswap v4 pool (D1b): PoolManager.unlock → unlockCallback → swap exact-in → revert (used, out).
///          pool = hooks, tokenIn/tokenOut = currencies (0x0 = native ETH), v4Fee/tickSpacing = PoolKey.
contract QSim {
    struct Hop {
        address pool;
        uint8 kind;
        bool zeroForOne;
        address tokenIn;
        uint16 feeBps;
        address tokenOut;
        uint24 v4Fee;
        int24 tickSpacing;
    }

    struct PoolKey {
        address currency0;
        address currency1;
        uint24 fee;
        int24 tickSpacing;
        address hooks;
    }

    struct SwapParams {
        bool zeroForOne;
        int256 amountSpecified;
        uint160 sqrtPriceLimitX96;
    }

    address internal constant PM = 0x498581fF718922c3f8e6A244956aF099B2652b2b;   // Uniswap v4 PoolManager (Base)

    uint160 internal constant MIN_SQRT = 4295128740;
    uint160 internal constant MAX_SQRT = 1461446703485210103287273052203988822378723970341;

    function quote(Hop[] calldata hops, uint256[] calldata amounts) external returns (uint256[] memory outs) {
        outs = new uint256[](amounts.length);
        for (uint256 i = 0; i < amounts.length; i++) {
            uint256 a = amounts[i];
            for (uint256 h = 0; h < hops.length && a > 0; h++) {
                a = _hop(hops[h], a);
            }
            outs[i] = a;
        }
    }

    function _hop(Hop calldata hp, uint256 a) internal returns (uint256) {
        if (hp.kind == 0) {
            if (a > uint256(type(int256).max)) return 0;
            try IV3(hp.pool).swap(address(this), hp.zeroForOne, int256(a), hp.zeroForOne ? MIN_SQRT : MAX_SQRT, "") {
                return 0;
            } catch (bytes memory r) {
                if (r.length != 64) return 0;
                (uint256 used, uint256 out) = abi.decode(r, (uint256, uint256));
                return used == a ? out : 0;
            }
        }
        if (hp.kind == 3) {
            if (a > uint256(uint128(type(int128).max))) return 0;
            try IPM(PM).unlock(abi.encode(hp, a)) {
                return 0;
            } catch (bytes memory r) {
                if (r.length != 64) return 0;
                (uint256 used, uint256 out) = abi.decode(r, (uint256, uint256));
                return used == a ? out : 0;
            }
        }
        if (hp.kind == 1) {
            try ISolidly(hp.pool).getAmountOut(a, hp.tokenIn) returns (uint256 out) {
                return out;
            } catch {
                return 0;
            }
        }
        try IV2(hp.pool).getReserves() returns (uint112 r0, uint112 r1, uint32) {
            (uint256 rin, uint256 rout) = hp.zeroForOne ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
            uint256 aw = a * (10000 - hp.feeBps);
            return aw * rout / (rin * 10000 + aw);
        } catch {
            return 0;
        }
    }

    function _cb(int256 d0, int256 d1) internal pure {
        (uint256 used, uint256 out) = d0 > 0 ? (uint256(d0), uint256(-d1)) : (uint256(d1), uint256(-d0));
        bytes memory r = abi.encode(used, out);
        assembly {
            revert(add(r, 32), 64)
        }
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        require(msg.sender == PM);
        (Hop memory hp, uint256 a) = abi.decode(data, (Hop, uint256));
        (address c0, address c1) = hp.zeroForOne ? (hp.tokenIn, hp.tokenOut) : (hp.tokenOut, hp.tokenIn);
        int256 d = IPM(PM).swap(PoolKey(c0, c1, hp.v4Fee, hp.tickSpacing, hp.pool),
            SwapParams(hp.zeroForOne, -int256(a), hp.zeroForOne ? MIN_SQRT : MAX_SQRT), "");
        int128 d0 = int128(d >> 128);
        int128 d1 = int128(d);
        (int128 din, int128 dout) = hp.zeroForOne ? (d0, d1) : (d1, d0);
        uint256 used = din < 0 ? uint256(uint128(-din)) : 0;
        uint256 out = dout > 0 ? uint256(uint128(dout)) : 0;
        bytes memory r = abi.encode(used, out);
        assembly {
            revert(add(r, 32), 64)
        }
    }

    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata) external pure { _cb(d0, d1); }
    function pancakeV3SwapCallback(int256 d0, int256 d1, bytes calldata) external pure { _cb(d0, d1); }
}

interface IV3 {
    function swap(address, bool, int256, uint160, bytes calldata) external returns (int256, int256);
}

interface IPM {
    function unlock(bytes calldata) external returns (bytes memory);
    function swap(QSim.PoolKey memory, QSim.SwapParams memory, bytes calldata) external returns (int256);
}

interface ISolidly {
    function getAmountOut(uint256, address) external view returns (uint256);
}

interface IV2 {
    function getReserves() external view returns (uint112, uint112, uint32);
}
