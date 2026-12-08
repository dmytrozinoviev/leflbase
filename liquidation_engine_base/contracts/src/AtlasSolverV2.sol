// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * AtlasSolverV2 (ATLAS-SOLVER HOLD, 15.11.2026) = AtlasSolverV1 + mode HOLD.
 *
 * Why: winners of Atlas rounds keep the seized collateral instead of dumping it on DEX in the same tx — they bid
 * 86–96% of the premium, a same-tx seller loses 10–20% on $1–2M blocks (+ swap gas under the 6M solver limit).
 * HOLD (plan.mode = 1): flash loan → liquidate → supplyCollateral(seized) into the same Morpho market for this
 * contract → borrow the loan token up to plan.ltvBps of the collateral value → the rest of the flash from the
 * contract's own loan-token balance → repay the flash. The bid (+ Atlas gas) is paid in ETH: contract WETH first,
 * the missing part bought with the loan token on plan.bidPool (exact-out). Nothing is sent to the owner: the
 * position is unwound later by a keeper (`unwind`: repay / withdraw collateral / sell in chunks).
 * mode 0 = exactly V1 (sell in the same tx, leftovers → owner).
 *
 * V1 description, still valid for mode 0 — solver contract for Chainlink SVR / Atlas v1.6.4 on Base,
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
    function supplyCollateral(MarketParams memory marketParams, uint256 assets, address onBehalf, bytes memory data)
        external;
    function withdrawCollateral(MarketParams memory marketParams, uint256 assets, address onBehalf, address receiver)
        external;
    function borrow(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf,
                    address receiver) external returns (uint256, uint256);
    function repay(MarketParams memory marketParams, uint256 assets, uint256 shares, address onBehalf,
                   bytes memory data) external returns (uint256, uint256);
    function position(bytes32 id, address user)
        external view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral);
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

