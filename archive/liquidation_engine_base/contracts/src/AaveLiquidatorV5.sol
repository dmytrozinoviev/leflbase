// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * @title  AaveLiquidatorV5 (Aave V3 and forks: Neverland on Monad, Aave V3 Gnosis, …)
 * @notice Market-scan plan (liquidator_market_analysis/market_scan_2026-10/ИТОГ_2026-10-11.md §0.2 п. 4/8):
 *         one Aave V3 liquidator for every small market of the scan, built on the v5 swap code
 *         (MorphoLiquidatorV5 / MoonwellLiquidatorV1). Docs: market_scan_2026-10/AAVE_V5_2026-10-14.md.
 *
 * Flow (one tx, one external entry point):
 *   precheck (views only) ── healthy / no debt / no collateral / expired → emit AaveSkipped, return
 *   └─ flash `flashAmount` of the debt token from the source the shot names:
 *        FLASH_MORPHO   Morpho Blue flashLoan            0% fee  (Monad: winners of Neverland use it)
 *        FLASH_BALANCER Balancer V2 Vault flashLoan       0% fee  (Gnosis)
 *        FLASH_POOL     the Aave pool's flashLoanSimple   premium (Gnosis winner 0xddeac1a4: 0.05%)
 *        FLASH_NONE     own balance (capital already in the contract)
 *        └─ _execute: POOL.liquidationCall(collateral, debt, user, debtToCover, false)
 *                     sell the seized collateral along `legs` (v5 swap code + Balancer V2 / Curve / ERC4626 hops)
 *                     balance ≥ before + owed + minProfit, else ProfitTooLow
 *        the source takes back flashAmount (+ fee)
 *   └─ sweep the profit (debt token) and any unsold collateral to the owner.
 *
 * Why the precheck: a shot that lands a block early (price not on-chain yet) or after a competitor
 * took the position returns for a few tens of thousands of gas instead of reverting inside the
 * pool (Aave reverts with HEALTH_FACTOR_NOT_BELOW_THRESHOLD after the flash is already open).
 * getUserAccountData is the pool's own HF at this block, so the verdict is the pool's.
 *
 * Why the debt amount is the shot's, not computed on-chain: Aave caps debtToCover itself (close
 * factor 50% / 100% under HF 0.95 and for small positions since 3.3) and pulls only what it uses;
 * the flash just has to be ≥ that. Whatever is left of the flash goes straight back to the source.
 *
 * Same-asset positions (collateral == debt, e.g. USDC/USDC): no legs; the seized collateral is
 * already the debt token.
 *
 * Callback safety: each flash callback is honoured only from its own provider and only inside our
 * own liquidate() (transient flag holds the expected source); swap callbacks only from the pool we
 * are calling (transient expected pool), as in v5.
 */

// ── Interfaces ────────────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function allowance(address owner, address spender) external view returns (uint256);
}

interface IAavePool {
    function liquidationCall(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 debtToCover,
        bool receiveAToken
    ) external;

    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 referralCode
    ) external;

    function getUserAccountData(address user)
        external view returns (
            uint256 totalCollateralBase,
            uint256 totalDebtBase,
            uint256 availableBorrowsBase,
            uint256 currentLiquidationThreshold,
            uint256 ltv,
            uint256 healthFactor
        );
}

interface IMorphoFlash {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}

interface IBalancerVault {
    function flashLoan(address recipient, address[] memory tokens, uint256[] memory amounts, bytes memory userData)
        external;

    struct SingleSwap {
        bytes32 poolId;
        uint8   kind;       // 0 = GIVEN_IN
        address assetIn;
        address assetOut;
        uint256 amount;
        bytes   userData;
    }

    struct FundManagement {
        address sender;
        bool    fromInternalBalance;
        address recipient;
        bool    toInternalBalance;
    }

    function swap(SingleSwap memory singleSwap, FundManagement memory funds, uint256 limit, uint256 deadline)
        external payable returns (uint256);
}

