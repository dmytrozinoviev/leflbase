// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * AtlasSolverV3 (AGG-LEG, 16.11.2026) = AtlasSolverV1 + one optional aggregator leg with a fallback to our own pools.
 *
 * Why: in the Atlas auction we lose on the price of the same-tx collateral sale (cbBTC: median 0.18% of the debt to
 * the winner, review 14–15.11 §5). KyberSwap's gas-aware route (market makers, ~0.3M gas, one path) pays +0.1…+0.17%
 * of the value over our pools on 3–20 cbBTC and its quote stays executable for 15+ s (16.11 measurements).
 *
 * plan.agg (router = 0 → exactly V1): right after the liquidations, sell `agg.amountIn` of the seized collateral with
 * the prebuilt router calldata (`agg.data`, recipient = this contract, min-return inside the calldata). The router
 * must be whitelisted by the owner (`setRouter`). The approval is exactly `amountIn` and is reset to 0 after the call.
 * If the call reverts (stale quote, min-return, MM gone) or the router is not allowed or amountIn > seized, NOTHING is
 * sold through it and the legs sell everything as in V1 — fallback, not a revert. Legs' bps then apply to what is
 * left after the aggregator (seized − sold), the `bps = 0` leg still takes the whole unsold balance.
 *
 * V1 description (unchanged below) — solver contract for Chainlink SVR / Atlas v1.6.4 on Base,
 * Morpho Blue liquidations, flash model (no inventory):
 *
 *   Atlas.metacall → (userOp = SVR transmit, new oracle price) → atlasSolverCall
 *     → Morpho.flashLoan(loan) → liquidate the planned borrowers (plan = V7 `_plan`, on-chain sizing)
 *     → sell the seized collateral by exact-in legs (V3 pools, may end in WETH or in the loan token)
 *     → buy back the missing loan token with WETH by exact-out legs (single V3 pool each)
 *     → repay the flash
 *   → pay `bidAmount` ETH to the Execution Environment, pay Atlas gas from the proceeds (bond = fallback only)
 *   → everything left (WETH / loan / collateral) → owner.
 *
 * Reverts (= solver failure, our solverOp gas is charged to the bond) when nothing is liquidatable or the round
 * leaves less than `minProfitWeth` after the bid. The bot simulates before signing, so a revert is a race loss.
 *
 * Interface of `atlasSolverCall` and the reconcile/payBids tail follow Atlas `SolverBase` (FastLane-Labs/atlas
 * v1.6.4, src/contracts/solver/SolverBase.sol), rewritten without solady.
 */

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

interface IWETH {
    function deposit() external payable;
    function withdraw(uint256 wad) external;
}

interface IAtlas {
    function shortfall() external view returns (uint256 gasLiability, uint256 borrowLiability);
    function reconcile(uint256 maxApprovedGasSpend) external payable returns (uint256 owed);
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
        MarketParams memory marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes memory data
    ) external returns (uint256, uint256);
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
    function market(bytes32 id)
        external view
        returns (uint128, uint128, uint128, uint128, uint128, uint128);
    function extSloads(bytes32[] calldata slots) external view returns (bytes32[] memory);
}

