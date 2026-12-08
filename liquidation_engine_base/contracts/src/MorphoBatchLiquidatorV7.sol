// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MorphoBatchLiquidatorV7 (Base) — V6 + a cap on the seized collateral of the whole batch.
 * @notice V7 (10.11.2026, fork of cbXRP round 2398, block 55160612): V6 liquidated every target IN FULL and sold all of
 *         it — 4 targets $147k debt = 154k cbXRP, while the DEX took ≈11.5k cbXRP above oracle/LIF → the sale returned
 *         $30k, ProfitTooLow, revert for our gas. Competitors in that block took partial liquidations sized to depth.
 *         V7: `maxSeized` (collateral units, 0 = no cap) — targets are taken in calldata order until the cap; the one
 *         that crosses it is liquidated PARTIALLY (seizedAssets = what is left of the cap, Morpho's own sizing).
 *         Everything else is V6 byte for byte (same events, errors, skip reasons; minGross at the same calldata offset).
 *
 * V6 notes:
 * @notice Leftovers after an Atlas unlock (30.10.2026, block 53298519): Atlas took 33 positions in
 *         its own metacall; the 28 it left ($1.3k repaid) went to 0x4Da50cDa in TWO txs that sat in
 *         the same flashblock right behind the metacall. Their shape (callTracer): a candidate list in
 *         calldata, liquidatability decided inside the tx at the price of that moment, one Morpho
 *         flash loan, N liquidate() without callbacks, one sale of all seized collateral — ~108k gas
 *         per liquidation with swaps, against ~400k per shot for v5 (one borrower, one swap).
 *
 * Flow (one tx):
 *   plan (views only): accrued borrow totals (borrowRateView), oracle price, (borrowShares,
 *   collateral) of every candidate with ONE Morpho.extSloads — unhealthy ones are sized exactly as
 *   Morpho.liquidate sizes them (full repay, or all collateral when it does not cover debt × LIF),
 *   sequentially, totals updated like Morpho does (repaid + bad debt).
 *   nothing to take / expected premium < minGross → emit BatchSkipped, return (cheap: a standing
 *   shot that lands before the unlock costs reads only).
 *   └─ MORPHO.flashLoan(loan, Σ repaid) → onMorphoFlashLoan:
 *        N × MORPHO.liquidate(…, "") — each in try/catch (a rounding miss skips one, not the batch)
 *        sell the seized collateral along `legs` (amountIn = share in bps of what was seized;
 *        0 = remainder), require loan-token gain ≥ repaid + minProfit.
 *   └─ Morpho pulls the flash amount back (standing allowance); profit + unsold collateral → owner.
 *
 * Callback safety as in v5: onMorphoFlashLoan only inside our own batch (transient flag), swap
 * callbacks only from the pool we are swapping in (transient expected pool, capped payment).
 */

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

struct MarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

struct Market {
    uint128 totalSupplyAssets;
    uint128 totalSupplyShares;
    uint128 totalBorrowAssets;
    uint128 totalBorrowShares;
    uint128 lastUpdate;
    uint128 fee;
}

interface IMorpho {
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes calldata data
    ) external returns (uint256, uint256);

    function flashLoan(address token, uint256 assets, bytes calldata data) external;

    function market(bytes32 id)
        external view returns (
            uint128 totalSupplyAssets, uint128 totalSupplyShares,
            uint128 totalBorrowAssets, uint128 totalBorrowShares,
            uint128 lastUpdate, uint128 fee
        );

    function extSloads(bytes32[] calldata slots) external view returns (bytes32[] memory);
}

