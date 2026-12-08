// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MorphoLiteLiquidatorV2 (Base) — LITE + batches of one market, no flash loan, profit to the owner.
 * @notice V2 (20.11.2026, pour 15:10 review): leftovers behind the Atlas metacall went through V7 (flash loan, 893–927k
 *         gas for 8 targets) against 530–630k of the winner 0x48C38637 (8 liquidations, one swap); a single target
 *         with a router-capacity cap (maxSeized) fell back to V7 (cbBTC/EURC $7.4k: 4.65M gas plan vs winner 1.41M).
 *         liquidateBatch: targets sized on chain one by one (skip the healthy / already taken), cumulative seized
 *         capped by maxSeized (the boundary target partially), then NESTED Morpho callbacks: each onMorphoLiquidate
 *         liquidates the next target; the deepest one sells ALL seized collateral along the route once and checks
 *         proceeds ≥ Σ repaid + minProfit; Morpho pulls each repaidAssets while the stack unwinds.
 *         liquidate (one target) — unchanged ABI of V1 (the engine encodes it as before).
 *
 * V1 notes:
 * @notice LITE (17.11.2026, research liquidator_market_analysis/base/gas_light_2026-11-17): our V7 single costs
 *         446k–1.04M gas against 241k of the winner of cbXRP round 2822 (0xd4e96922). callTracer of V7 JitoSOL
 *         (14.11, 446k): pre-reads 78k, Morpho flash loan ≈56k (USDC out 40.6k + back 6.4k + frame), liquidate 90k,
 *         two-hop sale 169k, own logic 25k, profit transfer to owner 27k. The winner: liquidate with the
 *         onMorphoLiquidate callback (collateral first, debt pulled after the callback) + one V3 swap.
 *
 * Flow (one tx, operator only):
 *   position (one extSloads slot) + market totals + oracle price → HF ≥ 1 or no debt → BatchSkipped, return
 *   (cheap; a validity tx guard normally keeps us out of the block in that case).
 *   size as Morpho does: full repay by shares, unless the collateral does not cover debt × LIF (or is within
 *   SAFETY of it — interest accrues inside Morpho before liquidation) → seize collateral × (1 − SAFETY).
 *   MORPHO.liquidate(…, data) → onMorphoLiquidate: sell the collateral along the packed `route` (V3 pools only),
 *   proceeds − repaidAssets ≥ minProfit else revert (no balance reads: profit = swap outputs − repaid);
 *   Morpho then pulls repaidAssets (standing allowance, approveMorpho); the profit goes to the owner in the same tx
 *   (as V7 — owner_profit_sweep.py turns it into ETH for the lanes).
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