interface IIrm {
    function borrowRateView(MarketParams calldata marketParams, Market calldata market) external view returns (uint256);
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

contract AtlasSolverV3 {

    // ── Plan (abi-encoded into solverOp.data) ─────────────────────────────────

    struct Hop {
        address pool;       // V3-style pool (Uniswap V3 / Aerodrome Slipstream / Pancake V3)
        address tokenOut;
    }

    /// exact-in sale of a share of the seized collateral
    struct Leg {
        uint256 bps;        // share of the seized collateral; 0 = everything still unsold
        Hop[]   hops;       // must end in WETH or in the loan token
    }

    /// exact-out purchase of the missing loan token, paid in WETH, one pool
    struct BuyLeg {
        address pool;       // WETH/loan pool
        uint256 bps;        // share of the missing loan amount; 0 = the rest
    }

    /// optional sale of a part of the seized collateral through a whitelisted aggregator router
    struct AggLeg {
        address router;     // 0 = no aggregator leg (V1 behaviour)
        uint256 amountIn;   // collateral sold through the router (fixed in the calldata)
        address tokenOut;   // WETH or the loan token
        bytes   data;       // router calldata (recipient = this contract, min-return inside)
    }

    struct Plan {
        MarketParams mp;
        address[] borrowers;   // candidates; healthy / repaid ones are skipped on-chain
        uint256 minEach;       // skip a position whose oracle premium is below this (loan units)
        uint256 maxSeized;     // cap on seized collateral; 0 = none
        Leg[] sell;
        BuyLeg[] buy;
        uint256 minProfitWeth; // WETH that must remain after the bid
        AggLeg agg;
    }

    struct Item {
        address borrower;
        uint256 seized;
        uint256 repaidShares;
        uint256 repaidAssets;
    }

    // ── Constants ─────────────────────────────────────────────────────────────

    uint256 internal constant WAD = 1e18;
    uint256 internal constant ORACLE_PRICE_SCALE = 1e36;
    uint256 internal constant MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18;
    uint256 internal constant LIQUIDATION_CURSOR = 0.3e18;
    uint256 internal constant VIRTUAL_SHARES = 1e6;
    uint256 internal constant VIRTUAL_ASSETS = 1;
    uint256 internal constant POSITION_SLOT = 2;

    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    bytes32 internal constant T_IN_FLASH      = keccak256("as1.inFlash");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("as1.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("as1.maxPay");
    bytes32 internal constant T_AGG_OUT       = keccak256("as3.aggOut");

    // ── State ─────────────────────────────────────────────────────────────────

    IMorpho public immutable MORPHO;
    address public immutable ATLAS;
    address public immutable WETH;
    address public immutable owner;

    mapping(address => bool) public signers;   // EOAs allowed as solverOp.from (bonded in Atlas)
    mapping(address => bool) public routers;   // aggregator routers allowed in plan.agg

    event Solved(bytes32 indexed marketId, uint256 liquidated, uint256 repaid, uint256 bid,
                 uint256 profitWeth);
    event ItemFailed(address indexed borrower);
    /// ok = the router call went through; sold / out = collateral spent and tokenOut received (0 / 0 on fallback)
    event AggLegResult(address indexed router, bool ok, uint256 sold, uint256 out);

    error NotOwner();
    error InvalidEntry();
    error InvalidCaller();
    error BadCallback();
    error BadHop();
    error NothingToLiquidate();
    error ProfitTooLow(uint256 wethAfterRepay, uint256 need);
    error TokenCallFailed();
    error EthTransferFailed();

    constructor(address morpho, address atlas, address weth) {
        MORPHO = IMorpho(morpho);
        ATLAS = atlas;
        WETH = weth;
        owner = msg.sender;
    }

    receive() external payable {}

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    function setSigner(address s, bool allowed) external onlyOwner { signers[s] = allowed; }

    function setRouter(address r, bool allowed) external onlyOwner { routers[r] = allowed; }

    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        _transfer(token, owner, (amount == 0 || amount > bal) ? bal : amount);
    }

    function withdrawETH() external onlyOwner {
        (bool ok,) = owner.call{value: address(this).balance}("");
        if (!ok) revert EthTransferFailed();
    }

    // ── Atlas entry ───────────────────────────────────────────────────────────

    function atlasSolverCall(
        address solverOpFrom,
        address executionEnvironment,
        address bidToken,
        uint256 bidAmount,
        bytes calldata solverOpData,
        bytes calldata /* forwardedData */
    ) external payable {
        if (msg.sender != ATLAS) revert InvalidEntry();
        if (!signers[solverOpFrom]) revert InvalidCaller();
        if (bidToken != address(0)) revert InvalidEntry();   // SVR bids are in ETH

        Plan memory p = abi.decode(solverOpData, (Plan));
        (bytes32 id, uint256 n, uint256 repaidTotal) = _solve(p);
        address loan = p.mp.loanToken;
        address coll = p.mp.collateralToken;

        // ── pay the bid in ETH ──
        if (bidAmount > address(this).balance) IWETH(WETH).withdraw(bidAmount - address(this).balance);
        (bool ok,) = executionEnvironment.call{value: bidAmount}("");
        if (!ok) revert EthTransferFailed();

        // ── Atlas gas from the proceeds, not the bond: ETH sent to reconcile counts as repayment, and the surplus
        // over the real charge is credited back to our Atlas account in _settle (GasAccounting v1.6.4). The bond is
        // approved only as a fallback (reconcile caps it at the bonded balance). ──
        (uint256 gasLiability, uint256 borrowLiability) = IAtlas(ATLAS).shortfall();
        uint256 pay = gasLiability + borrowLiability;
        if (pay > address(this).balance) {
            uint256 need = pay - address(this).balance;
            uint256 w = IERC20(WETH).balanceOf(address(this));
            IWETH(WETH).withdraw(need < w ? need : w);
        }
        IAtlas(ATLAS).reconcile{value: pay < address(this).balance ? pay : address(this).balance}(gasLiability);

        uint256 wethLeft = IERC20(WETH).balanceOf(address(this));
        if (wethLeft < p.minProfitWeth) revert ProfitTooLow(wethLeft, p.minProfitWeth);

        emit Solved(id, n, repaidTotal, bidAmount, wethLeft);

        if (wethLeft > 0) _transfer(WETH, owner, wethLeft);
        uint256 l = IERC20(loan).balanceOf(address(this));
        if (l > 0) _transfer(loan, owner, l);
        uint256 c = IERC20(coll).balanceOf(address(this));
        if (c > 0) _transfer(coll, owner, c);
    }

    /// plan → flash → liquidate → sell → buy back → repay. Leaves the proceeds (WETH / loan / collateral) here.
    function _solve(Plan memory p) internal returns (bytes32 id, uint256 n, uint256 repaidTotal) {
        id = keccak256(abi.encode(p.mp));
        Item[] memory items;
        (items, n, repaidTotal) = _plan(p.mp, id, p.borrowers, p.minEach, p.maxSeized);
        if (n == 0) revert NothingToLiquidate();
        assembly ("memory-safe") { mstore(items, n) }
        uint256 collBefore = IERC20(p.mp.collateralToken).balanceOf(address(this));
        _tstore(T_IN_FLASH, 1);
        // +n: Morpho rounds repaidAssets up per liquidation; slack only
        MORPHO.flashLoan(p.mp.loanToken, repaidTotal + n, abi.encode(p, items, collBefore));
        _tstore(T_IN_FLASH, 0);
    }

    // ── Flash-loan callback ───────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_FLASH) != 1) revert BadCallback();
        (Plan memory p, Item[] memory items, uint256 collBefore) = abi.decode(data, (Plan, Item[], uint256));
        address loan = p.mp.loanToken;
        address coll = p.mp.collateralToken;

        // loan we own before the flash (normally 0) must not be spent on the repay
        uint256 loanOwn = IERC20(loan).balanceOf(address(this)) - assets;
        // Morpho pulls the repaid assets (transferFrom) on liquidate and the flash back after this callback
        if (IERC20(loan).allowance(address(this), address(MORPHO)) < assets + loanOwn) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }

        for (uint256 i = 0; i < items.length; ++i) {
            Item memory it = items[i];
            try MORPHO.liquidate(p.mp, it.borrower, it.seized, it.repaidShares, "") returns (uint256, uint256) {
            } catch {
                emit ItemFailed(it.borrower);
            }
        }

        uint256 seized = IERC20(coll).balanceOf(address(this)) - collBefore;
        _sell(p.sell, coll, loan, _aggSell(p.agg, coll, loan, seized));

        uint256 need = assets + loanOwn;
        uint256 have = IERC20(loan).balanceOf(address(this));
        if (have < need && loan != WETH) _buy(p.buy, loan, need - have);
    }

    // ── Plan: Morpho's own liquidation sizing (V7 `_plan`) ────────────────────

    function _plan(MarketParams memory mp, bytes32 id, address[] memory borrowers, uint256 minEach,
                   uint256 maxSeized)
        internal view returns (Item[] memory items, uint256 n, uint256 repaidTotal)
    {
        uint256 room = maxSeized == 0 ? type(uint256).max : maxSeized;
        uint256 len = borrowers.length;
        items = new Item[](len);
        if (len == 0) return (items, 0, 0);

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
            uint256 bs = uint128(v);
            uint256 col = v >> 128;
            if (bs == 0) continue;

            uint256 borrowed = _mulDivUp(bs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES);
            uint256 maxBorrow = _wMulDown(_mulDivDown(col, price, ORACLE_PRICE_SCALE), mp.lltv);
            if (maxBorrow >= borrowed) continue;

            Item memory it;
            it.borrower = borrowers[i];
            uint256 seizedFull = _mulDivDown(
                _wMulDown(_mulDivDown(bs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES), lif),
                ORACLE_PRICE_SCALE, price);
            uint256 seized;
            uint256 rs;
            if (_min(seizedFull, col) > room) {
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
                if (rs > bs) continue;
                it.seized = col;
            }
            uint256 ra = _mulDivUp(rs, tba + VIRTUAL_ASSETS, tbs + VIRTUAL_SHARES);
            uint256 value = _mulDivDown(seized, price, ORACLE_PRICE_SCALE);
            uint256 premium = value > ra ? value - ra : 0;
            if (premium < minEach) continue;

            it.repaidAssets = ra;
            items[n++] = it;
            repaidTotal += ra;
            if (room != type(uint256).max) room -= seized;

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

    // ── Sale / buy-back ───────────────────────────────────────────────────────

    function _sell(Leg[] memory legs, address coll, address loan, uint256 seized) internal {
        for (uint256 i = 0; i < legs.length; ++i) {
            Leg memory leg = legs[i];
            uint256 amount = leg.bps == 0
                ? IERC20(coll).balanceOf(address(this))
                : seized * leg.bps / 10_000;
            if (amount == 0) continue;
            address tokenIn = coll;
            for (uint256 j = 0; j < leg.hops.length; ++j) {
                amount = _swapIn(leg.hops[j].pool, tokenIn, leg.hops[j].tokenOut, amount);
                tokenIn = leg.hops[j].tokenOut;
            }
            if (tokenIn != WETH && tokenIn != loan) revert BadHop();
        }
    }

    /// @return left collateral the legs still have to sell (= seized when the aggregator leg is absent or failed)
    function _aggSell(AggLeg memory a, address coll, address loan, uint256 seized) internal returns (uint256 left) {
        left = seized;
        _tstore(T_AGG_OUT, 0);
        if (a.router == address(0) || a.amountIn == 0) return left;
        if (a.amountIn > seized || !_routerOk(a.router) || (a.tokenOut != WETH && a.tokenOut != loan)
            || a.router == coll || a.router == loan || a.router == WETH || a.router == address(MORPHO)
            || a.router == ATLAS) {
            emit AggLegResult(a.router, false, 0, 0);
            return left;
        }
        uint256 collBal = IERC20(coll).balanceOf(address(this));
        uint256 outBal = IERC20(a.tokenOut).balanceOf(address(this));
        _approve(coll, a.router, a.amountIn);
        (bool ok,) = a.router.call(a.data);
        _approve(coll, a.router, 0);
        if (!ok) {
            emit AggLegResult(a.router, false, 0, 0);
            return left;
        }
        uint256 sold = collBal - IERC20(coll).balanceOf(address(this));   // ≤ amountIn: the approval caps it
        uint256 out = IERC20(a.tokenOut).balanceOf(address(this)) - outBal;
        _tstore(T_AGG_OUT, out);
        emit AggLegResult(a.router, true, sold, out);
        left = seized - sold;
    }

    function _routerOk(address r) internal view virtual returns (bool) { return routers[r]; }

    function _buy(BuyLeg[] memory legs, address loan, uint256 missing) internal {
        uint256 left = missing;
        for (uint256 i = 0; i < legs.length && left != 0; ++i) {
            uint256 amt = (legs[i].bps == 0 || i == legs.length - 1) ? left : missing * legs[i].bps / 10_000;
            if (amt > left) amt = left;
            if (amt == 0) continue;
            _swapOut(legs[i].pool, WETH, loan, amt);
            left -= amt;
        }
        if (left != 0) revert BadHop();
    }

    function _swapIn(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        bool zeroForOne = tokenIn < tokenOut;
        _tstore(T_EXPECTED_POOL, uint256(uint160(pool)));
        _tstore(T_MAX_PAY, amountIn);
        (int256 a0, int256 a1) = IV3Pool(pool).swap(
            address(this), zeroForOne, int256(amountIn),
            zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1, abi.encode(tokenIn));
        _tstore(T_EXPECTED_POOL, 0);
        return uint256(-(zeroForOne ? a1 : a0));
    }

    function _swapOut(address pool, address tokenIn, address tokenOut, uint256 amountOut) internal {
        bool zeroForOne = tokenIn < tokenOut;
        _tstore(T_EXPECTED_POOL, uint256(uint160(pool)));
        _tstore(T_MAX_PAY, IERC20(tokenIn).balanceOf(address(this)));
        (int256 a0, int256 a1) = IV3Pool(pool).swap(
            address(this), zeroForOne, -int256(amountOut),
            zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1, abi.encode(tokenIn));
        _tstore(T_EXPECTED_POOL, 0);
        if (uint256(-(zeroForOne ? a1 : a0)) < amountOut) revert BadHop();   // price limit hit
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
