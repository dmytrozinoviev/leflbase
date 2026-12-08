// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MoonwellLiquidatorV6 (Base, Moonwell = Compound v2 fork) = V5 + same-market liquidation on a dry market
 * @notice MWV6 (15.11.2026): night 14→15.11 Moonwell USDC→USDC $3 551 (tx 0x7650b80d, 0x86894b45) and $746
 *         (0xc1b144a4) went to a competitor while mUSDC cash was $0.0018 (utilisation 100%). V5 sized a same-market
 *         repay down to the cash (redeem ≤ cash + our repay) → nothing; the competitor repaid the full close factor,
 *         redeemed only its own repay back and kept the rest of the seized mUSDC (sold it in a Uniswap V4 pool).
 *         V6, same market only (mColl == mLoan): the cash clamp is dropped; inside the flash the redeem takes
 *         min(seized, what the cash can pay) and the remaining seized mTokens stay in this contract
 *         (owner `withdraw(mToken)` later; they are a USDC claim that earns the 100%-utilisation rate).
 *         ProfitTooLow counts kept mTokens at exchangeRateStored. Event MoonwellKept(borrower, mColl, tokens, value).
 *         Other markets: exactly V5.
 *
 * V5 header:
 * @title  MoonwellLiquidatorV5 (Base, Moonwell = Compound v2 fork) = V4 + cheap exit when the borrower is already taken
 * @notice MWV5 (14.11.2026): night 13→14.11 two paid shots (cbXRP 0x35a1481b, 0x16a99195) landed 2–3 blocks after a
 *         competitor's paid liquidation of the same borrower: liquidatePaid still saw HEALTHY at the cached price →
 *         flash → wrapper failed → Skipped(PAID_FAILED) at 0.84–1.17M gas (−$21). V5 takes a floor on the
 *         borrower's stored debt (mLoan.borrowBalanceStored) packed into bits 64..127 of `deadline` as
 *         mantissa << exponent (bits 72..127 = 56-bit mantissa, bits 64..71 = exponent; 0 = no floor):
 *           0. before anything else: borrowBalanceStored(borrower) < floor → Skipped(TAKEN), ~10k gas of reads.
 *         A competitor's liquidation repays up to the close factor (50%), the stored debt only grows with
 *         interest — the engine packs ~75% of the debt it planned on. Bits 0..63 and 128+ mean what they meant in V4.
 *
 * V4 header:
 * @title  MoonwellLiquidatorV4 (Base, Moonwell = Compound v2 fork) = V3 + cheap exit on the collateral cash
 * @notice MWV4 (13.11.2026): 13:32 three shots on one cbETH cash (~$109) that competitors drained in 3 blocks:
 *         V3 clamped repay to the 0.00003 cbETH left, flashed, liquidated, redeemed, swapped and only then
 *         reverted ProfitTooLow — 1.9–3.6M gas each, −$16.8 in priority fee. V4 takes a floor on our redeem
 *         (collateral underlying) packed into the high 128 bits of `deadline` (low 64 bits = unix ts, as before;
 *         ABI and selectors unchanged, a V3-style deadline = no floor):
 *           1. before anything else (no accrue, no getAccountLiquidity): getCash(mColl) < floor → Skipped(NO_CASH)
 *           2. after the on-chain sizing (close factor / collateral / cash clamps): redeem < floor → Skipped(SHRUNK)
 *         Both exits cost tens of thousands of gas instead of millions.
 *
 * V3 header:
 * @title  MoonwellLiquidatorV3 (Base, Moonwell = Compound v2 fork)
 * @notice V1 (direct liquidation, unchanged) + MW-PAID (19.10.2026): the paid OEV path
 *         `ChainlinkOEVWrapper.updatePriceEarlyAndLiquidate` — fired in the transmit block instead of
 *         waiting for N* (= transmit + maxRoundDelay), where a paying competitor takes the borrower first
 *         (18.10 21:09 AERO, 0x59D7E90b at N*−5, idx 92). docs/2026-10_MOONWELL/2026-10-19_MW_PAID.md.
 *
 * liquidatePaid = one shot for both outcomes of the race:
 *   price already applied (shortfall > 0: someone paid before us, or N* passed) → V1 path, full bonus;
 *   still HEALTHY at the cached price → wrapper.updatePriceEarlyAndLiquidate: the wrapper pulls `repay`,
 *   applies the round (cachedRoundId = roundId), liquidates, keeps 70% of (seized − repay) by Chainlink
 *   prices, sends us repay + 30% in mColl. The wrapper call is try/caught inside the flash callback: a
 *   failed paid unlock (taken, healthy at the new price too) rolls back with its pulled repay — the flash
 *   is repaid from what we still hold and the shot ends as MoonwellSkipped(SKIP_PAID_FAILED).
 *
 * Flow (one tx, one external entry point):
 *   precheck + sizing (accrues both markets, then views) ── nothing to take → emit Skipped, return
 *   └─ MORPHO.flashLoan(loanUnderlying, repay, data)              (Morpho Blue flash, 0% fee)
 *        └─ onMorphoFlashLoan: mLoan.liquidateBorrow(borrower, repay, mColl)   error code ≠ 0 → revert
 *                              mColl.redeem(all seized mTokens)                  error code ≠ 0 → revert
 *                              mWETH pays raw ETH (MWethDelegate → WethUnwrapper) → WETH.deposit
 *                              sell collateral underlying along `legs` (v5 swap code, verbatim)
 *                              balance ≥ flash + minProfit, else ProfitTooLow
 *        Morpho pulls `repay` of the loan token back after the callback.
 *   └─ sweep the profit (loan token) and any unsold collateral to the owner.
 *
 * Why the precheck accrues (MW-R7): MToken.liquidateBorrowInternal accrues the borrowed AND the
 * collateral market, then Comptroller.liquidateBorrowAllowed reads getAccountLiquidityInternal
 * (stored balances of every other market). Calling accrueInterest() on the same two markets first
 * makes getAccountLiquidity() return exactly the verdict liquidateBorrow will reach — including the
 * "crossed by interest only" class — and the second accrue inside liquidateBorrow is a no-op.
 *
 * Why sizing is clamped on-chain: the borrow grows every second and competitors take partial
 * bites, so the off-chain size is a ceiling, not a promise. repay is cut to (a) close factor ×
 * borrowBalance, (b) what the borrower's collateral can pay for (else LIQUIDATE_SEIZE_TOO_MUCH
 * reverts deep inside), (c) the collateral market's cash (else redeem fails with
 * TOKEN_INSUFFICIENT_CASH — mUSDC sat at 0 cash for weeks, MW-R1).
 *
 * Compound v2 returns error codes instead of reverting (MW-R7): a "successful" liquidateBorrow
 * that returned 3 liquidated nothing. Every code is checked.
 *
 * Callback safety: onMorphoFlashLoan only inside our own liquidate() (transient flag), swap
 * callbacks only from the pool we are calling (transient expected pool), as in v5.
 */