contract MorphoLiteLiquidatorV2 {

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
    bytes32 internal constant T_IDX           = keccak256("lite2.idx");       // next target of the batch
    bytes32 internal constant T_REPAID        = keccak256("lite2.repaid");    // Σ repaidAssets so far
    bytes32 internal constant T_BATCH         = keccak256("lite2.batch");     // 1 = batch callback layout
    uint256 internal constant T_MP            = uint256(keccak256("lite2.mp")); // 5 slots: market params

    uint256 internal constant MAX_BATCH = 32;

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
        ok;
    }

    // ── Entry point ───────────────────────────────────────────────────────────

    /**
     * @param borrower   the one target.
     * @param minProfit  loan-token units that must remain after the sale (proceeds − repaid), else revert.
     * @param route      packed sale route of the seized collateral, legs back to back:
     *                   [uint16 bps][uint8 nHops][nHops × (address pool, address tokenOut)];
     *                   bps = share of the seized collateral in 1e-4, 0 = everything still unsold (last leg).
     *                   Hops are V3 pools (Uniswap / Pancake / Slipstream); every leg must end in the loan token.
     */
    function liquidate(MarketParams calldata mp, address borrower, uint256 minProfit, bytes calldata route) external {
        if (!operators[msg.sender]) revert NotOperator();
        bytes32 id = keccak256(abi.encode(mp));
        (uint256 seized, uint256 repaidShares) = _size(mp, id, borrower);
        if (seized == 0 && repaidShares == 0) {
            emit BatchSkipped(id, SKIP_NONE_LIQUIDATABLE, 1, 0, 0);
            return;
        }
        _tstore(T_IN_LIQ, 1);
        (uint256 s, uint256 r) = MORPHO.liquidate(
            mp, borrower, seized, repaidShares,
            abi.encodePacked(mp.collateralToken, mp.loanToken, minProfit, route));
        uint256 profit = _tload(T_PROFIT);
        _tstore(T_IN_LIQ, 0);
        if (profit > 0) _transfer(mp.loanToken, owner, profit);   // profit → owner (SWEEP refills the lanes)
        emit BatchLiquidated(id, 1, 1, s, r, profit);
    }

    /**
     * @param borrowers  targets of ONE market (≤ MAX_BATCH); healthy / taken ones are skipped on chain.
     * @param maxSeized  cap on Σ seized collateral (router capacity), 0 = none; the boundary target is seized
     *                   partially, the rest of the list is dropped.
     */
    function liquidateBatch(MarketParams calldata mp, address[] calldata borrowers, uint256 maxSeized,
                            uint256 minProfit, bytes calldata route) external {
        if (!operators[msg.sender]) revert NotOperator();
        bytes32 id = keccak256(abi.encode(mp));
        uint256 nb = borrowers.length;
        if (nb > MAX_BATCH) nb = MAX_BATCH;
        // packed targets: n × (address borrower, uint256 seized, uint256 repaidShares)
        bytes memory tg;
        uint256 n;
        uint256 cum;
        for (uint256 i = 0; i < nb; ++i) {
            (uint256 seized, uint256 shares, uint256 est) = _sizeEst(mp, id, borrowers[i]);
            if (seized == 0 && shares == 0) continue;
            if (maxSeized != 0) {
                if (cum >= maxSeized) break;
                if (cum + est > maxSeized) {            // boundary target: part of its collateral, then stop
                    seized = maxSeized - cum;
                    shares = 0;
                    est = seized;
                }
                cum += est;
            }
            tg = abi.encodePacked(tg, borrowers[i], seized, shares);
            ++n;
        }
        if (n == 0) {
            emit BatchSkipped(id, SKIP_NONE_LIQUIDATABLE, nb, 0, 0);
            return;
        }
        bytes memory data = abi.encodePacked(mp.collateralToken, mp.loanToken, minProfit, uint8(n), tg, route);
        _mpStore(mp);
        _tstore(T_IN_LIQ, 1);
        _tstore(T_BATCH, 1);
        _tstore(T_IDX, 1);
        _tstore(T_REPAID, 0);
        (address b0, uint256 s0, uint256 r0) = _target(tg, 0);
        (uint256 s, uint256 r) = MORPHO.liquidate(mp, b0, s0, r0, data);
        uint256 profit = _tload(T_PROFIT);
        uint256 repaid = _tload(T_REPAID);
        _tstore(T_IN_LIQ, 0);
        _tstore(T_BATCH, 0);
        _tstore(T_PROFIT, 0);
        if (profit > 0) _transfer(mp.loanToken, owner, profit);
        emit BatchLiquidated(id, nb, n, s, repaid > r ? repaid : r, profit);
    }

    function _mpStore(MarketParams calldata mp) internal {
        _tstore(bytes32(T_MP), uint256(uint160(mp.loanToken)));
        _tstore(bytes32(T_MP + 1), uint256(uint160(mp.collateralToken)));
        _tstore(bytes32(T_MP + 2), uint256(uint160(mp.oracle)));
        _tstore(bytes32(T_MP + 3), uint256(uint160(mp.irm)));
        _tstore(bytes32(T_MP + 4), mp.lltv);
    }

    function _mpLoad() internal view returns (MarketParams memory mp) {
        mp.loanToken = address(uint160(_tload(bytes32(T_MP))));
        mp.collateralToken = address(uint160(_tload(bytes32(T_MP + 1))));
        mp.oracle = address(uint160(_tload(bytes32(T_MP + 2))));
        mp.irm = address(uint160(_tload(bytes32(T_MP + 3))));
        mp.lltv = _tload(bytes32(T_MP + 4));
    }

    function _target(bytes memory tg, uint256 i) internal pure returns (address b, uint256 s, uint256 r) {
        uint256 o = i * 84;
        assembly ("memory-safe") {
            let p := add(add(tg, 32), o)
            b := shr(96, mload(p))
            s := mload(add(p, 20))
            r := mload(add(p, 52))
        }
    }

    /// Off-chain checks / tests: (seized, repaidShares) liquidate() would pass at this block; (0, 0) = skip.
    function check(MarketParams calldata mp, address borrower) external view returns (uint256, uint256) {
        return _size(mp, keccak256(abi.encode(mp)), borrower);
    }

    // ── Morpho callback: sell the collateral, Morpho pulls repaidAssets right after ──

    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_LIQ) != 1) revert BadCallback();
        if (_tload(T_BATCH) == 1) return _onBatch(repaidAssets, data);
        address coll = address(bytes20(data[0:20]));
        address loan = address(bytes20(data[20:40]));
        uint256 minProfit = uint256(bytes32(data[40:72]));
        uint256 total = IERC20(coll).balanceOf(address(this));   // seized (+ any dust we hold)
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

    /// batch layout: coll(20) loan(20) minProfit(32) n(1) targets n×84 route…; market params of the nested
    /// liquidate calls — transient slots T_MP + 0..4 (set by liquidateBatch).
    function _onBatch(uint256 repaidAssets, bytes calldata data) internal {
        _tstore(T_REPAID, _tload(T_REPAID) + repaidAssets);
        uint256 n = uint8(data[72]);
        uint256 idx = _tload(T_IDX);
        if (idx < n) {
            _tstore(T_IDX, idx + 1);
            uint256 o = 73 + idx * 84;
            address b = address(bytes20(data[o:o + 20]));
            uint256 s = uint256(bytes32(data[o + 20:o + 52]));
            uint256 r = uint256(bytes32(data[o + 52:o + 84]));
            MORPHO.liquidate(_mpLoad(), b, s, r, data);
            return;
        }
        // deepest: sell everything once, Morpho pulls each repaidAssets while the stack unwinds
        address coll = address(bytes20(data[0:20]));
        address loan = address(bytes20(data[20:40]));
        uint256 minProfit = uint256(bytes32(data[40:72]));
        uint256 out = _sell(coll, loan, data, 73 + n * 84);
        uint256 need = _tload(T_REPAID);
        if (out < need + minProfit) revert ProfitTooLow(out > need ? out - need : 0, minProfit);
        _tstore(T_PROFIT, out - need);
    }

    function _sell(address coll, address loan, bytes calldata data, uint256 p) internal returns (uint256 out) {
        uint256 total = IERC20(coll).balanceOf(address(this));
        uint256 sold;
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
    }

    // ── Sizing (Morpho's own rules, read-only) ────────────────────────────────

    function _size(MarketParams calldata mp, bytes32 id, address borrower)
        internal view returns (uint256 seized, uint256 repaidShares)
    {
        bytes32[] memory slots = new bytes32[](1);
        slots[0] = bytes32(uint256(keccak256(abi.encode(borrower, keccak256(abi.encode(id, POSITION_SLOT))))) + 1);
        uint256 v = uint256(MORPHO.extSloads(slots)[0]);
        uint256 bs = uint128(v);          // Position.borrowShares — low half
        uint256 col = v >> 128;           // Position.collateral   — high half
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
        uint256 seizedFull = _mulDivDown(_wMulDown(borrowed, lif), ORACLE_PRICE_SCALE, price);
        if (_wMulDown(seizedFull, WAD + SAFETY) <= col) return (0, bs);   // full repay by shares
        // collateral-bound (or within SAFETY of it): seize a hair less than all of it → repaid shares < bs
        seized = _wMulDown(_min(col, seizedFull), WAD - SAFETY);
        return seized == 0 ? (0, 0) : (seized, 0);
    }

    /// _size + estimate of the seized collateral (full repay: seizedFull; collateral-bound: seized).
    function _sizeEst(MarketParams calldata mp, bytes32 id, address borrower)
        internal view returns (uint256 seized, uint256 repaidShares, uint256 est)
    {
        bytes32[] memory slots = new bytes32[](1);
        slots[0] = bytes32(uint256(keccak256(abi.encode(borrower, keccak256(abi.encode(id, POSITION_SLOT))))) + 1);
        uint256 v = uint256(MORPHO.extSloads(slots)[0]);
        uint256 bs = uint128(v);
        uint256 col = v >> 128;
        if (bs == 0 || col == 0) return (0, 0, 0);
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 price = IOracle(mp.oracle).price();
        uint256 borrowed = _mulDivUp(bs, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        if (_wMulDown(_mulDivDown(col, price, ORACLE_PRICE_SCALE), mp.lltv) >= borrowed) return (0, 0, 0);
        uint256 lif = _min(
            MAX_LIQUIDATION_INCENTIVE_FACTOR,
            _wDivDown(WAD, WAD - _wMulDown(LIQUIDATION_CURSOR, WAD - mp.lltv))
        );
        uint256 seizedFull = _mulDivDown(_wMulDown(borrowed, lif), ORACLE_PRICE_SCALE, price);
        if (_wMulDown(seizedFull, WAD + SAFETY) <= col) return (0, bs, seizedFull);
        seized = _wMulDown(_min(col, seizedFull), WAD - SAFETY);
        return seized == 0 ? (0, 0, 0) : (seized, 0, seized);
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