interface IERC4626 {
    function deposit(uint256 assets, address receiver) external returns (uint256 shares);
    function redeem(uint256 shares, address receiver, address owner) external returns (uint256 assets);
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

contract AaveLiquidatorV5 {

    // ── Routing (identical to MorphoLiquidatorV5) ─────────────────────────────

    uint8 public constant HOP_V3_POOL    = 0;  // target = UniV3-style pool, tokenIn→tokenOut
    uint8 public constant HOP_AGGREGATOR = 1;  // target = whitelisted router, data = calldata
    uint8 public constant HOP_BALANCER   = 2;  // target = BALANCER vault, data = abi.encode(poolId)
    uint8 public constant HOP_CURVE      = 3;  // target = whitelisted Curve pool, data = abi.encode(int128 i, int128 j)
    uint8 public constant HOP_ERC4626    = 4;  // target = whitelisted vault: asset→shares deposit / shares→asset redeem

    struct Hop {
        uint8   kind;
        address target;
        address tokenOut;
        bytes   data;       // HOP_AGGREGATOR: router calldata; HOP_BALANCER: abi.encode(bytes32 poolId);
                            // HOP_CURVE: abi.encode(int128 i, int128 j); HOP_ERC4626: empty
    }

    /// amountIn = collateral fed into the first hop; 0 = everything still unsold (last leg).
    struct Leg {
        uint256 amountIn;
        Hop[]   hops;
    }

    // ── Flash sources ─────────────────────────────────────────────────────────

    uint8 public constant FLASH_MORPHO   = 0;
    uint8 public constant FLASH_BALANCER = 1;
    uint8 public constant FLASH_POOL     = 2;
    uint8 public constant FLASH_NONE     = 3;

    struct Shot {
        address collateral;   // underlying of the collateral reserve
        address debt;         // underlying of the debt reserve
        address user;
        uint256 debtToCover;  // passed to liquidationCall; type(uint256).max = whatever Aave allows
        uint256 flashAmount;  // debt token borrowed for the shot (≥ what Aave will pull); FLASH_NONE: ignored
        uint8   flashSource;
        uint256 minProfit;    // debt-token units left after paying the flash back
        uint256 deadline;     // unix ts; 0 = none
    }

    // ── Precheck skip reasons (event + checkLiquidatable) ─────────────────────

    uint8 public constant OK               = 0;
    uint8 public constant SKIP_HEALTHY     = 1;  // HF ≥ 1: price not applied yet / position recovered
    uint8 public constant SKIP_NO_DEBT     = 2;  // nothing borrowed (repaid / fully liquidated)
    uint8 public constant SKIP_EXPIRED     = 4;  // deadline passed
    uint8 public constant SKIP_NO_COLL     = 5;  // borrower holds none of this collateral any more
    uint8 public constant SKIP_NO_DEBT_RES = 6;  // borrower owes none of this debt reserve

    uint256 internal constant HF_ONE = 1e18;

    // UniV3 TickMath bounds, +1/−1 = "no price limit".
    uint160 internal constant MIN_SQRT_RATIO_P1 = 4295128739 + 1;
    uint160 internal constant MAX_SQRT_RATIO_M1 = 1461446703485210103287273052203988822378723970342 - 1;

    // Transient slots.
    bytes32 internal constant T_FLASH         = keccak256("av5.flash");        // expected source + 1
    bytes32 internal constant T_EXPECTED_POOL = keccak256("av5.expectedPool");
    bytes32 internal constant T_MAX_PAY       = keccak256("av5.maxPay");

    // ── State ─────────────────────────────────────────────────────────────────

    IAavePool      public immutable POOL;
    IMorphoFlash   public immutable MORPHO;     // 0 where the chain has no Morpho
    IBalancerVault public immutable BALANCER;   // 0 where the chain has no Balancer V2
    address        public immutable owner;

    mapping(address => bool) public operators;
    mapping(address => bool) public swapTargets;

    // ── Events ────────────────────────────────────────────────────────────────

    event AaveLiquidated(
        address indexed user,
        address indexed collateral,
        address indexed debt,
        uint256 seized,
        uint256 repaid,
        uint256 profit
    );

    event AaveSkipped(address indexed user, address indexed collateral, address indexed debt, uint8 reason);

    // ── Errors ────────────────────────────────────────────────────────────────

    error NotOwner();
    error NotOperator();
    error BadCallback();
    error BadHop();
    error BadFlash();
    error TargetNotAllowed();
    error SwapFailed();
    error ProfitTooLow(uint256 got, uint256 need);
    error TokenCallFailed();

    constructor(address pool, address morpho, address balancer) {
        POOL = IAavePool(pool);
        MORPHO = IMorphoFlash(morpho);
        BALANCER = IBalancerVault(balancer);
        owner = msg.sender;
        operators[msg.sender] = true;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    // ── Admin ─────────────────────────────────────────────────────────────────

    function setOperator(address op, bool allowed) external onlyOwner {
        operators[op] = allowed;
    }

    function setSwapTarget(address target, bool allowed) external onlyOwner {
        swapTargets[target] = allowed;
    }

    /// Standing max allowance (debt token → POOL for liquidationCall / flashLoanSimple pull,
    /// → MORPHO for the flash pull). Safe: both only pull from msg.sender, and nothing but this
    /// contract's own liquidate() makes us their msg.sender.
    function approveSpender(address token, address spender, bool on) external onlyOwner {
        if (spender != address(POOL) && spender != address(MORPHO)) revert BadFlash();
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

    function liquidate(Shot calldata s, Leg[] calldata legs) external {
        if (!operators[msg.sender]) revert NotOperator();

        uint8 reason = (s.deadline != 0 && block.timestamp > s.deadline)
            ? SKIP_EXPIRED
            : _precheck(s.collateral, s.debt, s.user);
        if (reason != OK) {
            emit AaveSkipped(s.user, s.collateral, s.debt, reason);
            return;
        }

        uint256 debtBefore = IERC20(s.debt).balanceOf(address(this));
        uint256 collBefore = s.collateral == s.debt ? 0 : IERC20(s.collateral).balanceOf(address(this));
        bytes memory data = abi.encode(s, legs, debtBefore);

        uint8 src = s.flashSource;
        _tstore(T_FLASH, uint256(src) + 1);
        if (src == FLASH_MORPHO) {
            if (address(MORPHO) == address(0)) revert BadFlash();
            MORPHO.flashLoan(s.debt, s.flashAmount, data);
        } else if (src == FLASH_BALANCER) {
            if (address(BALANCER) == address(0)) revert BadFlash();
            address[] memory t = new address[](1);
            uint256[] memory a = new uint256[](1);
            t[0] = s.debt;
            a[0] = s.flashAmount;
            BALANCER.flashLoan(address(this), t, a, data);
        } else if (src == FLASH_POOL) {
            POOL.flashLoanSimple(address(this), s.debt, s.flashAmount, data, 0);
        } else if (src == FLASH_NONE) {
            _tstore(T_FLASH, 0);
            _execute(data, 0);
        } else {
            revert BadFlash();
        }
        _tstore(T_FLASH, 0);

        // Sweep: the debt-token gain (never the pre-existing balance — FLASH_NONE capital stays)
        // and every unit of collateral that was not sold.
        uint256 bal = IERC20(s.debt).balanceOf(address(this));
        uint256 profit = bal > debtBefore ? bal - debtBefore : 0;
        if (profit > 0) _transfer(s.debt, owner, profit);
        if (s.collateral != s.debt) {
            uint256 left = IERC20(s.collateral).balanceOf(address(this));
            if (left > collBefore) _transfer(s.collateral, owner, left - collBefore);
        }
    }

    // ── Flash callbacks ───────────────────────────────────────────────────────

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (msg.sender != address(MORPHO) || _tload(T_FLASH) != uint256(FLASH_MORPHO) + 1) revert BadCallback();
        _tstore(T_FLASH, 0);
        address debt = _execute(data, assets);
        // Morpho pulls `assets` back after we return.
        if (IERC20(debt).allowance(address(this), address(MORPHO)) < assets) {
            _approve(debt, address(MORPHO), type(uint256).max);
        }
    }

    function receiveFlashLoan(
        address[] calldata tokens,
        uint256[] calldata amounts,
        uint256[] calldata feeAmounts,
        bytes calldata data
    ) external {
        if (msg.sender != address(BALANCER) || _tload(T_FLASH) != uint256(FLASH_BALANCER) + 1) revert BadCallback();
        _tstore(T_FLASH, 0);
        uint256 owed = amounts[0] + feeAmounts[0];
        _execute(data, owed);
        _transfer(tokens[0], address(BALANCER), owed);   // Balancer checks its balance, it does not pull
    }

    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata data
    ) external returns (bool) {
        if (msg.sender != address(POOL) || initiator != address(this)
            || _tload(T_FLASH) != uint256(FLASH_POOL) + 1) revert BadCallback();
        _tstore(T_FLASH, 0);
        uint256 owed = amount + premium;
        _execute(data, owed);
        // The pool pulls amount + premium after we return.
        if (IERC20(asset).allowance(address(this), address(POOL)) < owed) {
            _approve(asset, address(POOL), type(uint256).max);
        }
        return true;
    }

    // ── The liquidation itself ────────────────────────────────────────────────

    /// owed = what the flash source takes back (0 for FLASH_NONE). Returns the debt token.
    function _execute(bytes memory data, uint256 owed) internal returns (address) {
        (Shot memory s, Leg[] memory legs, uint256 debtBefore) = abi.decode(data, (Shot, Leg[], uint256));

        uint256 d0 = IERC20(s.debt).balanceOf(address(this));
        // liquidationCall pulls ≤ what we hold of the debt token (flash + own balance)
        if (IERC20(s.debt).allowance(address(this), address(POOL)) < d0) {
            _approve(s.debt, address(POOL), type(uint256).max);
        }
        uint256 c0 = s.collateral == s.debt ? 0 : IERC20(s.collateral).balanceOf(address(this));
        POOL.liquidationCall(s.collateral, s.debt, s.user, s.debtToCover, false);

        uint256 seized;
        uint256 repaid;
        if (s.collateral == s.debt) {
            // net change = seized − repaid (the bonus); the split is not observable, report the net
            uint256 d1 = IERC20(s.debt).balanceOf(address(this));
            seized = d1 > d0 ? d1 - d0 : 0;
            if (legs.length != 0) revert BadHop();
        } else {
            repaid = d0 - IERC20(s.debt).balanceOf(address(this));
            seized = IERC20(s.collateral).balanceOf(address(this)) - c0;
            _sell(legs, s.collateral, s.debt, seized);
        }

        uint256 got = IERC20(s.debt).balanceOf(address(this));
        uint256 need = debtBefore + owed + s.minProfit;
        // got/need without the pre-existing balance: what the shot produced vs flash owed + minProfit
        if (got < need) revert ProfitTooLow(got > debtBefore ? got - debtBefore : 0, owed + s.minProfit);

        emit AaveLiquidated(s.user, s.collateral, s.debt, seized, repaid, got - debtBefore - owed);
        return s.debt;
    }

    function _sell(Leg[] memory legs, address coll, address debt, uint256 seized) internal {
        uint256 n = legs.length;
        uint256 used;
        for (uint256 i = 0; i < n; ++i) {
            Leg memory leg = legs[i];
            uint256 amount = leg.amountIn;
            // 0 = the rest of what this shot seized (never older collateral sitting in the contract)
            if (amount == 0 || used + amount > seized) amount = seized - used;
            used += amount;
            address tokenIn = coll;
            uint256 m = leg.hops.length;
            for (uint256 j = 0; j < m; ++j) {
                Hop memory hop = leg.hops[j];
                amount = _swap(hop, tokenIn, amount);
                tokenIn = hop.tokenOut;
            }
            if (tokenIn != debt) revert BadHop();   // every leg must end in the debt token
        }
    }

    // ── Swaps (MorphoLiquidatorV5, verbatim) ──────────────────────────────────

    function _swap(Hop memory hop, address tokenIn, uint256 amountIn) internal returns (uint256 out) {
        if (amountIn == 0) return 0;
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
        } else if (hop.kind == HOP_BALANCER) {
            // Gnosis keeps most of its depth in Balancer V2 (sDAI/USDC.e, wstETH/sDAI): the winners of
            // Aave V3 Gnosis exit through it. Not usable inside a FLASH_BALANCER shot (Vault is nonReentrant).
            if (hop.target != address(BALANCER) || address(BALANCER) == address(0)) revert TargetNotAllowed();
            _approve(tokenIn, hop.target, amountIn);
            out = IBalancerVault(hop.target).swap(
                IBalancerVault.SingleSwap(abi.decode(hop.data, (bytes32)), 0, tokenIn, hop.tokenOut, amountIn, ""),
                IBalancerVault.FundManagement(address(this), false, address(this), false),
                0, block.timestamp
            );
            _approve(tokenIn, hop.target, 0);
        } else if (hop.kind == HOP_CURVE) {
            // Curve stableswap(-ng) exchange(int128,int128,uint256,uint256): dx = the real amount of this
            // hop, so it can follow a V3 hop (an aggregator hop cannot — its amountIn is baked off-chain).
            // Gnosis after the Nov 2025 Balancer pause: sDAI/USDC.e exits through Curve 0x4a053d86.
            if (!swapTargets[hop.target]) revert TargetNotAllowed();
            (int128 ci, int128 cj) = abi.decode(hop.data, (int128, int128));
            uint256 before = IERC20(hop.tokenOut).balanceOf(address(this));
            _approve(tokenIn, hop.target, amountIn);
            (bool ok,) = hop.target.call(abi.encodeWithSelector(0x3df02124, ci, cj, amountIn, uint256(0)));
            if (!ok) revert SwapFailed();
            _approve(tokenIn, hop.target, 0);
            out = IERC20(hop.tokenOut).balanceOf(address(this)) - before;
        } else if (hop.kind == HOP_ERC4626) {
            // The vault itself as a swap, at its own rate, no slippage: tokenIn == vault → redeem shares into the
            // asset; tokenOut == vault → deposit the asset. Gnosis: sDAI ↔ WXDAI — the V3 / Balancer pools around
            // WXDAI are thin (G9 15.10: $100k GNO → WXDAI loses 46%), the vault is not.
            if (!swapTargets[hop.target]) revert TargetNotAllowed();
            if (tokenIn == hop.target) {
                out = IERC4626(hop.target).redeem(amountIn, address(this), address(this));
            } else if (hop.tokenOut == hop.target) {
                _approve(tokenIn, hop.target, amountIn);
                out = IERC4626(hop.target).deposit(amountIn, address(this));
                _approve(tokenIn, hop.target, 0);
            } else {
                revert BadHop();
            }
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

    function enosysdexV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function algebraSwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _payPool(amount0Delta, amount1Delta, data);
    }

    function _payPool(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (msg.sender != address(uint160(_tload(T_EXPECTED_POOL)))) revert BadCallback();
        _tstore(T_EXPECTED_POOL, 0);   // one payment per swap
        uint256 pay = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        if (pay > _tload(T_MAX_PAY)) revert BadCallback();
        _transfer(abi.decode(data, (address)), msg.sender, pay);
    }

    // ── Precheck: the pool's own verdict, read-only ───────────────────────────

    function checkLiquidatable(address collateral, address debt, address user) external view returns (uint8) {
        return _precheck(collateral, debt, user);
    }

    function _precheck(address collateral, address debt, address user) internal view returns (uint8) {
        (, uint256 totalDebtBase,,,, uint256 hf) = POOL.getUserAccountData(user);
        if (totalDebtBase == 0) return SKIP_NO_DEBT;
        if (hf >= HF_ONE) return SKIP_HEALTHY;
        (address aToken, address vDebt) = _reserveTokens(collateral, debt);
        if (IERC20(vDebt).balanceOf(user) == 0) return SKIP_NO_DEBT_RES;
        if (IERC20(aToken).balanceOf(user) == 0) return SKIP_NO_COLL;
        return OK;
    }

    /// getReserveData(asset) — the 15-word ReserveData of 3.0/3.1 and ReserveDataLegacy of 3.2+
    /// share the layout: aTokenAddress = word 8, variableDebtTokenAddress = word 10. Read raw so
    /// one build serves forks on either revision (Neverland POOL_REVISION 2, Gnosis 3.x).
    function _reserveTokens(address collateral, address debt) internal view returns (address aToken, address vDebt) {
        aToken = _word(collateral, 8);
        vDebt = _word(debt, 10);
    }

    function _word(address asset, uint256 i) internal view returns (address a) {
        (bool ok, bytes memory ret) = address(POOL).staticcall(abi.encodeWithSelector(0x35ea6a75, asset));
        if (!ok || ret.length < 32 * (i + 1)) revert BadCallback();
        assembly { a := mload(add(add(ret, 32), mul(i, 32))) }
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

    // ── Transient storage (EIP-1153: Monad, Gnosis, Base, Arbitrum, Flare) ────

    function _tstore(bytes32 slot, uint256 v) internal { assembly { tstore(slot, v) } }
    function _tload(bytes32 slot) internal view returns (uint256 v) { assembly { v := tload(slot) } }
}