// ── Interfaces ────────────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

interface IWETH {
    function deposit() external payable;
}

interface IMorphoFlash {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface IComptroller {
    function getAccountLiquidity(address account) external view returns (uint256, uint256, uint256);
    function liquidateCalculateSeizeTokens(address mBorrowed, address mCollateral, uint256 repay)
        external view returns (uint256, uint256);
    function closeFactorMantissa() external view returns (uint256);
    function seizeGuardianPaused() external view returns (bool);
}

interface IMToken {
    function underlying() external view returns (address);
    function accrueInterest() external returns (uint256);
    function borrowBalanceStored(address account) external view returns (uint256);
    function balanceOf(address account) external view returns (uint256);
    function exchangeRateStored() external view returns (uint256);
    function getCash() external view returns (uint256);
    function protocolSeizeShareMantissa() external view returns (uint256);
    function liquidateBorrow(address borrower, uint256 repayAmount, address mTokenCollateral) external returns (uint256);
    function redeem(uint256 redeemTokens) external returns (uint256);
    function redeemUnderlying(uint256 redeemAmount) external returns (uint256);
}

interface IOEVWrapper {
    function updatePriceEarlyAndLiquidate(address borrower, uint256 repayAmount, address mTokenCollateral,
                                          address mTokenLoan) external;
    function priceFeed() external view returns (address);
    function cachedRoundId() external view returns (uint256);
    function maxRoundDelay() external view returns (uint256);
}

interface IAggregatorV3 {
    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80);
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

// ── Main contract ─────────────────────────────────────────────────────────────

contract MoonwellLiquidatorV6 {

    // ── Routing (same encoding as MorphoLiquidatorV5) ─────────────────────────

    uint8 public constant HOP_V3_POOL    = 0;  // target = UniV3-style pool, tokenIn→tokenOut
    uint8 public constant HOP_AGGREGATOR = 1;  // target = whitelisted router, data = calldata

    struct Hop {
        uint8   kind;
        address target;
        address tokenOut;
        bytes   data;       // HOP_AGGREGATOR only: the router calldata
    }

    /// amountIn = collateral underlying fed into the first hop; 0 = everything still unsold.
    /// No legs at all = collateral and loan underlying are the same token (e.g. WETH/WETH).
    struct Leg {
        uint256 amountIn;
        Hop[]   hops;
    }

    // ── Precheck skip reasons (event + checkLiquidatable) ─────────────────────

    uint8 public constant OK                = 0;
    uint8 public constant SKIP_HEALTHY      = 1;  // shortfall 0: price not applied yet / recovered / taken
    uint8 public constant SKIP_NO_DEBT      = 2;  // no borrow left in mLoan
    uint8 public constant SKIP_NO_COLLATERAL= 3;  // no mColl balance to seize
    uint8 public constant SKIP_EXPIRED      = 4;  // deadline passed
    uint8 public constant SKIP_NO_CASH      = 5;  // collateral market cannot pay out even 1 unit
    uint8 public constant SKIP_PAUSED       = 6;  // seizeGuardianPaused — seize would revert
    uint8 public constant SKIP_COMPTROLLER  = 7;  // accrue / liquidity / seize-calc returned an error code
    uint8 public constant SKIP_PAID_FAILED  = 8;  // paid unlock reverted (taken / healthy at the new price too)
    uint8 public constant SKIP_SHRUNK       = 9;  // V4: on-chain size clamped below the caller's redeem floor
    uint8 public constant SKIP_TAKEN        = 10; // V5: borrower's stored debt below the caller's floor — taken first

    uint256 internal constant EXP = 1e18;

    // UniV3 TickMath bounds, +1/−1 = "no price limit".
    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    // Transient slots.
    bytes32 internal constant T_IN_FLASH      = keccak256("mw1.inFlash");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("mw1.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("mw1.maxPay");
    bytes32 internal constant T_SEIZED        = keccak256("mw1.seized");     // callback → event
    bytes32 internal constant T_REDEEMED      = keccak256("mw1.redeemed");
    bytes32 internal constant T_PAID          = keccak256("mw3.paid");       // 1 = paid unlock went through, 2 = failed
    bytes32 internal constant T_KEPT          = keccak256("mw6.kept");       // V6: seized mTokens kept (dry market)

    // ── State ─────────────────────────────────────────────────────────────────

    IMorphoFlash public immutable MORPHO;
    IComptroller public immutable COMPTROLLER;
    address public immutable WETH;
    address public immutable owner;

    mapping(address => bool) public operators;
    mapping(address => bool) public swapTargets;   // aggregator routers allowed in HOP_AGGREGATOR

    // ── Events ────────────────────────────────────────────────────────────────

    event MoonwellLiquidated(
        address indexed borrower,
        address indexed mLoan,
        address indexed mColl,
        uint256 repaid,          // loan underlying
        uint256 seizedTokens,    // mColl received by us (after the 3% protocol share)
        uint256 redeemed,        // collateral underlying out of redeem
        uint256 profit           // loan underlying swept to the owner
    );

    event MoonwellSkipped(address indexed borrower, address indexed mLoan, address indexed mColl, uint8 reason);

    /// V6: same-market shot on a dry market — `tokens` of the seized mColl stay here, worth `value` underlying.
    event MoonwellKept(address indexed borrower, address indexed mColl, uint256 tokens, uint256 value);

    /// Emitted next to MoonwellLiquidated when the shot took the paid path (we unlocked the round).
    event MoonwellPaidUnlock(address indexed borrower, address indexed wrapper, uint256 repaid);

    // ── Errors ────────────────────────────────────────────────────────────────

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error TargetNotAllowed();
    error SwapFailed();
    error LiquidateFailed(uint256 code);
    error RedeemFailed(uint256 code);
    error ProfitTooLow(uint256 got, uint256 need);
    error TokenCallFailed();

    constructor(address morpho, address comptroller, address weth) {
        MORPHO = IMorphoFlash(morpho);
        COMPTROLLER = IComptroller(comptroller);
        WETH = weth;
        owner = msg.sender;
        operators[msg.sender] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// mWETH redeem pays raw ETH through WethUnwrapper; wrapped right after redeem.
    receive() external payable {}

    // ── Admin ─────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner {
        operators[op] = allowed;
    }

    function setSwapTarget(address target, bool allowed) external onlyOwner {
        swapTargets[target] = allowed;
    }

    /// Standing max allowance of a loan underlying to Morpho (flash repayment) or to an mToken
    /// (liquidateBorrow repayment). Safe: both only pull from msg.sender, and nothing but this
    /// contract's own liquidate() makes us their msg.sender.
    function approveSpender(address token, address spender, bool on) external onlyOwner {
        _approve(token, spender, on ? type(uint256).max : 0);
    }

    // amount == 0 → the whole balance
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
     * @param repayAmount  ceiling in loan underlying; 0 = close factor × current borrow. Clamped
     *                     on-chain by close factor, the borrower's collateral and the cash.
     * @param minProfit    loan-underlying units that must remain after the flash is repaid.
     * @param deadline     low 64 bits: unix ts, 0 = none (past it → SKIP_EXPIRED); bits 64..127: V5 floor on the
     *                     borrower's stored debt (mantissa << exponent, see header) → SKIP_TAKEN; bits 128+: V4 floor on our
     *                     redeem in collateral underlying (0 = none) — cash below it → SKIP_NO_CASH before any
     *                     accrue/liquidity call, sized redeem below it → SKIP_SHRUNK.
     * @param legs         routes selling the collateral underlying into the loan underlying.
     */
    function liquidate(
        address mLoan,
        address mColl,
        address borrower,
        uint256 repayAmount,
        uint256 minProfit,
        uint256 deadline,
        Leg[] calldata legs
    ) external {
        if (!operators[msg.sender]) revert NotOperator();

        (uint8 reason, uint256 repay) = _gate(mLoan, mColl, borrower, repayAmount, deadline);
        if (reason != OK) {
            emit MoonwellSkipped(borrower, mLoan, mColl, reason);
            return;
        }
        _run(mLoan, mColl, borrower, repay, minProfit, address(0), legs);
    }

    /// V5: deadline = ts (bits 0..63) | debt floor (bits 64..127, mantissa << exponent) | minRedeem << 128.
    /// Expiry → cheap debt floor → cheap cash floor → sizing → size floor.
    function _gate(address mLoan, address mColl, address borrower, uint256 repayAmount, uint256 deadline)
        internal returns (uint8 reason, uint256 repay)
    {
        uint256 ts = uint64(deadline);
        uint256 minRedeem = deadline >> 128;
        if (ts != 0 && block.timestamp > ts) return (SKIP_EXPIRED, 0);
        uint256 minDebt = debtFloor(deadline);
        if (minDebt != 0 && IMToken(mLoan).borrowBalanceStored(borrower) < minDebt) return (SKIP_TAKEN, 0);
        if (minRedeem != 0 && mColl != mLoan && IMToken(mColl).getCash() < minRedeem) return (SKIP_NO_CASH, 0);
        uint256 redeemAmt;
        (reason, repay,, redeemAmt) = _size(mLoan, mColl, borrower, repayAmount);
        if (reason == OK && redeemAmt < minRedeem) return (SKIP_SHRUNK, 0);
    }

    /**
     * MW-PAID: same as liquidate, but a borrower still HEALTHY at the cached price is taken through the
     * collateral's OEV wrapper (paid early unlock). `wrapper` must be the collateral feed
     * (ChainlinkOracle.getFeed(collateral.symbol)) — the wrapper itself requires it.
     * repayAmount on the paid path is clamped by close factor only: the off-chain size is computed at the
     * round's pending price; a size the new price does not allow fails inside the wrapper → SKIP_PAID_FAILED.
     */
    function liquidatePaid(
        address mLoan,
        address mColl,
        address borrower,
        uint256 repayAmount,
        uint256 minProfit,
        uint256 deadline,
        address wrapper,
        Leg[] calldata legs
    ) external {
        if (!operators[msg.sender]) revert NotOperator();

        (uint8 reason, uint256 repay) = _gate(mLoan, mColl, borrower, repayAmount, deadline);
        if (reason == OK) {                                   // price already public → free path, full bonus
            _run(mLoan, mColl, borrower, repay, minProfit, address(0), legs);
            return;
        }
        // the round already public (paid by someone / maxRoundDelay passed) and still HEALTHY → nothing a fee
        // could unlock: skip without the paid attempt (P3 paid ≈ 250k gas for a certain PAID_FAILED)
        if (reason == SKIP_HEALTHY && wrapper != address(0) && _roundPending(wrapper)) {
            (reason, repay) = _sizePaid(mLoan, mColl, borrower, repayAmount);   // markets accrued by _size
        }
        if (reason != OK) {
            emit MoonwellSkipped(borrower, mLoan, mColl, reason);
            return;
        }
        _run(mLoan, mColl, borrower, repay, minProfit, wrapper, legs);
    }

    /// V5: the borrower-debt floor packed in bits 64..127 of `deadline` (0 = none).
    function debtFloor(uint256 deadline) public pure returns (uint256) {
        uint256 f = uint64(deadline >> 64);
        return (f >> 8) << (f & 0xff);
    }

    function _run(address mLoan, address mColl, address borrower, uint256 repay, uint256 minProfit,
                  address wrapper, Leg[] calldata legs) internal {
        address loan = IMToken(mLoan).underlying();
        address coll = IMToken(mColl).underlying();
        uint256 loanBefore = IERC20(loan).balanceOf(address(this));

        _tstore(T_IN_FLASH, 1);
        MORPHO.flashLoan(loan, repay, abi.encode(mLoan, mColl, borrower, loan, coll, loanBefore, minProfit,
                                                 wrapper, legs));
        _tstore(T_IN_FLASH, 0);

        if (_tload(T_PAID) == 2) {                            // paid unlock failed, flash repaid untouched
            _tstore(T_PAID, 0);
            emit MoonwellSkipped(borrower, mLoan, mColl, SKIP_PAID_FAILED);
            return;
        }

        uint256 profit = IERC20(loan).balanceOf(address(this));
        if (profit > 0) _transfer(loan, owner, profit);
        if (coll != loan) {
            uint256 leftover = IERC20(coll).balanceOf(address(this));
            if (leftover > 0) _transfer(coll, owner, leftover);
        }

        if (_tload(T_PAID) == 1) {
            _tstore(T_PAID, 0);
            emit MoonwellPaidUnlock(borrower, wrapper, repay);
        }
        uint256 kept = _tload(T_KEPT);
        if (kept != 0) {
            _tstore(T_KEPT, 0);
            emit MoonwellKept(borrower, mColl, kept, kept * IMToken(mColl).exchangeRateStored() / EXP);
        }
        emit MoonwellLiquidated(borrower, mLoan, mColl, repay, _tload(T_SEIZED), _tload(T_REDEEMED), profit);
    }

    // ── Morpho flash callback ─────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_FLASH) != 1) revert BadCallback();
        _tstore(T_IN_FLASH, 2);   // one callback per shot

        (address mLoan, address mColl, address borrower, address loan, address coll,
         uint256 loanBefore, uint256 minProfit, address wrapper, Leg[] memory legs) =
            abi.decode(data, (address, address, address, address, address, uint256, uint256, address, Leg[]));

        if (IERC20(loan).allowance(address(this), address(MORPHO)) < assets) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }

        // 1. repay the borrow, receive mColl — directly, or through the wrapper's paid unlock
        uint256 mBefore = IMToken(mColl).balanceOf(address(this));
        uint256 code;
        if (wrapper == address(0)) {
            if (IERC20(loan).allowance(address(this), mLoan) < assets) _approve(loan, mLoan, type(uint256).max);
            code = IMToken(mLoan).liquidateBorrow(borrower, assets, mColl);
            if (code != 0) revert LiquidateFailed(code);
        } else {
            // exact allowance: the wrapper address comes from the operator's calldata
            _approve(loan, wrapper, assets);
            try IOEVWrapper(wrapper).updatePriceEarlyAndLiquidate(borrower, assets, mColl, mLoan) {
                _approve(loan, wrapper, 0);
                _tstore(T_PAID, 1);
            } catch {
                // the wrapper's transferFrom rolled back with it: `assets` is still here for Morpho
                _approve(loan, wrapper, 0);
                _tstore(T_PAID, 2);
                return;
            }
        }
        uint256 seized = IMToken(mColl).balanceOf(address(this)) - mBefore;

        // 2. redeem everything seized into the collateral underlying
        //    V6: same market on a dry market — redeem only what the cash pays (our repay just landed in it),
        //    keep the rest of the seized mTokens (counted in the profit check at exchangeRateStored)
        uint256 collBefore = IERC20(coll).balanceOf(address(this));
        uint256 keptValue;
        uint256 rate = IMToken(mColl).exchangeRateStored();         // accrued this block by liquidateBorrow
        uint256 cashNow = IMToken(mColl).getCash();
        if (mColl == mLoan && seized * rate / EXP > cashNow) {
            // redeemUnderlying pays exactly cashNow (≥ our repay, which just landed in the cash) and burns
            // cashNow / rate tokens rounded down — redeem(tokens) could come out 1 wei short of the flash
            code = IMToken(mColl).redeemUnderlying(cashNow);
            if (code != 0) revert RedeemFailed(code);
            uint256 kept = IMToken(mColl).balanceOf(address(this)) - mBefore;
            keptValue = kept * rate / EXP;
            _tstore(T_KEPT, kept);
        } else {
            code = IMToken(mColl).redeem(seized);
            if (code != 0) revert RedeemFailed(code);
        }
        if (coll == WETH && address(this).balance > 0) IWETH(WETH).deposit{value: address(this).balance}();
        uint256 redeemed = IERC20(coll).balanceOf(address(this)) - collBefore;
        _tstore(T_SEIZED, seized);
        _tstore(T_REDEEMED, redeemed);

        // 3. sell into the loan underlying (v5 swap code)
        uint256 n = legs.length;
        for (uint256 i = 0; i < n; ++i) {
            Leg memory leg = legs[i];
            uint256 amount = leg.amountIn;
            if (amount == 0) amount = IERC20(coll).balanceOf(address(this));
            address tokenIn = coll;
            uint256 m = leg.hops.length;
            for (uint256 j = 0; j < m; ++j) {
                Hop memory hop = leg.hops[j];
                amount = _swap(hop, tokenIn, amount);
                tokenIn = hop.tokenOut;
            }
            if (tokenIn != loan) revert BadHop();   // every leg must end in the loan token
        }

        // 4. flash + profit must be there; loanBefore + assets was the balance right after the flash
        //    arrived, `assets` of it went into liquidateBorrow.
        //    V6: kept mTokens count as profit, but the flash itself must be covered by real loan tokens
        uint256 have = IERC20(loan).balanceOf(address(this));
        if (have < loanBefore + assets) revert ProfitTooLow(have > loanBefore ? have - loanBefore : 0, assets + minProfit);
        uint256 need = loanBefore + assets + minProfit;
        if (have + keptValue < need) {
            revert ProfitTooLow(have + keptValue - loanBefore, assets + minProfit);
        }
    }