interface IIrm {
    function borrowRateView(MarketParams calldata marketParams, Market calldata market)
        external view returns (uint256);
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

contract MorphoBatchLiquidatorV7 {

    // ── Routing (as v5; Leg.amountIn here = share of the seized collateral in bps, 0 = rest) ──

    uint8 public constant HOP_V3_POOL    = 0;
    uint8 public constant HOP_AGGREGATOR = 1;

    struct Hop {
        uint8   kind;
        address target;
        address tokenOut;
        bytes   data;
    }

    struct Leg {
        uint256 amountIn;   // bps of the seized collateral; 0 = everything still unsold
        Hop[]   hops;
    }

    /// One planned liquidation: exactly one of seized / repaidShares is non-zero (Morpho's rule).
    struct Item {
        address borrower;
        uint256 seized;
        uint256 repaidShares;
        uint256 repaidAssets;
    }

    // ── Skip reasons ──────────────────────────────────────────────────────────

    uint8 public constant SKIP_NONE_LIQUIDATABLE = 1;
    uint8 public constant SKIP_BELOW_MIN_GROSS   = 2;
    uint8 public constant SKIP_EXPIRED           = 3;
    uint8 public constant SKIP_PRICE_NOT_APPLIED = 4;  // standing shot landed before the unlock

    // ── Morpho constants (morpho-blue ConstantsLib / MorphoStorageLib) ────────

    uint256 internal constant WAD = 1e18;
    uint256 internal constant ORACLE_PRICE_SCALE = 1e36;
    uint256 internal constant MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18;
    uint256 internal constant LIQUIDATION_CURSOR = 0.3e18;
    uint256 internal constant VIRTUAL_SHARES = 1e6;
    uint256 internal constant VIRTUAL_ASSETS = 1;
    uint256 internal constant POSITION_SLOT = 2;      // mapping(Id => mapping(address => Position))

    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    bytes32 internal constant T_IN_BATCH      = keccak256("v6.inBatch");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("v6.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("v6.maxPay");

    // ── State ─────────────────────────────────────────────────────────────────

    IMorpho public immutable MORPHO;
    address public immutable owner;

    mapping(address => bool) public operators;
    mapping(address => bool) public swapTargets;

    // ── Events / errors ───────────────────────────────────────────────────────

    event BatchLiquidated(
        bytes32 indexed marketId,
        uint256 candidates,
        uint256 liquidated,
        uint256 seizedAssets,
        uint256 repaidAssets,
        uint256 profit
    );
    event BatchSkipped(bytes32 indexed marketId, uint8 reason, uint256 candidates, uint256 liquidatable, uint256 expectedGross);
    event ItemFailed(address indexed borrower);

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error TargetNotAllowed();
    error SwapFailed();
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

    // ── Admin (same surface as v5) ────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner { operators[op] = allowed; }

    function setSwapTarget(address target, bool allowed) external onlyOwner { swapTargets[target] = allowed; }

    function approveMorpho(address token, bool on) external onlyOwner {
        _approve(token, address(MORPHO), on ? type(uint256).max : 0);
    }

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
     * @param borrowers  candidates of ONE market; healthy / repaid / unknown ones are skipped on-chain.
     * @param minEach    skip a position whose own premium (oracle value of seized − repaid) is below this
     *                   (loan-token units) — dust costs more gas than it pays.
     * @param minGross   skip the whole batch if the summed premium is below this (loan-token units).
     * @param minProfit  loan-token units that must remain after the sale (slippage + gas floor).
     * @param deadline   unix ts; 0 = none.
     * @param maxPrice   oracle price (collateral in loan, 1e36-scaled) above which the round is not applied
     *                   yet → return after ONE oracle read (a standing shot that lands before the Atlas
     *                   unlock: 414k gas → ~30k on the 30.10 replay with 83 candidates). 0 = no gate.
     * @param maxSeized  cap on the collateral seized by the whole batch (what the route sells above oracle/LIF);
     *                   the target crossing it is taken partially. 0 = no cap (V6 behaviour).
     */
    function batch(
        MarketParams calldata mp,
        address[] calldata borrowers,
        uint256 minEach,
        uint256 minGross,
        uint256 minProfit,
        uint256 deadline,
        uint256 maxPrice,
        Leg[] calldata legs,
        uint256 maxSeized
    ) external {
        if (!operators[msg.sender]) revert NotOperator();
        bytes32 id = keccak256(abi.encode(mp));
        if (deadline != 0 && block.timestamp > deadline) {
            emit BatchSkipped(id, SKIP_EXPIRED, borrowers.length, 0, 0);
            return;
        }
        if (maxPrice != 0 && IOracle(mp.oracle).price() > maxPrice) {
            emit BatchSkipped(id, SKIP_PRICE_NOT_APPLIED, borrowers.length, 0, 0);
            return;
        }

        (Item[] memory items, uint256 n, uint256 gross, uint256 repaidTotal) = _plan(mp, id, borrowers, minEach, maxSeized);
        if (n == 0) {
            emit BatchSkipped(id, SKIP_NONE_LIQUIDATABLE, borrowers.length, 0, 0);
            return;
        }
        if (gross < minGross) {
            emit BatchSkipped(id, SKIP_BELOW_MIN_GROSS, borrowers.length, n, gross);
            return;
        }
        assembly ("memory-safe") { mstore(items, n) }   // trim to the planned count

        address loan = mp.loanToken;
        address coll = mp.collateralToken;
        uint256 collBefore = IERC20(coll).balanceOf(address(this));

        _tstore(T_IN_BATCH, 1);
        // +n: Morpho rounds repaidAssets up per liquidation; the plan mirrors it, this is slack only.
        MORPHO.flashLoan(loan, repaidTotal + n, abi.encode(mp, items, collBefore, minProfit, legs));
        _tstore(T_IN_BATCH, 0);

        uint256 profit = IERC20(loan).balanceOf(address(this));
        if (profit > 0) _transfer(loan, owner, profit);
        uint256 leftover = IERC20(coll).balanceOf(address(this));
        if (leftover > 0) _transfer(coll, owner, leftover);
    }

    /// Off-chain sizing / tests: what batch() would take at this block.
    function checkBatch(MarketParams calldata mp, address[] calldata borrowers, uint256 minEach, uint256 maxSeized)
        external view returns (Item[] memory items, uint256 n, uint256 gross, uint256 repaidTotal)
    {
        (items, n, gross, repaidTotal) = _plan(mp, keccak256(abi.encode(mp)), borrowers, minEach, maxSeized);
        assembly ("memory-safe") { mstore(items, n) }
    }

    // ── Flash-loan callback ───────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_BATCH) != 1) revert BadCallback();
        (MarketParams memory mp, Item[] memory items, uint256 collBefore, uint256 minProfit, Leg[] memory legs) =
            abi.decode(data, (MarketParams, Item[], uint256, uint256, Leg[]));

        address loan = mp.loanToken;
        address coll = mp.collateralToken;
        uint256 loanStart = IERC20(loan).balanceOf(address(this));   // includes `assets`

        uint256 done;
        uint256 seizedTotal;
        uint256 repaidTotal;
        for (uint256 i = 0; i < items.length; ++i) {
            Item memory it = items[i];
            try MORPHO.liquidate(mp, it.borrower, it.seized, it.repaidShares, "") returns (uint256 s, uint256 r) {
                ++done;
                seizedTotal += s;
                repaidTotal += r;
            } catch {
                emit ItemFailed(it.borrower);
            }
        }

        uint256 seizedHere = IERC20(coll).balanceOf(address(this)) - collBefore;
        _sell(legs, coll, loan, seizedHere);

        // gain over what we had right after the flash arrived = proceeds − repaid
        uint256 loanEnd = IERC20(loan).balanceOf(address(this));
        uint256 need = loanStart + minProfit;   // proceeds must cover repaid + minProfit
        if (loanEnd < need) revert ProfitTooLow(loanEnd + repaidTotal - loanStart, repaidTotal + minProfit);
        if (IERC20(loan).allowance(address(this), address(MORPHO)) < assets) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }
        emit BatchLiquidated(keccak256(abi.encode(mp)), items.length, done, seizedTotal, repaidTotal,
                             loanEnd - loanStart);
    }

