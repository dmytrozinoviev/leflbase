// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title  FlashLiquidator v21 (Base)
 * @notice Multi-strategy flash execution contract for Aave v3 liquidations on Base.
 *         v21: Phase 7 (le-base decoupling) — removed Kairos Express Lane support
 *              (payKairos bool, _payKairos(), KAIROS_PAYMENT, kairosMinBidWei) — no
 *              Timeboost/Express-Lane equivalent exists on Base. Replaced Camelot
 *              (Algebra DEX, never deployed on Base) with Aerodrome SlipStream (a
 *              Uniswap V3 fork, real Base liquidity) as the second swap venue for LST
 *              collateral. Fixed WETH/profitTokenList constants, which were still
 *              hardcoded to Arbitrum addresses post-fork. kairosEthReserve renamed to
 *              ethSweepReserve (mechanism kept, Kairos framing dropped).
 *         v20: payKairos bool added to all entry points — Kairos bid paid only when
 *              caller determines profit_usd > KAIROS_BID_ETH × eth_price. Python sets
 *              this at calldata-build time; false = skip payment (normal RPC path).
 *         v19: added liquidateManyBalancer (bundle via Balancer 0% FL, saves 0.09% vs Aave FL),
 *              fixed per-swap amountOutMinimum in _executeMultiLiquidation (debtAmounts[i]→1),
 *              added weETH and tBTC to profitTokenList.
 *         v18: added aToken fallback mode (receiveAToken=true) for frozen LST markets,
 *              and Camelot residual mode (exactOutputSingle — leftover LST swept as bonus).
 *         v17: Camelot/Fluid/Split LST routing (weETH/wstETH/ezETH).
 *         v16: Kairos Express Lane payment support.
 *
 * Supported operations:
 *   OP_LIQUIDATE            (0)  — single Aave flash loan liquidation
 *   OP_MULTI_LIQ            (2)  — bundle liquidation (multiple borrowers, Aave FL 0.09%)
 *   OP_AERODROME_LIQ        (3)  — Aerodrome SlipStream swap (LST → WETH → debt)
 *   OP_SPLIT_LIQ            (4)  — split: Aerodrome + Fluid (mid-size LST positions)
 *   OP_FLUID_LIQ            (5)  — Fluid DEX swap (LST → native ETH → WETH → debt)
 *   OP_BALANCER_LIQ        (11)  — Balancer 0% fee liquidation (debt token FL)
 *   OP_AERODROME_ATOKEN_LIQ (8)  — v18: Aerodrome + aToken unwrap (frozen market fallback)
 *   OP_FLUID_ATOKEN_LIQ     (9)  — v18: Fluid + aToken unwrap
 *   OP_SPLIT_ATOKEN_LIQ    (10)  — v18: Split + aToken unwrap
 *   OP_MULTI_BALANCER_LIQ  (15)  — v19: bundle liquidation via Balancer 0% fee FL
 *
 * Addresses (Base mainnet, verified):
 *   Aave v3 Pool:              0xA238Dd80C259a72e81d7e4664a9801593F98d1c5
 *   Uniswap V3 SwapRouter02:   (see config.py / deploy.js — confirmed Base address)
 *   Aerodrome SlipStream Router: 0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5
 *   Balancer Vault:            0xBA12222222228d8Ba445958a75a0704d566BF2C8 (same on all EVM chains)
 *   WETH (OP-Stack predeploy): 0x4200000000000000000000000000000000000006
 *   Fluid: liquidateFluid/liquidateSplit (OP 4/5/9/10) are DISABLED on the Python side
 *   (2026-08-12, §7-R review) — the pool addresses in workers/decision_worker.py and
 *   workers/dex_liquidity_worker.py were leftover Arbitrum addresses that resolve to
 *   DIFFERENT, unrelated pools on Base (weETH's "Fluid pool" is actually wstETH/ETH,
 *   etc.) and would revert on-chain. The Solidity functions still exist (harmless,
 *   unreachable — decision_worker/profit_simulator never select these venues) but must
 *   NOT be wired up again without real Base Fluid pool addresses verified on-chain.
 */

// ── Minimal interfaces ────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

interface IAavePool {
    function liquidationCall(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 debtToCover,
        bool    receiveAToken
    ) external;

    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes   calldata params,
        uint16  referralCode
    ) external;

    // v18: needed to unwrap aTokens after receiveAToken=true liquidation
    function withdraw(address asset, uint256 amount, address to) external returns (uint256);
}

interface ISwapRouter {
    struct ExactInputParams {
        bytes   path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }
    function exactInput(ExactInputParams calldata params) external returns (uint256 amountOut);
}

// ── Aerodrome SlipStream SwapRouter (Uniswap V3 fork, Base) ──────────────────
// SlipStream preserves the Uniswap V3 callback interface but identifies pools by
// int24 tickSpacing, not uint24 fee, and its ExactInputSingleParams struct includes
// `deadline` (unlike SWAP_ROUTER above, which is SwapRouter02-shaped and dropped it).
// Field order verified against github.com/aerodrome-finance/slipstream
// contracts/periphery/interfaces/ISwapRouter.sol (2026-08-12) — do NOT reuse
// ISwapRouter's struct here, the layouts are not calldata-compatible.
// Base mainnet Router: 0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5

interface IAerodromeSwapRouter {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        int24   tickSpacing;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }
    function exactInputSingle(ExactInputSingleParams calldata params)
        external payable returns (uint256 amountOut);
}