    // ── Precheck + sizing ─────────────────────────────────────────────────────

    /// Same verdict liquidateBorrow + redeem would reach in this block, plus the clamped size.
    /// Not a view (accrues the two markets): call it with eth_call.
    function checkLiquidatable(address mLoan, address mColl, address borrower, uint256 repayAmount)
        external returns (uint8 reason, uint256 repay, uint256 seizeTokens, uint256 redeemAmount)
    {
        return _size(mLoan, mColl, borrower, repayAmount);
    }

    function _size(address mLoan, address mColl, address borrower, uint256 repayAmount)
        internal returns (uint8, uint256, uint256, uint256)
    {
        if (COMPTROLLER.seizeGuardianPaused()) return (SKIP_PAUSED, 0, 0, 0);
        if (IMToken(mLoan).accrueInterest() != 0) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (mColl != mLoan && IMToken(mColl).accrueInterest() != 0) return (SKIP_COMPTROLLER, 0, 0, 0);

        (uint256 err,, uint256 shortfall) = COMPTROLLER.getAccountLiquidity(borrower);
        if (err != 0) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (shortfall == 0) return (SKIP_HEALTHY, 0, 0, 0);

        // (a) close factor — Comptroller: repay > mul_ScalarTruncate(closeFactor, borrowBalanceStored) → TOO_MUCH_REPAY
        uint256 maxClose = COMPTROLLER.closeFactorMantissa() * IMToken(mLoan).borrowBalanceStored(borrower) / EXP;
        uint256 repay = (repayAmount == 0 || repayAmount > maxClose) ? maxClose : repayAmount;
        if (repay == 0) return (SKIP_NO_DEBT, 0, 0, 0);

        // (b) collateral — seizeTokens > balanceOf(borrower) → LIQUIDATE_SEIZE_TOO_MUCH revert
        uint256 bal = IMToken(mColl).balanceOf(borrower);
        if (bal == 0) return (SKIP_NO_COLLATERAL, 0, 0, 0);
        (bool ok, uint256 seize, uint256 redeemAmt) = _quote(mLoan, mColl, repay);
        if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
        if (seize > bal) {
            // seize is linear in repay with a floor; repay·bal/(seize+1) keeps it strictly under bal
            repay = repay * bal / (seize + 1);
            if (repay == 0) return (SKIP_NO_COLLATERAL, 0, 0, 0);
            (ok, seize, redeemAmt) = _quote(mLoan, mColl, repay);
            if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
        }

        // (c) cash — redeemFresh: getCashPrior() < redeemAmount → TOKEN_INSUFFICIENT_CASH.
        //     Same market: our repay lands in the cash before the redeem.
        //     V6: same market never clamps — the redeem is cut to the cash inside the flash, the rest is kept.
        uint256 cash = IMToken(mColl).getCash() + (mColl == mLoan ? repay : 0);
        if (redeemAmt > cash && mColl != mLoan) {
            if (cash == 0) return (SKIP_NO_CASH, 0, 0, 0);
            repay = repay * cash / (redeemAmt + 1);
            if (repay == 0) return (SKIP_NO_CASH, 0, 0, 0);
            (ok, seize, redeemAmt) = _quote(mLoan, mColl, repay);
            if (!ok) return (SKIP_COMPTROLLER, 0, 0, 0);
            if (redeemAmt > cash) return (SKIP_NO_CASH, 0, 0, 0);
        }
        return (OK, repay, seize, redeemAmt);
    }

