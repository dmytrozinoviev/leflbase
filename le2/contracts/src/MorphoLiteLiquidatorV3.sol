// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MorphoLiteLiquidatorV3 (Base) — one target, no flash loan, size from the engine, profit to the owner in the shot.
 * @notice V3 (le2, 15.12.2026; plan `le2/docs/2026-12-15_POUR_0306_REVIEW_AND_SESSIONS.md`, session 4, gap G2) =
 *         Lite V1 (`0x855DBd30…`, archive/liquidation_engine_base/contracts/src/MorphoLiteLiquidator.sol) + one
 *         argument (15.12: `maxSeized`, a cap; since 16.12 `seizedAssets`, the exact size, 0 = skip — see below). After Atlas sells the
 *         pool is thin; V1 always took the whole position → ProfitTooLow (21.11: −0.221 ETH) although the router
 *         finds a profitable piece. 15.12 the contract sized the piece against the position at execution (the boundary
 *         target of V7 `_plan` /
 *         `_sizeEst` of LITE2 (`03bc0b11`, not deployed; V2 name is taken), for a single target.
 *         The rest is V1: flow, callback, route format, events, safety. `withdrawETH` now reverts on failure
 *         (the owner `0x567E…` is an EIP-7702 account — a silent failure would hide the ETH).
 *         16.12: keeping the profit on the contract was tried (28.1k gas saved per shot on the fork) and reverted
 *         the same day by the owner: it cost 0.09–0.15% of the profit, while up to 4.5–8.3 ETH of one shot would sit
 *         here within reach of a hot operator key (operator-chosen route and pools). The profit goes to the owner in
 *         the shot, as in V1. The callback still sells only the collateral seized in THIS call (balance after
 *         Morpho's transfer − balance before `liquidate`): stray tokens on the contract are never sold.
 *         16.12 (owner's decision, G18 gas): the size comes from the engine — `seizedAssets` straight into Morpho, no
 *         position / market / oracle pre-reads here (≈30–50k gas). The engine passes min(router piece, (full seize,
 *         collateral) × (1 − SAFETY)) (`protocols/morpho/math.shot_seized`), always by seized assets: at an execution
 *         price ≤ the sizing price and with accrued interest Morpho needs FEWER shares, so it cannot underflow the
 *         debt; the validity tx guards keep the collateral ≥ seizedAssets and the debt shares ≥ ours. A healthy
 *         position now reverts inside Morpho (gas paid) instead of a cheap BatchSkipped — the round predicates of the
 *         validity tx keep such a tx out of the block. `check` stays as a view mirror of the engine sizing (tests).
 *
 *         Lite V1 history: LITE (17.11.2026, research liquidator_market_analysis/base/gas_light_2026-11-17): our V7 single costs
 *         446k–1.04M gas against 241k of the winner of cbXRP round 2822 (0xd4e96922). callTracer of V7 JitoSOL
 *         (14.11, 446k): pre-reads 78k, Morpho flash loan ≈56k (USDC out 40.6k + back 6.4k + frame), liquidate 90k,
 *         two-hop sale 169k, own logic 25k, profit transfer to owner 27k. The winner: liquidate with the
 *         onMorphoLiquidate callback (collateral first, debt pulled after the callback) + one V3 swap.
 *
 * Flow (one tx, operator only; since 16.12):
 *   seizedAssets == 0 → BatchSkipped, return.
 *   MORPHO.liquidate(mp, borrower, seizedAssets, 0, data) → onMorphoLiquidate: sell the collateral along the packed `route` (V3 pools only),
 *   proceeds − repaidAssets ≥ minProfit else revert (no balance reads: profit = swap outputs − repaid);
 *   Morpho then pulls repaidAssets (standing allowance, approveMorpho); the profit goes to the owner in the same tx.
 *
 * Events are V7's (BatchLiquidated / BatchSkipped, same signatures) so the engine reads receipts the same way.
 * Callback safety as V7: onMorphoLiquidate only from Morpho inside our own call (transient flag), swap
 * callbacks only from the pool being swapped in (transient expected pool, capped payment).
 */

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IMorpho {
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256, uint256);

    function market(bytes32 id)
        external view returns (
            uint128 totalSupplyAssets, uint128 totalSupplyShares,
            uint128 totalBorrowAssets, uint128 totalBorrowShares,
            uint128 lastUpdate, uint128 fee
        );

    function extSloads(bytes32[] calldata slots) external view returns (bytes32[] memory);
}

interface IOracle {
    function price() external view returns (uint256);
}

interface IV3Pool {
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

contract MorphoLiteLiquidatorV3 {

    uint8 public constant SKIP_NONE_LIQUIDATABLE = 1;

    uint256 internal constant WAD = 1e18;
    uint256 internal constant ORACLE_PRICE_SCALE = 1e36;
    uint256 internal constant MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18;
    uint256 internal constant LIQUIDATION_CURSOR = 0.3e18;
    uint256 internal constant VIRTUAL_SHARES = 1e6;
    uint256 internal constant VIRTUAL_ASSETS = 1;
    uint256 internal constant POSITION_SLOT = 2;      // mapping(Id => mapping(address => Position))
    /// interest accrued inside Morpho since lastUpdate (we do not call the IRM): 0.2% covers ≈7 days at 10% APR
    uint256 internal constant SAFETY = 0.002e18;

    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    bytes32 internal constant T_IN_LIQ        = keccak256("lite.inLiq");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("lite.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("lite.maxPay");
    bytes32 internal constant T_PROFIT        = keccak256("lite.profit");
    bytes32 internal constant T_COLL_BEFORE   = keccak256("lite.collBefore");

    IMorpho public immutable MORPHO;
    address public immutable owner;

    mapping(address => bool) public operators;

    event BatchLiquidated(
        bytes32 indexed marketId,
        uint256 candidates,
        uint256 liquidated,
        uint256 seizedAssets,
        uint256 repaidAssets,
        uint256 profit
    );
    event BatchSkipped(bytes32 indexed marketId, uint8 reason, uint256 candidates, uint256 liquidatable, uint256 expectedGross);

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error ProfitTooLow(uint256 got, uint256 need);
    error TokenCallFailed();
    error EthSendFailed();

    constructor(address morpho) {
        MORPHO = IMorpho(morpho);
        owner = msg.sender;
        operators[msg.sender] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    // ── Admin ─────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner { operators[op] = allowed; }

    function approveMorpho(address token, bool on) external onlyOwner {
        _approve(token, address(MORPHO), on ? type(uint256).max : 0);
    }

    /// stray tokens only (profit goes to the owner in the shot itself); amount 0 = all.
    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        _transfer(token, owner, (amount == 0 || amount > bal) ? bal : amount);
    }

    function withdrawETH() external onlyOwner {
        (bool ok,) = owner.call{value: address(this).balance}("");
        if (!ok) revert EthSendFailed();
    }

    // ── Entry point ───────────────────────────────────────────────────────────

    /**
     * @param borrower   the one target.
     * @param seizedAssets collateral to seize (collateral units), sized by the engine (`check` mirrors it); Morpho
     *                   computes the repaid shares; 0 = skip. The borrower keeps the rest of the collateral.
     * @param minProfit  loan-token units that must remain after the sale (proceeds − repaid), else revert.
     * @param route      packed sale route of the seized collateral, legs back to back:
     *                   [uint16 bps][uint8 nHops][nHops × (address pool, address tokenOut)];
     *                   bps = share of the seized collateral in 1e-4, 0 = everything still unsold (last leg).
     *                   Hops are V3 pools (Uniswap / Pancake / Slipstream); every leg must end in the loan token.
     */
    function liquidate(MarketParams calldata mp, address borrower, uint256 seizedAssets, uint256 minProfit,
                       bytes calldata route) external {
        if (!operators[msg.sender]) revert NotOperator();
        bytes32 id = keccak256(abi.encode(mp));
        if (seizedAssets == 0) {
            emit BatchSkipped(id, SKIP_NONE_LIQUIDATABLE, 1, 0, 0);
            return;
        }
        _tstore(T_IN_LIQ, 1);
        _tstore(T_COLL_BEFORE, IERC20(mp.collateralToken).balanceOf(address(this)));   // stray tokens are not for sale
        (uint256 s, uint256 r) = MORPHO.liquidate(
            mp, borrower, seizedAssets, 0,
            abi.encodePacked(mp.collateralToken, mp.loanToken, minProfit, route));
        uint256 profit = _tload(T_PROFIT);
        _tstore(T_IN_LIQ, 0);
        if (profit > 0) _transfer(mp.loanToken, owner, profit);   // profit → owner in the shot (16.12: kept on the contract — reverted)
        emit BatchLiquidated(id, 1, 1, s, r, profit);
    }

    /// Off-chain checks / tests: the seizedAssets the engine passes at this block (`math.shot_seized`):
    /// min(maxSeized (0 = none), (full seize, collateral) × (1 − SAFETY)); 0 = healthy or no debt.
    function check(MarketParams calldata mp, address borrower, uint256 maxSeized) external view returns (uint256) {
        (uint256 full, uint256 col) = _sizeFull(mp, keccak256(abi.encode(mp)), borrower);
        if (full == 0) return 0;
        uint256 cap = _wMulDown(_min(full, col), WAD - SAFETY);
        return (maxSeized != 0 && maxSeized < cap) ? maxSeized : cap;
    }

    // ── Morpho callback: sell the collateral, Morpho pulls repaidAssets right after ──

    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_LIQ) != 1) revert BadCallback();
        address coll = address(bytes20(data[0:20]));
        address loan = address(bytes20(data[20:40]));
        uint256 minProfit = uint256(bytes32(data[40:72]));
        uint256 total = IERC20(coll).balanceOf(address(this)) - _tload(T_COLL_BEFORE);   // seized in this call only
        uint256 sold;
        uint256 out;
        uint256 p = 72;
        uint256 end = data.length;
        while (p < end) {
            uint256 bps = uint16(bytes2(data[p:p + 2]));
            uint256 nh = uint8(data[p + 2]);
            p += 3;
            uint256 amount = bps == 0 ? total - sold : total * bps / 10_000;
            sold += amount;
            address tokenIn = coll;
            for (uint256 j = 0; j < nh; ++j) {
                address pool = address(bytes20(data[p:p + 20]));
                address tokenOut = address(bytes20(data[p + 20:p + 40]));
                p += 40;
                if (amount != 0) amount = _swapV3(pool, tokenIn, tokenOut, amount);
                tokenIn = tokenOut;
            }
            if (tokenIn != loan) revert BadHop();
            out += amount;
        }
        if (out < repaidAssets + minProfit) revert ProfitTooLow(out > repaidAssets ? out - repaidAssets : 0, minProfit);
        _tstore(T_PROFIT, out - repaidAssets);
    }

    // ── Sizing mirror (Morpho's own rules, view only — `check`) ────────────────

    /// (collateral a full repay would seize, position collateral); (0, 0) = healthy or no debt.
    function _sizeFull(MarketParams calldata mp, bytes32 id, address borrower)
        internal view returns (uint256 full, uint256 col)
    {
        bytes32[] memory slots = new bytes32[](1);
        slots[0] = bytes32(uint256(keccak256(abi.encode(borrower, keccak256(abi.encode(id, POSITION_SLOT))))) + 1);
        uint256 v = uint256(MORPHO.extSloads(slots)[0]);
        uint256 bs = uint128(v);          // Position.borrowShares — low half
        col = v >> 128;                   // Position.collateral   — high half
        if (bs == 0 || col == 0) return (0, 0);

        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 price = IOracle(mp.oracle).price();
        uint256 borrowed = _mulDivUp(bs, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        uint256 maxBorrow = _wMulDown(_mulDivDown(col, price, ORACLE_PRICE_SCALE), mp.lltv);
        if (maxBorrow >= borrowed) return (0, 0);

        uint256 lif = _min(
            MAX_LIQUIDATION_INCENTIVE_FACTOR,
            _wDivDown(WAD, WAD - _wMulDown(LIQUIDATION_CURSOR, WAD - mp.lltv))
        );
        full = _mulDivDown(_wMulDown(borrowed, lif), ORACLE_PRICE_SCALE, price);
    }

    // ── Swap (V3 pools) ───────────────────────────────────────────────────────

    function _swapV3(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        bool zeroForOne = tokenIn < tokenOut;
        _tstore(T_EXPECTED_POOL, uint256(uint160(pool)));
        _tstore(T_MAX_PAY, amountIn);
        (int256 a0, int256 a1) = IV3Pool(pool).swap(
            address(this), zeroForOne, int256(amountIn),
            zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1,
            abi.encode(tokenIn)
        );
        _tstore(T_EXPECTED_POOL, 0);
        return uint256(-(zeroForOne ? a1 : a0));
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function _payPool(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (msg.sender != address(uint160(_tload(T_EXPECTED_POOL)))) revert BadCallback();
        _tstore(T_EXPECTED_POOL, 0);
        uint256 pay = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        if (pay > _tload(T_MAX_PAY)) revert BadCallback();
        _transfer(abi.decode(data, (address)), msg.sender, pay);
    }

    // ── Math (morpho-blue MathLib) ────────────────────────────────────────────

    function _mulDivDown(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return (x * y) / d; }
    function _mulDivUp(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) { return (x * y + (d - 1)) / d; }
    function _wMulDown(uint256 x, uint256 y) internal pure returns (uint256) { return (x * y) / WAD; }
    function _wDivDown(uint256 x, uint256 y) internal pure returns (uint256) { return (x * WAD) / y; }
    function _min(uint256 a, uint256 b) internal pure returns (uint256) { return a < b ? a : b; }

    // ── Token helpers ─────────────────────────────────────────────────────────

    function _transfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.transfer, (to, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _approve(address token, address spender, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.approve, (spender, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _tstore(bytes32 slot, uint256 v) internal { assembly ("memory-safe") { tstore(slot, v) } }
    function _tload(bytes32 slot) internal view returns (uint256 v) { assembly ("memory-safe") { v := tload(slot) } }
}