    // ── Plan: Morpho's own liquidation sizing, sequential, read-only ──────────

    function _plan(MarketParams calldata mp, bytes32 id, address[] calldata borrowers, uint256 minEach,
                   uint256 maxSeized)
        internal view returns (Item[] memory items, uint256 n, uint256 gross, uint256 repaidTotal)
    {
        uint256 room = maxSeized == 0 ? type(uint256).max : maxSeized;   // collateral still allowed to seize
        uint256 len = borrowers.length;
        items = new Item[](len);
        if (len == 0) return (items, 0, 0, 0);

        bytes32[] memory slots = new bytes32[](len);
        bytes32 inner = keccak256(abi.encode(id, POSITION_SLOT));
        for (uint256 i = 0; i < len; ++i) {
            slots[i] = bytes32(uint256(keccak256(abi.encode(borrowers[i], inner))) + 1);
        }
        bytes32[] memory vals = MORPHO.extSloads(slots);

        Market memory m;
        (m.totalSupplyAssets, m.totalSupplyShares, m.totalBorrowAssets,
         m.totalBorrowShares, m.lastUpdate, m.fee) = MORPHO.market(id);
        uint256 tba = m.totalBorrowAssets;
        uint256 elapsed = block.timestamp - m.lastUpdate;
        if (elapsed != 0 && mp.irm != address(0)) {
            uint256 rate = IIrm(mp.irm).borrowRateView(mp, m);
            tba += _wMulDown(tba, _wTaylorCompounded(rate, elapsed));
        }
        uint256 tbs = m.totalBorrowShares;

        uint256 price = IOracle(mp.oracle).price();
        uint256 lif = _min(
            MAX_LIQUIDATION_INCENTIVE_FACTOR,
            _wDivDown(WAD, WAD - _wMulDown(LIQUIDATION_CURSOR, WAD - mp.lltv))
        );

        for (uint256 i = 0; i < len && room != 0; ++i) {
            uint256 v = uint256(vals[i]);
            uint256 bs = uint128(v);          // Position.borrowShares — low half
            uint256 col = v >> 128;           // Position.collateral   — high half
            if (bs == 0) continue;

            uint256 borrowed = _mulDivUp(bs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES);
            uint256 maxBorrow = _wMulDown(_mulDivDown(col, price, ORACLE_PRICE_SCALE), mp.lltv);
            if (maxBorrow >= borrowed) continue;

            Item memory it;
            it.borrower = borrowers[i];
            // full repay unless the collateral does not cover it (Morpho would underflow collateral)
            uint256 seizedFull = _mulDivDown(
                _wMulDown(_mulDivDown(bs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES), lif),
                ORACLE_PRICE_SCALE, price);
            uint256 seized;
            uint256 rs;
            if (_min(seizedFull, col) > room) {
                // V7: partial — seize only what the cap has left (collateral remains → no bad debt)
                seized = room;
                rs = _mulDivUp(
                    _wDivUp(_mulDivUp(seized, price, ORACLE_PRICE_SCALE), lif),
                    tbs + VIRTUAL_SHARES, tba + VIRTUAL_ASSETS);
                if (rs == 0 || rs > bs) continue;
                it.seized = seized;
            } else if (seizedFull <= col) {
                rs = bs;
                seized = seizedFull;
                it.repaidShares = bs;
            } else {
                seized = col;
                rs = _mulDivUp(
                    _wDivUp(_mulDivUp(col, price, ORACLE_PRICE_SCALE), lif),
                    tbs + VIRTUAL_SHARES, tba + VIRTUAL_ASSETS);
                if (rs > bs) continue;        // cannot happen at HF < 1; never let Morpho underflow
                it.seized = col;
            }
            uint256 ra = _mulDivUp(rs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES);
            uint256 value = _mulDivDown(seized, price, ORACLE_PRICE_SCALE);
            uint256 premium = value > ra ? value - ra : 0;
            if (premium < minEach) continue;

            it.repaidAssets = ra;
            items[n++] = it;
            gross += premium;
            repaidTotal += ra;
            if (room != type(uint256).max) room -= seized;

            // Morpho.liquidate: totals shrink by repaid; position left without collateral → bad debt
            tbs -= rs;
            tba = tba > ra ? tba - ra : 0;
            if (seized == col && bs > rs) {
                uint256 bdShares = bs - rs;
                uint256 bdAssets = _min(tba, _mulDivUp(bdShares, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES));
                tba -= bdAssets;
                tbs -= bdShares;
            }
        }
    }