// ── Fluid DEX (v17: LST → native ETH swap) ───────────────────────────────────
// swapIn(swap0to1=true): token0 (weETH/wstETH) IN → token1 (native ETH) OUT
// Selector: 0x0e2e31e4. Verified on-chain 2026-05-18.

interface IFluidDex {
    function swapIn(
        bool    swap0to1,
        uint256 amountIn,
        uint256 amountOutMin
    ) external returns (uint256 amountOut);
}

// ── WETH deposit (wrap native ETH → WETH ERC20) ───────────────────────────────

interface IWETH {
    function deposit() external payable;
}

// ── Balancer V2 Vault interface ───────────────────────────────────────────────

interface IBalancerVault {
    function flashLoan(
        address recipient,
        address[] memory tokens,
        uint256[] memory amounts,
        bytes   memory userData
    ) external;
}

// ── Main contract ─────────────────────────────────────────────────────────────

contract FlashLiquidator {

    IAavePool           public immutable POOL;
    ISwapRouter         public immutable SWAP_ROUTER;
    IAerodromeSwapRouter public immutable AERODROME_ROUTER;
    IBalancerVault      public immutable BALANCER_VAULT;
    address             public immutable owner;

    mapping(address => bool) public operators;

    // Re-entrancy guard for Balancer flash loan
    bool private _inBalancerFlashLoan;

    // WETH on Base (OP-Stack canonical predeploy, same address on all OP-Stack chains)
    address constant WETH = 0x4200000000000000000000000000000000000006;

    // ETH kept on contract after auto-sweep (gas float for future ops, e.g. manual sends).
    // v21: renamed from kairosEthReserve — the reserve mechanism itself is unrelated to
    // Kairos, only the Arbitrum Express-Lane framing was. Adjust via setEthSweepReserve().
    uint256 public ethSweepReserve = 0.01 ether;
    // All known profit tokens (Aave v3 Base debt assets + USDT, Morpho permissionless
    // markets can settle in it too). Auto-sweep checks every token in this list after
    // each liquidation, so no ERC20 ever lingers on the contract. Manage via
    // setProfitTokenList(). Anything not in this list is still recoverable manually via
    // withdraw(token, 0).
    address[] public profitTokenList;

    // ── Op type constants ─────────────────────────────────────────────────────
    uint8 constant OP_LIQUIDATE             = 0;
    uint8 constant OP_MULTI_LIQ             = 2;
    uint8 constant OP_AERODROME_LIQ         = 3;
    uint8 constant OP_SPLIT_LIQ             = 4;
    uint8 constant OP_FLUID_LIQ             = 5;
    uint8 constant OP_AERODROME_ATOKEN_LIQ  = 8;   // v18: receiveAToken=true → POOL.withdraw → Aerodrome
    uint8 constant OP_FLUID_ATOKEN_LIQ      = 9;   // v18: receiveAToken=true → POOL.withdraw → Fluid
    uint8 constant OP_SPLIT_ATOKEN_LIQ      = 10;  // v18: receiveAToken=true → POOL.withdraw → Split
    uint8 constant OP_BALANCER_LIQ          = 11;
    uint8 constant OP_MULTI_BALANCER_LIQ    = 15;  // v19: bundle via Balancer 0% fee FL

    // ── Events ────────────────────────────────────────────────────────────────

    event LiquidationExecuted(
        address indexed borrower,
        address indexed collateralAsset,
        address indexed debtAsset,
        uint256 debtCovered,
        uint256 collateralReceived,
        uint256 repayAmount,
        uint256 profit
    );

    event BundleLiquidationExecuted(
        uint256 n,
        uint256 totalDebt,
        uint256 repayAmount,
        uint256 profit
    );

    event BalancerLiquidationExecuted(
        address indexed borrower,
        address indexed collateralAsset,
        address indexed debtAsset,
        uint256 debtAmount,
        uint256 collateralReceived,
        uint256 profit
    );

    // v21: Aerodrome SlipStream liquidation (LST → WETH on Aerodrome, optional WETH → debt tail)
    event AerodromeLiquidationExecuted(
        address indexed borrower,
        address indexed collateralAsset,
        address indexed debtAsset,
        uint256 debtAmount,
        uint256 collateralReceived,
        uint256 profit
    );

    // v17: Fluid DEX liquidation (LST → native ETH → WETH, optional WETH → debt tail)
    event FluidLiquidationExecuted(
        address indexed borrower,
        address indexed collateralAsset,
        address indexed debtAsset,
        uint256 debtAmount,
        uint256 collateralReceived,
        uint256 ethFromFluid,
        uint256 profit
    );

    event SplitLiquidationExecuted(
        address indexed borrower,
        address indexed collateralAsset,
        address indexed debtAsset,
        uint256 debtAmount,
        uint256 collateralSeized,
        uint256 aeroPart,
        uint256 fluidPart,
        uint256 profit
    );

    // ── Constructor ───────────────────────────────────────────────────────────

    constructor(
        address pool,
        address swapRouter,
        address aerodromeRouter,
        address balancerVault
    ) {
        POOL             = IAavePool(pool);
        SWAP_ROUTER      = ISwapRouter(swapRouter);
        AERODROME_ROUTER = IAerodromeSwapRouter(aerodromeRouter);
        BALANCER_VAULT   = IBalancerVault(balancerVault);
        owner            = msg.sender;
        operators[msg.sender] = true;

        // Pre-populate with Aave v3 Base debt tokens (config.py DEBT_TOKENS, verified
        // Phase 5 §5.6) + USDT (real Base token, appears as Morpho loan asset — see
        // config.py STABLECOINS comment).
        profitTokenList.push(0x4200000000000000000000000000000000000006); // WETH
        profitTokenList.push(0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913); // USDC
        profitTokenList.push(0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf); // cbBTC
        profitTokenList.push(0x6Bb7a212910682DCFdbd5BCBb3e28FB4E8da10Ee); // GHO
        profitTokenList.push(0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42); // EURC
        profitTokenList.push(0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2); // USDT
    }

    // ── Modifiers ─────────────────────────────────────────────────────────────

    modifier onlyOwner() {
        require(msg.sender == owner, "FL: not owner");
        _;
    }

    modifier onlyOperator() {
        require(operators[msg.sender], "FL: not operator");
        _;
    }

    modifier onlyPool() {
        require(msg.sender == address(POOL), "FL: caller not Aave Pool");
        _;
    }

    // I-1 (2026-05-19): reject TX that arrives after deadline (stale nonce / retry protection).
    // deadline == 0 → no check (backwards-compatible default).
    modifier checkDeadline(uint256 deadline) {
        require(deadline == 0 || block.timestamp <= deadline, "FL: EXPIRED");
        _;
    }

    // ── Operator management ───────────────────────────────────────────────────

    function addOperator(address op) external onlyOwner {
        operators[op] = true;
    }

    function removeOperator(address op) external onlyOwner {
        operators[op] = false;
    }

    // ── Configuration ─────────────────────────────────────────────────────────

    function setEthSweepReserve(uint256 _wei) external onlyOwner {
        ethSweepReserve = _wei;
    }

    function setProfitTokenList(address[] calldata tokens) external onlyOwner {
        profitTokenList = tokens;
    }

    // Sweep a single ERC20 token to owner if balance > 0.
    function _sweepToken(address token) internal {
        uint256 bal = IERC20(token).balanceOf(address(this));
        if (bal > 0) IERC20(token).transfer(owner, bal);
    }

    // Auto-sweep ALL profit tokens + ETH reserve to owner after each liquidation.
    // - Sweeps profitToken (current liquidation's debt token) first.
    // - Then sweeps every token in profitTokenList (catches residuals from other tokens).
    // - Sends ETH above ethSweepReserve to owner; ETH failure silently ignored.
    function _autosweep(address profitToken) internal {
        _sweepToken(profitToken);

        address[] memory list = profitTokenList;
        uint256 n = list.length;
        for (uint256 i = 0; i < n; i++) {
            if (list[i] != profitToken) _sweepToken(list[i]);
        }

        uint256 ethBal = address(this).balance;
        uint256 reserve = ethSweepReserve;
        if (ethBal > reserve) {
            (bool ok,) = owner.call{value: ethBal - reserve}("");
            ok;
        }
    }

    // ── Entry points ──────────────────────────────────────────────────────────

    function liquidate(
        address borrower,
        address collateral,
        address debt,
        uint256 debtAmount,
        bytes   calldata swapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_LIQUIDATE, borrower, collateral, swapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    /**
     * @notice Bundle liquidation: multiple borrowers, same debt token, one flash loan.
     */
    function liquidateMany(
        address[] calldata borrowers,
        address[] calldata collaterals,
        address            debtAsset,
        uint256[] calldata debtAmounts,
        bytes[]   calldata swapPaths,
        uint256            totalMinProfitWei,
        uint256            deadline
    ) external onlyOperator checkDeadline(deadline) {
        require(borrowers.length > 0,                  "FL: empty bundle");
        require(borrowers.length == collaterals.length, "FL: length mismatch col");
        require(borrowers.length == debtAmounts.length, "FL: length mismatch amt");
        require(borrowers.length == swapPaths.length,   "FL: length mismatch path");

        uint256 totalDebt;
        for (uint256 i = 0; i < debtAmounts.length; i++) {
            totalDebt += debtAmounts[i];
        }
        require(totalDebt > 0, "FL: zero total debt");

        bytes memory params = abi.encode(
            OP_MULTI_LIQ,
            borrowers, collaterals, debtAmounts, swapPaths,
            totalMinProfitWei
        );
        POOL.flashLoanSimple(address(this), debtAsset, totalDebt, params, 0);
        _autosweep(debtAsset);
    }

    /**
     * @notice v15: Aave v3 liquidation using Balancer flash loan (0% fee).
     */
    function liquidateBalancerDebt(
        address borrower,
        address collateral,
        address debt,
        uint256 debtAmount,
        bytes   calldata swapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        require(!_inBalancerFlashLoan, "FL: re-entrancy");
        _inBalancerFlashLoan = true;

        address[] memory tokens  = new address[](1);
        uint256[] memory amounts = new uint256[](1);
        tokens[0]  = debt;
        amounts[0] = debtAmount;

        bytes memory userData = abi.encode(
            OP_BALANCER_LIQ, borrower, collateral, swapPath, minProfitWei
        );

        BALANCER_VAULT.flashLoan(address(this), tokens, amounts, userData);
        _autosweep(debt);
    }

    /**
     * @notice v19: Bundle liquidation via Balancer 0% fee flash loan.
     *         Same as liquidateMany but saves 0.09% Aave FL fee on the total debt.
     *         Profit check is at bundle level — individual swaps use amountOutMinimum=1.
     */
    function liquidateManyBalancer(
        address[] calldata borrowers,
        address[] calldata collaterals,
        address            debtAsset,
        uint256[] calldata debtAmounts,
        bytes[]   calldata swapPaths,
        uint256            totalMinProfitWei,
        uint256            deadline
    ) external onlyOperator checkDeadline(deadline) {
        require(!_inBalancerFlashLoan, "FL: re-entrancy");
        require(borrowers.length > 0,                   "FL: empty bundle");
        require(borrowers.length == collaterals.length,  "FL: length mismatch col");
        require(borrowers.length == debtAmounts.length,  "FL: length mismatch amt");
        require(borrowers.length == swapPaths.length,    "FL: length mismatch path");

        uint256 totalDebt;
        for (uint256 i = 0; i < debtAmounts.length; i++) {
            totalDebt += debtAmounts[i];
        }
        require(totalDebt > 0, "FL: zero total debt");

        _inBalancerFlashLoan = true;

        address[] memory tokens  = new address[](1);
        uint256[] memory amounts = new uint256[](1);
        tokens[0]  = debtAsset;
        amounts[0] = totalDebt;

        bytes memory userData = abi.encode(
            OP_MULTI_BALANCER_LIQ,
            borrowers, collaterals, debtAmounts, swapPaths,
            totalMinProfitWei
        );

        BALANCER_VAULT.flashLoan(address(this), tokens, amounts, userData);
        _autosweep(debtAsset);
    }

    /**
     * @notice v21: LST liquidation via Aerodrome SlipStream swap.
     *
     * Flow:
     *   1. Aave flashLoanSimple(debt, debtAmount) → executeOperation
     *   2. liquidationCall → seize LST collateral (weETH, wstETH, cbETH, ...)
     *   3. AERODROME_ROUTER.exactInputSingle(collateral → WETH, given tickSpacing)
     *   4. If tailSwapPath.length > 0: UniV3.exactInput(WETH → debt)
     *   5. Repay Aave flash loan
     *
     * @param borrower        Under-collateralized Aave v3 borrower
     * @param collateral      LST collateral to seize
     * @param debt            Debt token (= flash loan asset)
     * @param debtAmount      Amount to repay (debt token units)
     * @param aeroTickSpacing Aerodrome SlipStream pool tick spacing for collateral/WETH
     *                        (unlike Uniswap V3 fee tiers, SlipStream pools are identified
     *                        by tickSpacing, not a fee — see config.py AERODROME_TICK_SPACING)
     * @param tailSwapPath    UniV3 path WETH → debt (empty bytes if debt == WETH)
     * @param minProfitWei    Minimum profit in debt token units
     */
    function liquidateAerodrome(
        address borrower,
        address collateral,
        address debt,
        uint256 debtAmount,
        int24   aeroTickSpacing,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_AERODROME_LIQ, borrower, collateral, aeroTickSpacing, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    /**
     * @notice v17: LST liquidation via Fluid DEX (native ETH output).
     *
     * Flow:
     *   1. Aave flashLoanSimple(debt, debtAmount) → executeOperation
     *   2. liquidationCall → seize LST collateral
     *   3. approve(fluidPool, collateral); IFluidDex.swapIn(true, amount, 1) → native ETH
     *   4. WETH.deposit{value: ethReceived}() → WETH
     *   5. If tailSwapPath.length > 0: UniV3.exactInput(WETH → debt)
     *   6. Repay Aave flash loan
     *
     * @param borrower      Under-collateralized Aave v3 borrower
     * @param collateral    LST collateral to seize (weETH, wstETH)
     * @param debt          Debt token (= flash loan asset)
     * @param debtAmount    Amount to repay (debt token units)
     * @param fluidPool     Fluid DEX pool address (weETH/ETH or wstETH/ETH)
     * @param tailSwapPath  UniV3 path WETH → debt (empty bytes if debt == WETH)
     * @param minProfitWei  Minimum profit in debt token units
     */
    function liquidateFluid(
        address borrower,
        address collateral,
        address debt,
        uint256 debtAmount,
        address fluidPool,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_FLUID_LIQ, borrower, collateral, fluidPool, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    /**
     * @notice v17 B-12: LST liquidation via split routing — Aerodrome handles aeroAmount,
     *         Fluid handles the remainder. Used for mid-size positions where neither venue
     *         alone has sufficient capacity but combined they do.
     *
     * Flow:
     *   1. Aave flashLoanSimple(debt, debtAmount) → executeOperation
     *   2. liquidationCall → seize LST collateral
     *   3. Aerodrome leg: approve(AERODROME_ROUTER, aeroAmount); exactInputSingle → WETH
     *   4. Fluid leg: approve(fluidPool, remainder); swapIn → native ETH → WETH.deposit()
     *   5. Combined WETH: if tailSwapPath.length > 0, UniV3.exactInput(WETH → debt)
     *   6. Repay Aave flash loan
     *
     * @param borrower        Under-collateralized Aave v3 borrower
     * @param collateral      LST collateral to seize (weETH, wstETH, ezETH, ...)
     * @param debt            Debt token (= flash loan asset)
     * @param debtAmount      Amount to repay (debt token units)
     * @param fluidPool       Fluid DEX pool address for the LST token
     * @param aeroAmount      Collateral tokens (Wei) routed to Aerodrome; rest goes to Fluid
     * @param aeroTickSpacing Aerodrome SlipStream pool tick spacing for collateral/WETH
     * @param tailSwapPath    UniV3 path WETH → debt (empty bytes if debt == WETH)
     * @param minProfitWei    Minimum profit in debt token units
     */
    function liquidateSplit(
        address borrower,
        address collateral,
        address debt,
        uint256 debtAmount,
        address fluidPool,
        uint256 aeroAmount,
        int24   aeroTickSpacing,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_SPLIT_LIQ, borrower, collateral, fluidPool, aeroAmount, aeroTickSpacing, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    // ── v18: aToken fallback entry points ────────────────────────────────────
    //
    // Used when Aave has frozen the LST market (e.g. after an oracle incident).
    // receiveAToken=false would revert; receiveAToken=true still works — the contract
    // receives an aToken, then calls POOL.withdraw() to get underlying.

    function liquidateAerodromeAtoken(
        address borrower,
        address collateral,
        address aToken,
        address debt,
        uint256 debtAmount,
        int24   aeroTickSpacing,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_AERODROME_ATOKEN_LIQ, borrower, collateral, aToken, aeroTickSpacing, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    function liquidateFluidAtoken(
        address borrower,
        address collateral,
        address aToken,
        address debt,
        uint256 debtAmount,
        address fluidPool,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_FLUID_ATOKEN_LIQ, borrower, collateral, aToken, fluidPool, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    function liquidateSplitAtoken(
        address borrower,
        address collateral,
        address aToken,
        address debt,
        uint256 debtAmount,
        address fluidPool,
        uint256 aeroAmount,
        int24   aeroTickSpacing,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_SPLIT_ATOKEN_LIQ, borrower, collateral, aToken, fluidPool, aeroAmount, aeroTickSpacing, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debt, debtAmount, params, 0);
        _autosweep(debt);
    }

    // ── Flash loan callbacks ──────────────────────────────────────────────────

    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes   calldata params
    ) external onlyPool returns (bool) {
        require(initiator == address(this), "FL: invalid initiator");

        uint8 opType = abi.decode(params, (uint8));

        if (opType == OP_LIQUIDATE) {
            return _executeLiquidation(asset, amount, premium, params);
        } else if (opType == OP_MULTI_LIQ) {
            return _executeMultiLiquidation(asset, amount, premium, params);
        } else if (opType == OP_AERODROME_LIQ) {
            return _executeAerodromeLiquidation(asset, amount, premium, params);
        } else if (opType == OP_SPLIT_LIQ) {
            return _executeSplitLiquidation(asset, amount, premium, params);
        } else if (opType == OP_FLUID_LIQ) {
            return _executeFluidLiquidation(asset, amount, premium, params);
        } else if (opType == OP_AERODROME_ATOKEN_LIQ) {
            return _executeAerodromeAtokenLiquidation(asset, amount, premium, params);
        } else if (opType == OP_FLUID_ATOKEN_LIQ) {
            return _executeFluidAtokenLiquidation(asset, amount, premium, params);
        } else if (opType == OP_SPLIT_ATOKEN_LIQ) {
            return _executeSplitAtokenLiquidation(asset, amount, premium, params);
        }

        revert("FL: unknown opType");
    }

    function receiveFlashLoan(
        address[] memory tokens,
        uint256[] memory amounts,
        uint256[] memory feeAmounts,
        bytes    memory userData
    ) external {
        require(msg.sender == address(BALANCER_VAULT), "FL: caller not Balancer Vault");
        require(_inBalancerFlashLoan, "FL: not in flash loan");
        _inBalancerFlashLoan = false;

        address flashToken = tokens[0];
        uint256 amount     = amounts[0];
        uint256 fee        = feeAmounts[0];

        uint8 opType = abi.decode(userData, (uint8));

        if (opType == OP_BALANCER_LIQ) {
            (
                ,
                address borrower,
                address collateral,
                bytes memory swapPath,
                uint256 minProfitWei
            ) = abi.decode(userData, (uint8, address, address, bytes, uint256));
            _executeBalancerLiquidation(flashToken, amount, fee, borrower, collateral, swapPath, minProfitWei);
        } else if (opType == OP_MULTI_BALANCER_LIQ) {
            _executeMultiBalancerLiquidation(flashToken, amount, fee, userData);
        } else {
            revert("FL: unknown Balancer opType");
        }
    }

    // ── Internal handlers ─────────────────────────────────────────────────────

    function _executeLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            bytes memory swapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, bytes, uint256));

        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, false);

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: no collateral received");

        IERC20(collateral).approve(address(SWAP_ROUTER), collateralBalance);

        uint256 repayAmount = amount + premium;
        uint256 swapOut = SWAP_ROUTER.exactInput(
            ISwapRouter.ExactInputParams({
                path:             swapPath,
                recipient:        address(this),
                amountIn:         collateralBalance,
                amountOutMinimum: repayAmount + minProfitWei
            })
        );

        IERC20(asset).approve(address(POOL), repayAmount);

        emit LiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, repayAmount, swapOut - repayAmount);
        return true;
    }

    function _executeMultiLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address[] memory borrowers,
            address[] memory collaterals,
            uint256[] memory debtAmounts,
            bytes[] memory swapPaths,
            uint256 totalMinProfitWei
        ) = abi.decode(params, (uint8, address[], address[], uint256[], bytes[], uint256));

        uint256 n = borrowers.length;
        uint256 repayAmount = amount + premium;

        // I-3 (2026-05-19): try/catch — one borrower failing (already liquidated, HF recovered)
        // does not revert the whole batch. Remaining collateral from successful liquidations
        // still covers the flash loan repayment if the bundle profit check passes.
        for (uint256 i = 0; i < n; i++) {
            IERC20(asset).approve(address(POOL), debtAmounts[i]);
            try POOL.liquidationCall(collaterals[i], asset, borrowers[i], debtAmounts[i], false) {
            } catch {
                IERC20(asset).approve(address(POOL), 0);
            }
        }

        for (uint256 i = 0; i < n; i++) {
            uint256 collBalance = IERC20(collaterals[i]).balanceOf(address(this));
            if (collBalance == 0) continue;

            IERC20(collaterals[i]).approve(address(SWAP_ROUTER), collBalance);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             swapPaths[i],
                    recipient:        address(this),
                    amountIn:         collBalance,
                    amountOutMinimum: 1  // v19: profit check at bundle level (finalBalance >= repayAmount + totalMinProfitWei)
                })
            );
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + totalMinProfitWei, "FL: bundle profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit BundleLiquidationExecuted(n, amount, repayAmount, finalBalance - repayAmount);
        return true;
    }

    // v21 ── Aerodrome SlipStream liquidation ───────────────────────────────────

    function _executeAerodromeLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            int24   aeroTickSpacing,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, int24, bytes, uint256));

        uint256 repayAmount = amount + premium;

        // Step 1: liquidate → seize LST collateral
        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, false);

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: aero liq: no collateral");

        // Step 2: swap LST → WETH on Aerodrome SlipStream (pool selected by tickSpacing)
        IERC20(collateral).approve(address(AERODROME_ROUTER), collateralBalance);
        uint256 wethOut = AERODROME_ROUTER.exactInputSingle(
            IAerodromeSwapRouter.ExactInputSingleParams({
                tokenIn:           collateral,
                tokenOut:          WETH,
                tickSpacing:       aeroTickSpacing,
                recipient:         address(this),
                deadline:          block.timestamp + 60,
                amountIn:          collateralBalance,
                amountOutMinimum:  1,
                sqrtPriceLimitX96: 0
            })
        );
        require(wethOut > 0, "FL: aero liq: zero WETH from Aerodrome");

        // Step 3: if debt != WETH, swap WETH → debt via Uniswap tail path
        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             tailSwapPath,
                    recipient:        address(this),
                    amountIn:         wethBal,
                    amountOutMinimum: repayAmount + minProfitWei
                })
            );
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: aero liq: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit AerodromeLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, finalBalance - repayAmount);
        return true;
    }

    // v17 ── Fluid DEX liquidation ─────────────────────────────────────────────

    function _executeFluidLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            address fluidPool,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, bytes, uint256));

        uint256 repayAmount = amount + premium;

        // Step 1: liquidate → seize LST collateral
        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, false);

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: fluid liq: no collateral");

        // Step 2: swap LST → native ETH via Fluid pool (swap0to1=true: token0 IN, native ETH OUT)
        IERC20(collateral).approve(fluidPool, collateralBalance);
        uint256 ethBefore = address(this).balance;
        IFluidDex(fluidPool).swapIn(true, collateralBalance, 1);
        uint256 ethReceived = address(this).balance - ethBefore;
        require(ethReceived > 0, "FL: fluid liq: zero ETH");

        // Step 3: wrap ETH → WETH
        IWETH(WETH).deposit{value: ethReceived}();

        // Step 4: if debt != WETH, swap WETH → debt via Uniswap tail path
        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             tailSwapPath,
                    recipient:        address(this),
                    amountIn:         wethBal,
                    amountOutMinimum: repayAmount + minProfitWei
                })
            );
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: fluid liq: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit FluidLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, ethReceived, finalBalance - repayAmount);
        return true;
    }

    // v17 B-12 ── Split (Aerodrome + Fluid) LST liquidation ────────────────────

    function _executeSplitLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            address fluidPool,
            uint256 aeroAmount,
            int24   aeroTickSpacing,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, uint256, int24, bytes, uint256));

        uint256 repayAmount = amount + premium;

        // Step 1: liquidate → seize LST collateral
        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, false);

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: split liq: no collateral");

        // Step 2: split collateral — Aerodrome gets aeroAmount (or all if less available)
        uint256 aeroPart  = aeroAmount < collateralBalance ? aeroAmount : collateralBalance;
        uint256 fluidPart = collateralBalance - aeroPart;

        // Step 3: Aerodrome leg → WETH
        uint256 wethFromAero;
        if (aeroPart > 0) {
            IERC20(collateral).approve(address(AERODROME_ROUTER), aeroPart);
            wethFromAero = AERODROME_ROUTER.exactInputSingle(
                IAerodromeSwapRouter.ExactInputSingleParams({
                    tokenIn:           collateral,
                    tokenOut:          WETH,
                    tickSpacing:       aeroTickSpacing,
                    recipient:         address(this),
                    deadline:          block.timestamp + 60,
                    amountIn:          aeroPart,
                    amountOutMinimum:  1,
                    sqrtPriceLimitX96: 0
                })
            );
        }

        // Step 4: Fluid leg → native ETH → WETH
        uint256 wethFromFluid;
        if (fluidPart > 0) {
            IERC20(collateral).approve(fluidPool, fluidPart);
            uint256 ethBefore = address(this).balance;
            IFluidDex(fluidPool).swapIn(true, fluidPart, 1);
            uint256 ethReceived = address(this).balance - ethBefore;
            if (ethReceived > 0) {
                IWETH(WETH).deposit{value: ethReceived}();
                wethFromFluid = ethReceived;
            }
        }

        require(wethFromAero + wethFromFluid > 0, "FL: split liq: zero WETH");

        // Step 5: if debt != WETH, swap all accumulated WETH → debt via tail path
        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             tailSwapPath,
                    recipient:        address(this),
                    amountIn:         wethBal,
                    amountOutMinimum: repayAmount + minProfitWei
                })
            );
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: split liq: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit SplitLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, aeroPart, fluidPart, finalBalance - repayAmount);
        return true;
    }

    // v18 ── Aerodrome aToken liquidation ─────────────────────────────────────
    // Flow: flashLoan(debt) → liquidationCall(receiveAToken=true) → POOL.withdraw → Aerodrome swap

    function _executeAerodromeAtokenLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            address aToken,
            int24   aeroTickSpacing,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, int24, bytes, uint256));

        uint256 repayAmount = amount + premium;

        // Liquidate: receive aToken instead of underlying (works even if market frozen)
        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, true);

        // Unwrap aToken → underlying collateral
        uint256 aBal = IERC20(aToken).balanceOf(address(this));
        require(aBal > 0, "FL: aero atoken: no aToken received");
        POOL.withdraw(collateral, aBal, address(this));

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: aero atoken: no collateral after withdraw");

        // Aerodrome swap: LST → WETH
        IERC20(collateral).approve(address(AERODROME_ROUTER), collateralBalance);
        uint256 wethOut = AERODROME_ROUTER.exactInputSingle(
            IAerodromeSwapRouter.ExactInputSingleParams({
                tokenIn:           collateral,
                tokenOut:          WETH,
                tickSpacing:       aeroTickSpacing,
                recipient:         address(this),
                deadline:          block.timestamp + 60,
                amountIn:          collateralBalance,
                amountOutMinimum:  1,
                sqrtPriceLimitX96: 0
            })
        );
        require(wethOut > 0, "FL: aero atoken: zero WETH from Aerodrome");

        // Optional tail swap: WETH → debt (only if debt != WETH)
        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(ISwapRouter.ExactInputParams({
                path:             tailSwapPath,
                recipient:        address(this),
                amountIn:         wethBal,
                amountOutMinimum: repayAmount + minProfitWei
            }));
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: aero atoken: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit AerodromeLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, finalBalance - repayAmount);
        return true;
    }

    // v18 ── Fluid aToken liquidation ─────────────────────────────────────────
    // Flow: flashLoan(debt) → liquidationCall(receiveAToken=true) → POOL.withdraw → Fluid swap

    function _executeFluidAtokenLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            address aToken,
            address fluidPool,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, address, bytes, uint256));

        uint256 repayAmount = amount + premium;

        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, true);

        uint256 aBal = IERC20(aToken).balanceOf(address(this));
        require(aBal > 0, "FL: fluid atoken: no aToken received");
        POOL.withdraw(collateral, aBal, address(this));

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: fluid atoken: no collateral after withdraw");

        // Fluid swap: LST → native ETH
        IERC20(collateral).approve(fluidPool, collateralBalance);
        uint256 ethBefore = address(this).balance;
        IFluidDex(fluidPool).swapIn(true, collateralBalance, 1);
        uint256 ethReceived = address(this).balance - ethBefore;
        require(ethReceived > 0, "FL: fluid atoken: zero ETH from Fluid");

        // Wrap ETH → WETH
        IWETH(WETH).deposit{value: ethReceived}();

        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(ISwapRouter.ExactInputParams({
                path:             tailSwapPath,
                recipient:        address(this),
                amountIn:         wethBal,
                amountOutMinimum: repayAmount + minProfitWei
            }));
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: fluid atoken: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit FluidLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, ethReceived, finalBalance - repayAmount);
        return true;
    }

    // v18 ── Split aToken liquidation ─────────────────────────────────────────
    // Flow: flashLoan(debt) → liquidationCall(receiveAToken=true) → POOL.withdraw → Split routing

    function _executeSplitAtokenLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address borrower,
            address collateral,
            address aToken,
            address fluidPool,
            uint256 aeroAmount,
            int24   aeroTickSpacing,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, address, uint256, int24, bytes, uint256));

        uint256 repayAmount = amount + premium;

        IERC20(asset).approve(address(POOL), amount);
        POOL.liquidationCall(collateral, asset, borrower, amount, true);

        uint256 aBal = IERC20(aToken).balanceOf(address(this));
        require(aBal > 0, "FL: split atoken: no aToken received");
        POOL.withdraw(collateral, aBal, address(this));

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: split atoken: no collateral after withdraw");

        uint256 aeroPart  = aeroAmount < collateralBalance ? aeroAmount : collateralBalance;
        uint256 fluidPart = collateralBalance - aeroPart;

        uint256 wethFromAero;
        if (aeroPart > 0) {
            IERC20(collateral).approve(address(AERODROME_ROUTER), aeroPart);
            wethFromAero = AERODROME_ROUTER.exactInputSingle(
                IAerodromeSwapRouter.ExactInputSingleParams({
                    tokenIn:           collateral,
                    tokenOut:          WETH,
                    tickSpacing:       aeroTickSpacing,
                    recipient:         address(this),
                    deadline:          block.timestamp + 60,
                    amountIn:          aeroPart,
                    amountOutMinimum:  1,
                    sqrtPriceLimitX96: 0
                })
            );
        }

        uint256 wethFromFluid;
        if (fluidPart > 0) {
            IERC20(collateral).approve(fluidPool, fluidPart);
            uint256 ethBefore = address(this).balance;
            IFluidDex(fluidPool).swapIn(true, fluidPart, 1);
            uint256 ethReceived = address(this).balance - ethBefore;
            if (ethReceived > 0) {
                IWETH(WETH).deposit{value: ethReceived}();
                wethFromFluid = ethReceived;
            }
        }

        require(wethFromAero + wethFromFluid > 0, "FL: split atoken: zero WETH");

        if (tailSwapPath.length > 0) {
            uint256 wethBal = IERC20(WETH).balanceOf(address(this));
            IERC20(WETH).approve(address(SWAP_ROUTER), wethBal);
            SWAP_ROUTER.exactInput(ISwapRouter.ExactInputParams({
                path:             tailSwapPath,
                recipient:        address(this),
                amountIn:         wethBal,
                amountOutMinimum: repayAmount + minProfitWei
            }));
        }

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FL: split atoken: profit insufficient");
        IERC20(asset).approve(address(POOL), repayAmount);

        emit SplitLiquidationExecuted(borrower, collateral, asset, amount, collateralBalance, aeroPart, fluidPart, finalBalance - repayAmount);
        return true;
    }

    // ── v19: Balancer 0% flash loan bundle liquidation ────────────────────────

    function _executeMultiBalancerLiquidation(
        address debtToken,
        uint256 totalAmount,
        uint256 fee,
        bytes memory userData
    ) internal {
        (
            ,
            address[] memory borrowers,
            address[] memory collaterals,
            uint256[] memory debtAmounts,
            bytes[] memory swapPaths,
            uint256 totalMinProfitWei
        ) = abi.decode(userData, (uint8, address[], address[], uint256[], bytes[], uint256));

        uint256 n = borrowers.length;

        // I-3 pattern: try/catch so one stale borrower doesn't fail the whole bundle
        for (uint256 i = 0; i < n; i++) {
            IERC20(debtToken).approve(address(POOL), debtAmounts[i]);
            try POOL.liquidationCall(collaterals[i], debtToken, borrowers[i], debtAmounts[i], false) {
            } catch {
                IERC20(debtToken).approve(address(POOL), 0);
            }
        }

        for (uint256 i = 0; i < n; i++) {
            uint256 collBalance = IERC20(collaterals[i]).balanceOf(address(this));
            if (collBalance == 0) continue;

            IERC20(collaterals[i]).approve(address(SWAP_ROUTER), collBalance);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             swapPaths[i],
                    recipient:        address(this),
                    amountIn:         collBalance,
                    amountOutMinimum: 1
                })
            );
        }

        uint256 repayAmount  = totalAmount + fee;
        uint256 finalBalance = IERC20(debtToken).balanceOf(address(this));
        require(finalBalance >= repayAmount + totalMinProfitWei, "FL: multi-bal: profit insufficient");

        IERC20(debtToken).transfer(address(BALANCER_VAULT), repayAmount);

        emit BundleLiquidationExecuted(n, totalAmount, repayAmount, finalBalance - repayAmount);
    }

    // ── v15: Balancer 0% flash loan liquidation handler ──────────────────────

    function _executeBalancerLiquidation(
        address debtToken,
        uint256 debtAmount,
        uint256 fee,
        address borrower,
        address collateral,
        bytes memory swapPath,
        uint256 minProfitWei
    ) internal {
        IERC20(debtToken).approve(address(POOL), debtAmount);
        POOL.liquidationCall(collateral, debtToken, borrower, debtAmount, false);
        IERC20(debtToken).approve(address(POOL), 0);

        uint256 collateralBalance = IERC20(collateral).balanceOf(address(this));
        require(collateralBalance > 0, "FL: bal liq: no collateral received");

        IERC20(collateral).approve(address(SWAP_ROUTER), collateralBalance);
        uint256 swapOut = SWAP_ROUTER.exactInput(
            ISwapRouter.ExactInputParams({
                path:             swapPath,
                recipient:        address(this),
                amountIn:         collateralBalance,
                amountOutMinimum: debtAmount + minProfitWei
            })
        );

        IERC20(debtToken).transfer(address(BALANCER_VAULT), debtAmount + fee);

        emit BalancerLiquidationExecuted(borrower, collateral, debtToken, debtAmount, collateralBalance, swapOut - debtAmount);
    }

    // ── Profit collection ─────────────────────────────────────────────────────

    // Withdraw ERC20 tokens to owner.
    // amount == 0  → withdraw entire balance.
    // amount  > 0  → withdraw exact amount (or entire balance if amount > balance).
    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        uint256 toSend = (amount == 0 || amount > bal) ? bal : amount;
        require(toSend > 0, "FL: zero balance");
        IERC20(token).transfer(owner, toSend);
    }

    // Withdraw ETH to owner.
    // amount == 0  → withdraw entire balance (ignores ethSweepReserve — full manual sweep).
    // amount  > 0  → withdraw exact amount (or entire balance if amount > balance).
    function withdrawETH(uint256 amount) external onlyOwner {
        uint256 bal = address(this).balance;
        uint256 toSend = (amount == 0 || amount > bal) ? bal : amount;
        require(toSend > 0, "FL: zero ETH");
        (bool ok, ) = owner.call{value: toSend}("");
        require(ok, "FL: ETH transfer failed");
    }

    receive() external payable {}
}