contract AtlasSolverV2 {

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

    struct Plan {
        MarketParams mp;
        address[] borrowers;   // candidates; healthy / repaid ones are skipped on-chain
        uint256 minEach;       // skip a position whose oracle premium is below this (loan units)
        uint256 maxSeized;     // cap on seized collateral; 0 = none
        Leg[] sell;
        BuyLeg[] buy;
        uint256 minProfitWeth; // WETH that must remain after the bid (mode 0 only)
        uint8   mode;          // 0 = sell in the same tx (V1), 1 = HOLD (collateral → Morpho, borrow the loan)
        uint256 ltvBps;        // HOLD: max borrowed / collateral value of our position after the borrow
        uint256 bidLoanMax;    // HOLD: loan units to borrow on top of the flash, swapped to ETH for the bid + gas
        address bidPool;       // HOLD: WETH/loan V3 pool for that swap (exact-out)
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

    // ── State ─────────────────────────────────────────────────────────────────

    IMorpho public immutable MORPHO;
    address public immutable ATLAS;
    address public immutable WETH;
    address public immutable owner;

    mapping(address => bool) public signers;   // EOAs allowed as solverOp.from (bonded in Atlas)
    mapping(address => bool) public keepers;   // EOAs allowed to unwind HOLD positions

    event Solved(bytes32 indexed marketId, uint256 liquidated, uint256 repaid, uint256 bid,
                 uint256 profitWeth);
    event ItemFailed(address indexed borrower);
    event Held(bytes32 indexed marketId, uint256 liquidated, uint256 repaid, uint256 seized, uint256 borrowed,
               uint256 bid);
    event Unwound(bytes32 indexed marketId, uint256 collSold, uint256 loanOut, uint256 repaid, uint256 debtLeft);

    error NotOwner();
    error InvalidEntry();
    error InvalidCaller();
    error BadCallback();
    error BadHop();
    error NothingToLiquidate();
    error ProfitTooLow(uint256 wethAfterRepay, uint256 need);
    error TokenCallFailed();
    error EthTransferFailed();
    error LtvTooHigh(uint256 borrowed, uint256 collValue);
    error SlippageTooHigh(uint256 out, uint256 minOut);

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

    function setKeeper(address k, bool allowed) external onlyOwner { keepers[k] = allowed; }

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

        // ── pay the bid in ETH (HOLD: buy the missing ETH with the loan token) ──
        if (p.mode == 1) _fundEth(p, bidAmount);
        if (bidAmount > address(this).balance) IWETH(WETH).withdraw(bidAmount - address(this).balance);
        (bool ok,) = executionEnvironment.call{value: bidAmount}("");
        if (!ok) revert EthTransferFailed();

        // ── Atlas gas from the proceeds, not the bond: ETH sent to reconcile counts as repayment, and the surplus
        // over the real charge is credited back to our Atlas account in _settle (GasAccounting v1.6.4). The bond is
        // approved only as a fallback (reconcile caps it at the bonded balance). ──
        (uint256 gasLiability, uint256 borrowLiability) = IAtlas(ATLAS).shortfall();
        uint256 pay = gasLiability + borrowLiability;
        if (p.mode == 1) _fundEth(p, pay);
        if (pay > address(this).balance) {
            uint256 need = pay - address(this).balance;
            uint256 w = IERC20(WETH).balanceOf(address(this));
            IWETH(WETH).withdraw(need < w ? need : w);
        }
        IAtlas(ATLAS).reconcile{value: pay < address(this).balance ? pay : address(this).balance}(gasLiability);

        uint256 wethLeft = IERC20(WETH).balanceOf(address(this));
        if (p.mode == 1) {
            // HOLD: proceeds stay here (collateral in Morpho, loan-token buffer, WETH for the next bids)
            (, uint128 bsh, uint128 col) = MORPHO.position(id, address(this));
            emit Held(id, n, repaidTotal, col, uint256(bsh), bidAmount);
            return;
        }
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
        if (msg.sender != address(MORPHO)) revert BadCallback();
        uint256 f = _tload(T_IN_FLASH);
        if (f == 2) {
            _unwindCb(assets, data);
            return;
        }
        if (f != 1) revert BadCallback();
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
        if (p.mode == 1) {
            _hold(p, seized, assets, loanOwn);
            return;
        }
        _sell(p.sell, coll, loan, seized);

        uint256 need = assets + loanOwn;
        uint256 have = IERC20(loan).balanceOf(address(this));
        if (have < need && loan != WETH) _buy(p.buy, loan, need - have);
    }

    // ── HOLD ──────────────────────────────────────────────────────────────────

    /// inside the flash: optional partial sale (p.sell), the rest of the seized collateral → our Morpho position,
    /// borrow FIRST (up to ltvBps of our position) what the flash repayment + the bid swap need, our own loan-token
    /// balance covers only the rest (if it can't, the flash pull-back reverts the round). LTV check at the end.
    function _hold(Plan memory p, uint256 seized, uint256 assets, uint256 loanOwn) internal {
        address loan = p.mp.loanToken;
        address coll = p.mp.collateralToken;
        if (p.sell.length != 0) _sell(p.sell, coll, loan, seized);
        uint256 keep = _min(seized, IERC20(coll).balanceOf(address(this)));
        if (IERC20(coll).allowance(address(this), address(MORPHO)) < keep) {
            _approve(coll, address(MORPHO), type(uint256).max);
        }
        if (keep != 0) MORPHO.supplyCollateral(p.mp, keep, address(this), "");
        uint256 want = assets + p.bidLoanMax;                  // flash back + loan for the bid swap
        uint256 bal = IERC20(loan).balanceOf(address(this));
        uint256 fromFlash = bal > loanOwn ? bal - loanOwn : 0; // flash leftover (Morpho rounding slack)
        uint256 need = want > fromFlash ? want - fromFlash : 0;
        uint256 cap = _borrowRoom(p.mp, p.ltvBps);
        uint256 b = need < cap ? need : cap;
        if (b != 0) MORPHO.borrow(p.mp, b, 0, address(this), address(this));
        _checkLtv(p.mp, p.ltvBps);
    }

    /// loan units we may still borrow on our position keeping LTV ≤ ltvBps (0.1% under, for rounding)
    function _borrowRoom(MarketParams memory mp, uint256 ltvBps) internal view returns (uint256) {
        bytes32 id = keccak256(abi.encode(mp));
        (, uint128 bsh, uint128 col) = MORPHO.position(id, address(this));
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 borrowed = _mulDivUp(bsh, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        uint256 lim = _mulDivDown(col, IOracle(mp.oracle).price(), ORACLE_PRICE_SCALE) * ltvBps / 10_000 * 999 / 1000;
        return lim > borrowed ? lim - borrowed : 0;
    }

    function _checkLtv(MarketParams memory mp, uint256 ltvBps) internal view {
        bytes32 id = keccak256(abi.encode(mp));
        (, uint128 bsh, uint128 col) = MORPHO.position(id, address(this));
        if (bsh == 0) return;
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 borrowed = _mulDivUp(bsh, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        uint256 value = _mulDivDown(col, IOracle(mp.oracle).price(), ORACLE_PRICE_SCALE);
        if (borrowed * 10_000 > value * ltvBps) revert LtvTooHigh(borrowed, value);
    }

    /// make `needWei` ETH available (ETH + WETH here first, the rest bought with the loan token, exact-out)
    function _fundEth(Plan memory p, uint256 needWei) internal {
        uint256 have = address(this).balance + IERC20(WETH).balanceOf(address(this));
        if (have >= needWei || p.mp.loanToken == WETH) return;
        _swapOut(p.bidPool, p.mp.loanToken, WETH, needWei - have);
    }

    /// keeper: sell `collAmount` of the HOLD position without breaking its health — flash `repayLoan` of the loan
    /// token → repay that much of our debt (all of it by shares if it covers the debt) → withdraw `collAmount` →
    /// sell it by `sell` legs (must end in the loan token) → the flash is pulled back from the proceeds (+ buffer).
    /// `minLoanOut` guards the sale. Leftover loan tokens then repay more debt. repayLoan = 0: no flash (debt 0).
    function unwind(MarketParams calldata mp, uint256 collAmount, Leg[] calldata sell, uint256 repayLoan,
                    uint256 minLoanOut) external
    {
        if (!keepers[msg.sender] && msg.sender != owner) revert InvalidCaller();
        bytes32 id = keccak256(abi.encode(mp));
        address loan = mp.loanToken;
        if (IERC20(loan).allowance(address(this), address(MORPHO)) < type(uint128).max) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }
        uint256 before = IERC20(loan).balanceOf(address(this));
        if (repayLoan != 0) {
            _tstore(T_IN_FLASH, 2);
            MORPHO.flashLoan(loan, repayLoan, abi.encode(mp, collAmount, sell));
            _tstore(T_IN_FLASH, 0);
        } else if (collAmount != 0) {
            _withdrawAndSell(mp, collAmount, sell);
        }
        uint256 afterBal = IERC20(loan).balanceOf(address(this));
        uint256 out = afterBal + repayLoan > before ? afterBal + repayLoan - before : 0;   // sale proceeds
        if (out < minLoanOut) revert SlippageTooHigh(out, minLoanOut);
        uint256 rep = _repayAll(mp, id);
        (, uint128 bsh,) = MORPHO.position(id, address(this));
        emit Unwound(id, collAmount, out, repayLoan + rep, bsh);
    }

    function _unwindCb(uint256 assets, bytes calldata data) internal {
        (MarketParams memory mp, uint256 collAmount, Leg[] memory sell) = abi.decode(data, (MarketParams, uint256, Leg[]));
        bytes32 id = keccak256(abi.encode(mp));
        (, uint128 bsh,) = MORPHO.position(id, address(this));
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 debt = _mulDivUp(bsh, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        if (bsh != 0) {
            if (assets >= debt) MORPHO.repay(mp, 0, bsh, address(this), "");
            else MORPHO.repay(mp, assets, 0, address(this), "");
        }
        if (collAmount != 0) _withdrawAndSell(mp, collAmount, sell);
    }

    function _withdrawAndSell(MarketParams memory mp, uint256 collAmount, Leg[] memory sell) internal {
        MORPHO.withdrawCollateral(mp, collAmount, address(this), address(this));
        _sell(sell, mp.collateralToken, mp.loanToken, collAmount);
    }

    function _repayAll(MarketParams memory mp, bytes32 id) internal returns (uint256 repaid) {
        (, uint128 bsh,) = MORPHO.position(id, address(this));
        if (bsh == 0) return 0;
        uint256 bal = IERC20(mp.loanToken).balanceOf(address(this));
        if (bal == 0) return 0;
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        uint256 debt = _mulDivUp(bsh, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES) + 1;
        if (bal >= debt) {
            (repaid,) = MORPHO.repay(mp, 0, bsh, address(this), "");        // full: by shares, no dust
        } else {
            (repaid,) = MORPHO.repay(mp, bal, 0, address(this), "");
        }
    }

    /// owner: withdraw collateral of a position (after the debt is repaid, or within health) to this contract
    function withdrawCollateral(MarketParams calldata mp, uint256 amount) external onlyOwner {
        MORPHO.withdrawCollateral(mp, amount, address(this), address(this));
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
