// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  MoonwellLiteLiquidator (Base, Moonwell = Compound v2 fork) — one target, no on-chain sizing
 * @notice MW-LITE (20.11.2026). Moonwell money outside Atlas is a tip race, and the sequencer admits a conditional tx
 *         only while gasLimit × maxFee ≤ lane balance — gas caps the bid. Trace of our paid win 14.11 20:54 (cbXRP,
 *         0x2292aea9, V3-era contract, 2.92M gas) vs the 15.11 winner of the same-size round (0x159431ae, 1.68M):
 *           our precheck (accrue ×2 + getAccountLiquidity + reads)  ≈ 0.37M — getAccountLiquidity alone 176k, and on
 *             the paid path it only learns "HEALTHY at the cached price", which the engine already knows;
 *           wrapper (updatePriceEarlyAndLiquidate) 0.81M, redeem 0.09M — the same for everybody;
 *           8 swaps (4 legs × 2 hops) ≈ 1.66M vs the winner's 1 leg × 2 hops 0.52M — the engine's job (routes priced
 *           at the race tip), not this contract's.
 *         This contract drops the on-chain sizing; what stays is cheap and fail-closed:
 *           - expiry / V5 floor on the borrower's stored debt (SKIP_TAKEN) / V4 floor on the collateral cash
 *             (SKIP_NO_CASH) — packed into `deadline` exactly as in MoonwellLiquidatorV6;
 *           - repay clamped to closeFactor × borrowBalanceStored (stored ≤ accrued: never TOO_MUCH_REPAY);
 *           - paid path only while the wrapper's round is still pending, else the direct path;
 *           - wrapper call AND liquidateBorrow inside try/catch: a failure (taken, healthy, seize-too-much) returns the
 *             untouched flash and ends as MoonwellSkipped — no revert, no paid miss beyond the gas spent;
 *           - redeem cut to the collateral cash (rest of the seized mTokens kept here, as V6 on a dry market);
 *           - profit check at the end (minProfit), profit → owner in the same tx.
 *         Route: packed bytes, UniV3-style pools only (Uniswap V3 / Aerodrome SlipStream / Pancake V3), callback
 *         accepted only from the pool being called. Events = MoonwellLiquidatorV6 (receipt parsing unchanged).
 *
 * route = uint8 nLegs ‖ nLegs × ( uint128 amountIn (0 = all collateral still unsold) ‖ uint8 nHops ‖
 *                                 nHops × ( address pool ‖ address tokenOut ) )
 *         nLegs = 0 only when the collateral and loan underlying are the same token.
 *
 * deadline = ts (bits 0..63, 0 = none) | debt floor (bits 64..127: 56-bit mantissa << 8 | exponent, 0 = none)
 *          | minRedeem << 128 (collateral underlying, 0 = none) — identical to V5/V6.
 */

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
    function closeFactorMantissa() external view returns (uint256);
}

interface IMToken {
    function underlying() external view returns (address);
    function borrowBalanceStored(address account) external view returns (uint256);
    function balanceOf(address account) external view returns (uint256);
    function exchangeRateStored() external view returns (uint256);
    function getCash() external view returns (uint256);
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
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96,
                  bytes calldata data) external returns (int256 amount0, int256 amount1);
}