    /// MW-PAID sizing at the cached (old) price, where Comptroller still says HEALTHY: only what does not
    /// depend on the new price — close factor, a collateral balance, cash at all. Seize-vs-balance and
    /// cash-vs-redeem at the new price are the off-chain size's job; a miss fails inside the wrapper
    /// (SKIP_PAID_FAILED) or at redeem (RedeemFailed).
    function _sizePaid(address mLoan, address mColl, address borrower, uint256 repayAmount)
        internal view returns (uint8, uint256)
    {
        uint256 maxClose = COMPTROLLER.closeFactorMantissa() * IMToken(mLoan).borrowBalanceStored(borrower) / EXP;
        uint256 repay = (repayAmount == 0 || repayAmount > maxClose) ? maxClose : repayAmount;
        if (repay == 0) return (SKIP_NO_DEBT, 0);
        if (IMToken(mColl).balanceOf(borrower) == 0) return (SKIP_NO_COLLATERAL, 0);
        if (mColl != mLoan && IMToken(mColl).getCash() == 0) return (SKIP_NO_CASH, 0);
        return (OK, repay);
    }

    /// The wrapper still serves the previous round (ChainlinkOEVWrapper.latestRoundData condition).
    function _roundPending(address wrapper) internal view returns (bool) {
        (uint80 roundId,,, uint256 updatedAt,) = IAggregatorV3(IOEVWrapper(wrapper).priceFeed()).latestRoundData();
        return roundId != IOEVWrapper(wrapper).cachedRoundId()
            && block.timestamp < updatedAt + IOEVWrapper(wrapper).maxRoundDelay();
    }