    // ── Sale of the seized collateral ─────────────────────────────────────────

    function _sell(Leg[] memory legs, address coll, address loan, uint256 seized) internal {
        uint256 n = legs.length;
        for (uint256 i = 0; i < n; ++i) {
            Leg memory leg = legs[i];
            uint256 amount = leg.amountIn == 0
                ? IERC20(coll).balanceOf(address(this))
                : seized * leg.amountIn / 10_000;
            if (amount == 0) continue;
            address tokenIn = coll;
            uint256 m = leg.hops.length;
            for (uint256 j = 0; j < m; ++j) {
                Hop memory hop = leg.hops[j];
                amount = _swap(hop, tokenIn, amount);
                tokenIn = hop.tokenOut;
            }
            if (tokenIn != loan) revert BadHop();
        }
    }

    function _swap(Hop memory hop, address tokenIn, uint256 amountIn) internal returns (uint256 out) {
        if (hop.kind == HOP_V3_POOL) {
            bool zeroForOne = tokenIn < hop.tokenOut;
            _tstore(T_EXPECTED_POOL, uint256(uint160(hop.target)));
            _tstore(T_MAX_PAY, amountIn);
            (int256 a0, int256 a1) = IV3Pool(hop.target).swap(
                address(this), zeroForOne, int256(amountIn),
                zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1,
                abi.encode(tokenIn)
            );
            _tstore(T_EXPECTED_POOL, 0);
            out = uint256(-(zeroForOne ? a1 : a0));
        } else if (hop.kind == HOP_AGGREGATOR) {
            if (!swapTargets[hop.target]) revert TargetNotAllowed();
            uint256 before = IERC20(hop.tokenOut).balanceOf(address(this));
            _approve(tokenIn, hop.target, amountIn);
            (bool ok,) = hop.target.call(hop.data);
            if (!ok) revert SwapFailed();
            _approve(tokenIn, hop.target, 0);
            out = IERC20(hop.tokenOut).balanceOf(address(this)) - before;
        } else {
            revert BadHop();
        }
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
    function _wDivUp(uint256 x, uint256 y) internal pure returns (uint256) { return _mulDivUp(x, WAD, y); }
    function _min(uint256 a, uint256 b) internal pure returns (uint256) { return a < b ? a : b; }

    function _wTaylorCompounded(uint256 x, uint256 n) internal pure returns (uint256) {
        uint256 first = x * n;
        uint256 second = _mulDivDown(first, first, 2 * WAD);
        uint256 third = _mulDivDown(second, first, 3 * WAD);
        return first + second + third;
    }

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