contract MoonwellLiteLiquidator {

    // ── Skip reasons (same numbers as MoonwellLiquidatorV6 → receipt_collector maps them unchanged) ──────────
    uint8 public constant OK               = 0;
    uint8 public constant SKIP_HEALTHY     = 1;   // direct path: liquidateBorrow returned an error code
    uint8 public constant SKIP_NO_DEBT     = 2;
    uint8 public constant SKIP_EXPIRED     = 4;
    uint8 public constant SKIP_NO_CASH     = 5;
    uint8 public constant SKIP_COMPTROLLER = 7;   // direct path: liquidateBorrow reverted (seize too much, paused …)
    uint8 public constant SKIP_PAID_FAILED = 8;   // wrapper reverted (taken / healthy at the new price too)
    uint8 public constant SKIP_TAKEN       = 10;  // stored debt below the caller's floor

    uint256 internal constant EXP = 1e18;
    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    bytes32 internal constant T_IN_FLASH      = keccak256("mwl.inFlash");
    bytes32 internal constant T_EXPECTED_POOL = keccak256("mwl.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("mwl.maxPay");
    bytes32 internal constant T_SKIP          = keccak256("mwl.skip");       // callback → entry: skip reason
    bytes32 internal constant T_SEIZED        = keccak256("mwl.seized");
    bytes32 internal constant T_REDEEMED      = keccak256("mwl.redeemed");
    bytes32 internal constant T_KEPT          = keccak256("mwl.kept");

    IMorphoFlash public immutable MORPHO;
    IComptroller public immutable COMPTROLLER;
    address public immutable WETH;
    address public immutable owner;

    mapping(address => bool) public operators;

    event MoonwellLiquidated(address indexed borrower, address indexed mLoan, address indexed mColl, uint256 repaid,
                             uint256 seizedTokens, uint256 redeemed, uint256 profit);
    event MoonwellSkipped(address indexed borrower, address indexed mLoan, address indexed mColl, uint8 reason);
    event MoonwellKept(address indexed borrower, address indexed mColl, uint256 tokens, uint256 value);
    event MoonwellPaidUnlock(address indexed borrower, address indexed wrapper, uint256 repaid);

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadRoute();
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

    receive() external payable {}   // mWETH redeem pays raw ETH; wrapped right after

    // ── Admin ────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner { operators[op] = allowed; }

    function setOperators(address[] calldata ops, bool allowed) external onlyOwner {
        for (uint256 i = 0; i < ops.length; ++i) operators[ops[i]] = allowed;
    }

    /// Standing max allowance (loan underlying → Morpho / mLoan). Both pull only from msg.sender = us, inside our tx.
    function approveSpender(address token, address spender, bool on) external onlyOwner {
        _approve(token, spender, on ? type(uint256).max : 0);
    }

    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        _transfer(token, owner, (amount == 0 || amount > bal) ? bal : amount);
    }

    function withdrawETH() external onlyOwner {
        (bool ok,) = owner.call{value: address(this).balance}("");
        ok;
    }

    // ── Entry points ─────────────────────────────────────────────────────────

    /// Price already applied (MCV dry-cash refill, public round): direct liquidateBorrow.
    function liquidate(address mLoan, address mColl, address borrower, uint256 repayAmount, uint256 minProfit,
                       uint256 deadline, bytes calldata route) external {
        if (!operators[msg.sender]) revert NotOperator();
        (uint8 reason, uint256 repay) = _gate(mLoan, mColl, borrower, repayAmount, deadline);
        if (reason != OK) {
            emit MoonwellSkipped(borrower, mLoan, mColl, reason);
            return;
        }
        _run(mLoan, mColl, borrower, repay, minProfit, address(0), route);
    }

    /// MVT: paid unlock through the collateral's OEV wrapper while its round is pending; once the round is public
    /// (someone paid / maxRoundDelay passed) the same call takes the direct path.
    function liquidatePaid(address mLoan, address mColl, address borrower, uint256 repayAmount, uint256 minProfit,
                           uint256 deadline, address wrapper, bytes calldata route) external {
        if (!operators[msg.sender]) revert NotOperator();
        (uint8 reason, uint256 repay) = _gate(mLoan, mColl, borrower, repayAmount, deadline);
        if (reason != OK) {
            emit MoonwellSkipped(borrower, mLoan, mColl, reason);
            return;
        }
        _run(mLoan, mColl, borrower, repay, minProfit, _roundPending(wrapper) ? wrapper : address(0), route);
    }

    function debtFloor(uint256 deadline) public pure returns (uint256) {
        uint256 f = uint64(deadline >> 64);
        return (f >> 8) << (f & 0xff);
    }

    /// expiry → debt floor → cash floor → close-factor clamp. No accrue, no getAccountLiquidity.
    function _gate(address mLoan, address mColl, address borrower, uint256 repayAmount, uint256 deadline)
        internal view returns (uint8, uint256)
    {
        uint256 ts = uint64(deadline);
        if (ts != 0 && block.timestamp > ts) return (SKIP_EXPIRED, 0);
        uint256 debt = IMToken(mLoan).borrowBalanceStored(borrower);
        uint256 minDebt = debtFloor(deadline);
        if (minDebt != 0 && debt < minDebt) return (SKIP_TAKEN, 0);
        uint256 minRedeem = deadline >> 128;
        if (minRedeem != 0 && mColl != mLoan && IMToken(mColl).getCash() < minRedeem) return (SKIP_NO_CASH, 0);
        // Comptroller: repay > closeFactor × borrowBalance (accrued ≥ stored) → TOO_MUCH_REPAY
        uint256 maxClose = COMPTROLLER.closeFactorMantissa() * debt / EXP;
        uint256 repay = (repayAmount == 0 || repayAmount > maxClose) ? maxClose : repayAmount;
        if (repay == 0) return (SKIP_NO_DEBT, 0);
        return (OK, repay);
    }

    function _roundPending(address wrapper) internal view returns (bool) {
        if (wrapper == address(0)) return false;
        (uint80 roundId,,, uint256 updatedAt,) = IAggregatorV3(IOEVWrapper(wrapper).priceFeed()).latestRoundData();
        return roundId != IOEVWrapper(wrapper).cachedRoundId()
            && block.timestamp < updatedAt + IOEVWrapper(wrapper).maxRoundDelay();
    }

    function _run(address mLoan, address mColl, address borrower, uint256 repay, uint256 minProfit, address wrapper,
                  bytes calldata route) internal {
        address loan = IMToken(mLoan).underlying();
        uint256 loanBefore = IERC20(loan).balanceOf(address(this));

        _tstore(T_IN_FLASH, 1);
        MORPHO.flashLoan(loan, repay, abi.encode(mLoan, mColl, borrower, loan, loanBefore, minProfit, wrapper, route));
        _tstore(T_IN_FLASH, 0);

        uint256 skip = _tload(T_SKIP);
        if (skip != 0) {
            _tstore(T_SKIP, 0);
            emit MoonwellSkipped(borrower, mLoan, mColl, uint8(skip));
            return;
        }

        uint256 profit = IERC20(loan).balanceOf(address(this));
        if (profit > 0) _transfer(loan, owner, profit);
        if (mColl != mLoan) {
            address coll = IMToken(mColl).underlying();
            uint256 leftover = IERC20(coll).balanceOf(address(this));
            if (leftover > 0) _transfer(coll, owner, leftover);
        }
        if (wrapper != address(0)) emit MoonwellPaidUnlock(borrower, wrapper, repay);
        uint256 kept = _tload(T_KEPT);
        if (kept != 0) {
            _tstore(T_KEPT, 0);
            emit MoonwellKept(borrower, mColl, kept, kept * IMToken(mColl).exchangeRateStored() / EXP);
        }
        emit MoonwellLiquidated(borrower, mLoan, mColl, repay, _tload(T_SEIZED), _tload(T_REDEEMED), profit);
    }

    // ── Morpho flash callback ────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_IN_FLASH) != 1) revert BadCallback();
        _tstore(T_IN_FLASH, 2);

        (address mLoan, address mColl, address borrower, address loan, uint256 loanBefore, uint256 minProfit,
         address wrapper, bytes memory route) =
            abi.decode(data, (address, address, address, address, uint256, uint256, address, bytes));

        if (IERC20(loan).allowance(address(this), address(MORPHO)) < assets) {
            _approve(loan, address(MORPHO), type(uint256).max);
        }

        // 1. repay the borrow, receive mColl. Any failure → the flash goes back untouched, entry emits Skipped.
        if (wrapper == address(0)) {
            if (IERC20(loan).allowance(address(this), mLoan) < assets) _approve(loan, mLoan, type(uint256).max);
            try IMToken(mLoan).liquidateBorrow(borrower, assets, mColl) returns (uint256 code) {
                if (code != 0) { _tstore(T_SKIP, SKIP_HEALTHY); return; }
            } catch {
                _tstore(T_SKIP, SKIP_COMPTROLLER);
                return;
            }
        } else {
            _approve(loan, wrapper, assets);            // exact: the wrapper address comes from calldata
            try IOEVWrapper(wrapper).updatePriceEarlyAndLiquidate(borrower, assets, mColl, mLoan) {
            } catch {
                _approve(loan, wrapper, 0);
                _tstore(T_SKIP, SKIP_PAID_FAILED);
                return;
            }
        }
        uint256 seized = IMToken(mColl).balanceOf(address(this));

        // 2. redeem into the collateral underlying — up to the cash, the rest of the seized mTokens stays here
        address coll = IMToken(mColl).underlying();
        uint256 keptValue;
        {
            uint256 rate = IMToken(mColl).exchangeRateStored();    // accrued this block by liquidateBorrow
            uint256 cashNow = IMToken(mColl).getCash();
            uint256 code;
            if (seized * rate / EXP > cashNow) {
                code = IMToken(mColl).redeemUnderlying(cashNow);
                if (code != 0) revert RedeemFailed(code);
                uint256 kept = IMToken(mColl).balanceOf(address(this));
                keptValue = kept * rate / EXP;
                _tstore(T_KEPT, kept);
            } else {
                code = IMToken(mColl).redeem(seized);
                if (code != 0) revert RedeemFailed(code);
            }
        }
        if (coll == WETH && address(this).balance > 0) IWETH(WETH).deposit{value: address(this).balance}();
        _tstore(T_SEIZED, seized);
        _tstore(T_REDEEMED, IERC20(coll).balanceOf(address(this)));

        // 3. sell along the packed route
        _sell(route, coll, loan);

        // 4. the flash in real loan tokens; flash + minProfit counting kept mTokens
        uint256 have = IERC20(loan).balanceOf(address(this));
        if (have < loanBefore + assets) revert ProfitTooLow(have > loanBefore ? have - loanBefore : 0, assets + minProfit);
        if (have + keptValue < loanBefore + assets + minProfit) {
            revert ProfitTooLow(have + keptValue - loanBefore, assets + minProfit);
        }
    }

    function _sell(bytes memory route, address coll, address loan) internal {
        uint256 n = route.length;
        if (n == 0) {
            if (coll != loan) revert BadRoute();
            return;
        }
        uint256 p;                                        // offset into route (memory: +32 for the length word)
        uint256 nLegs = uint8(route[0]);
        p = 1;
        for (uint256 i = 0; i < nLegs; ++i) {
            if (p + 17 > n) revert BadRoute();
            uint256 amount;
            uint256 nHops;
            assembly {
                let w := mload(add(add(route, 32), p))
                amount := shr(128, w)                     // uint128
                nHops := byte(16, w)                      // uint8
            }
            p += 17;
            if (nHops == 0 || p + nHops * 40 > n) revert BadRoute();
            if (amount == 0) amount = IERC20(coll).balanceOf(address(this));
            address tokenIn = coll;
            for (uint256 j = 0; j < nHops; ++j) {
                address pool;
                address tokenOut;
                assembly {
                    let q := add(add(route, 32), p)
                    pool := shr(96, mload(q))
                    tokenOut := shr(96, mload(add(q, 20)))
                }
                p += 40;
                amount = _swapV3(pool, tokenIn, tokenOut, amount);
                tokenIn = tokenOut;
            }
            if (tokenIn != loan) revert BadRoute();
        }
        if (p != n) revert BadRoute();
    }

    function _swapV3(address pool, address tokenIn, address tokenOut, uint256 amountIn) internal returns (uint256) {
        bool zeroForOne = tokenIn < tokenOut;
        _tstore(T_EXPECTED_POOL, uint256(uint160(pool)));
        _tstore(T_MAX_PAY, amountIn);
        (int256 a0, int256 a1) = IV3Pool(pool).swap(address(this), zeroForOne, int256(amountIn),
            zeroForOne ? MIN_SQRT_RATIO_P1 : MAX_SQRT_RATIO_M1, abi.encode(tokenIn));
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

    // ── Token helpers ────────────────────────────────────────────────────────

    function _transfer(address token, address to, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.transfer, (to, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _approve(address token, address spender, uint256 amount) internal {
        (bool ok, bytes memory ret) = token.call(abi.encodeCall(IERC20.approve, (spender, amount)));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert TokenCallFailed();
    }

    function _tstore(bytes32 slot, uint256 v) internal { assembly { tstore(slot, v) } }
    function _tload(bytes32 slot) internal view returns (uint256 v) { assembly { v := tload(slot) } }
}