    /// seizeTokens (total) and the underlying our share redeems to — MToken.seizeInternal math:
    /// protocolSeizeTokens = mul_(seize, protocolSeizeShare); ours = seize − that;
    /// redeemAmount = mul_ScalarTruncate(exchangeRateStored, ours).
    function _quote(address mLoan, address mColl, uint256 repay) internal view returns (bool, uint256, uint256) {
        (uint256 err, uint256 seize) = COMPTROLLER.liquidateCalculateSeizeTokens(mLoan, mColl, repay);
        if (err != 0) return (false, 0, 0);
        uint256 ours = seize - seize * IMToken(mColl).protocolSeizeShareMantissa() / EXP;
        return (true, seize, IMToken(mColl).exchangeRateStored() * ours / EXP);
    }

    // ── Swaps (MorphoLiquidatorV5, verbatim) ──────────────────────────────────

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

    // Aerodrome SlipStream pools call uniswapV3SwapCallback as well; PancakeSwap V3 renames it.
    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function _payPool(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (msg.sender != address(uint160(_tload(T_EXPECTED_POOL)))) revert BadCallback();
        _tstore(T_EXPECTED_POOL, 0);   // one payment per swap
        uint256 pay = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        if (pay > _tload(T_MAX_PAY)) revert BadCallback();
        _transfer(abi.decode(data, (address)), msg.sender, pay);
    }

    // ── Token helpers (tolerate tokens that return nothing) ───────────────────

    function _transfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.transfer, (to, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _approve(address token, address spender, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.approve, (spender, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    // ── Transient storage (EIP-1153, live on Base since Ecotone) ──────────────

    function _tstore(bytes32 slot, uint256 v) internal { assembly { tstore(slot, v) } }
    function _tload(bytes32 slot) internal view returns (uint256 v) { assembly { v := tload(slot) } }
}
