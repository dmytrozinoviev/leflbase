// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title  FlashLiquidatorProtocol v4 (Base)
 * @notice Unified flash execution contract for non-Aave protocol liquidations.
 *         Flash loan: Aave v3 flashLoanSimple (0.09% fee).
 *         Swap: Uniswap V3 SwapRouter02 (exactInput) or Aerodrome SlipStream + UniV3 tail.
 *         Protocols: Compound v3 (Comet), Euler v2 (EVC), Morpho Blue.
 *         Reserved: Dolomite (OP=9), Silo Finance (OP=10) — v2 pending.
 *
 * Supported operations:
 *   OP_COMPOUND_LIQ   (6)  — Compound v3: absorb + buyCollateral
 *   OP_EULER_LIQ      (7)  — Euler v2: EVault.liquidate + redeem
 *   OP_MORPHO_LIQ     (8)  — Morpho Blue: morpho.liquidate(marketParams, ...)
 *   OP_DOLOMITE_LIQ   (9)  — reserved (v2)
 *   OP_SILO_LIQ       (10) — reserved (v2)
 *   OP_MORPHO_AERO_LIQ(11) — Morpho Blue, collateral sold on Aerodrome SlipStream
 *   OP_COMPOUND_MULTI (13) — Compound v3: multi-collateral absorb
 *
 * v4 (2026-08-14, fixplan B3в — Aerodrome for the Morpho path):
 *   - liquidateMorphoAerodrome (OP=11): the seized collateral is sold on Aerodrome
 *     SlipStream (pools identified by int24 tickSpacing, not a uint24 fee) with an
 *     optional Uniswap V3 tail leg for the mid-token → loan-token hop. On Base the real
 *     depth of everything except WETH/cbBTC-vs-USDC lives on Aerodrome, not Uniswap V3:
 *     cbETH/WETH $3.91M vs $34.9k, wstETH/WETH $2.66M vs $97.3k, weETH/WETH $573k vs
 *     $28.0k, AAVE/WETH $1.29M vs $193.5k, and LBTC/cbBTC $3.39M vs NO Uniswap V3 pool at
 *     all (LBTC was simply unliquidatable before this). Depth measured on-chain 2026-08-14,
 *     see config.AERODROME_LEGS.
 *   - amountOutMinimum on the Morpho swap legs is now `repaidAssets + premium + minProfit`
 *     instead of `flashAmount + premium + minProfit`. The unspent part of the flash
 *     (flashAmount − repaidAssets) never leaves the contract, so charging the swap for it
 *     taxed every liquidation by the whole flash safety buffer — fatal on Morpho's
 *     high-lltv markets, where the entire incentive is 0.6–1.7% (fixplan B2). The final
 *     `finalBalance >= repayAmount + minProfitWei` check is unchanged and still the real
 *     profit guard.
 *
 * v3 (2026-08-12, Phase 7 le-base decoupling):
 *   - Removed Kairos Express Lane support (_payKairos(), KAIROS_PAYMENT,
 *     kairosMinBidWei, setKairosBid) — no equivalent exists on Base; was already a
 *     no-op here (kairosMinBidWei never set), still dead weight. kairosEthReserve
 *     renamed to ethSweepReserve (mechanism kept, Kairos framing dropped).
 *   - Fixed profitTokenList, which was still hardcoded to Arbitrum token addresses
 *     post-fork (this contract has no Camelot/Algebra code — that was Aave-path-only,
 *     in FlashLiquidator.sol).
 *
 * v2 changes (2026-05-21, BUG-C8):
 *   - liquidateCompound: added `minCollateral` param → buyCollateral slippage guard
 *   - liquidateCompoundMulti: added `minCollaterals[]` param → per-asset slippage guard
 *   Old `minAmount=1` made us a free probe for competitors that absorbed first
 *   (we'd waste the full flash fee and revert on profit guard).
 *
 * Addresses (Base mainnet, verified):
 *   Aave v3 Pool:    0xA238Dd80C259a72e81d7e4664a9801593F98d1c5
 *   Uniswap Router2: (see config.py / deploy_protocol.js — confirmed Base address)
 *   Morpho Blue:     constructor param (Base core 0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb)
 *   Aerodrome Router: constructor param (SlipStream SwapRouter
 *                     0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5, factory() verified to be
 *                     0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A on-chain 2026-08-14)
 */

// ── Interfaces ────────────────────────────────────────────────────────────────

interface IERC20 {
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

interface IAavePool {
    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes   calldata params,
        uint16  referralCode
    ) external;
}

// ── Compound v3 Comet ─────────────────────────────────────────────────────────

interface IComet {
    function absorb(address absorber, address[] calldata accounts) external;
    function buyCollateral(address asset, uint256 minAmount, uint256 baseAmount, address recipient) external;
}

// ── Euler v2 EVault ───────────────────────────────────────────────────────────

interface IEVault {
    function checkLiquidation(
        address liquidator,
        address violator,
        address collateral
    ) external view returns (uint256 maxRepay, uint256 maxYield);

    function liquidate(
        address violator,
        address collateral,
        uint256 repayAssets,
        uint256 minYieldBalance
    ) external;

    function redeem(
        uint256 amount,
        address receiver,
        address owner
    ) external returns (uint256 assets);

    function balanceOf(address account) external view returns (uint256);
}

// ── Morpho Blue ───────────────────────────────────────────────────────────────

interface IMorpho {
    struct MarketParams {
        address loanToken;
        address collateralToken;
        address oracle;
        address irm;
        uint256 lltv;
    }

    // seizedAssets > 0 → specify collateral to seize; repaidShares must be 0.
    // Morpho pulls repaidAssets debt tokens from msg.sender; sends seizedAssets collateral to msg.sender.
    function liquidate(
        MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes   calldata data
    ) external returns (uint256 seizedAssetsOut, uint256 repaidAssets);
}

// ── Uniswap V3 SwapRouter02 ───────────────────────────────────────────────────

interface ISwapRouter {
    struct ExactInputParams {
        bytes   path;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
    }
    function exactInput(ExactInputParams calldata params) external returns (uint256 amountOut);
}

// ── Aerodrome SlipStream SwapRouter (Uniswap V3 fork, Base) ───────────────────
// SlipStream keeps the Uniswap V3 callback interface but identifies pools by int24
// tickSpacing, not uint24 fee, and its ExactInputSingleParams carries `deadline` (unlike
// SwapRouter02 above, which dropped it). Field order verified against
// github.com/aerodrome-finance/slipstream contracts/periphery/interfaces/ISwapRouter.sol
// and byte-identical to the interface already live in FlashLiquidator.sol (the Aave-side
// liquidateAerodrome path, Phase 7) — do NOT reuse ISwapRouter's struct here, the two
// layouts are not calldata-compatible.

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

// ── Main contract ─────────────────────────────────────────────────────────────

contract FlashLiquidatorProtocol {

    IAavePool   public immutable POOL;
    ISwapRouter public immutable SWAP_ROUTER;
    address     public immutable owner;

    // Morpho Blue core — set from constructor (immutable). The canonical mainnet
    // CREATE2 address 0xBBBB…FFCb has code_len=0 on Arbitrum; the real Arbitrum core
    // is 0x6c247b1F6182318877311737BaC0844bAa518F5e. Passing it in avoids hardcoding a
    // chain-specific address in source (SR-C, 2026-07-20).
    IMorpho public immutable MORPHO;

    // v4: Aerodrome SlipStream SwapRouter — the deep venue for Base collateral (see header).
    IAerodromeSwapRouter public immutable AERODROME_ROUTER;

    mapping(address => bool) public operators;

    // ETH kept on contract after auto-sweep. v3: renamed from kairosEthReserve — the
    // reserve mechanism itself is unrelated to Kairos, only the framing was.
    uint256 public ethSweepReserve = 0.01 ether;

    address[] public profitTokenList;

    // ── OP codes ──────────────────────────────────────────────────────────────
    uint8 constant OP_COMPOUND_LIQ   = 6;
    uint8 constant OP_EULER_LIQ      = 7;
    uint8 constant OP_MORPHO_LIQ     = 8;
    uint8 constant OP_DOLOMITE_LIQ   = 9;
    uint8 constant OP_SILO_LIQ       = 10;
    uint8 constant OP_MORPHO_AERO_LIQ = 11;
    uint8 constant OP_COMPOUND_MULTI = 13;

    // ── Events ────────────────────────────────────────────────────────────────

    event CompoundLiquidationExecuted(
        address indexed comet,
        address indexed borrower,
        address indexed collateralAsset,
        uint256 baseAmountUsed,
        uint256 collateralReceived,
        uint256 repayAmount,
        uint256 profit
    );

    event CompoundMultiLiquidationExecuted(
        address indexed comet,
        address indexed borrower,
        uint256 profit
    );

    event EulerLiquidationExecuted(
        address indexed violator,
        address indexed liabilityVault,
        address indexed collateralVault,
        address liabilityAsset,
        address collateralAsset,
        uint256 repaidAssets,
        uint256 collateralReceived,
        uint256 repayAmount,
        uint256 profit
    );

    event MorphoLiquidationExecuted(
        address indexed borrower,
        address indexed collateralToken,
        address indexed debtToken,
        uint256 repaidAssets,
        uint256 collateralReceived,
        uint256 profit
    );

    // ── Constructor ───────────────────────────────────────────────────────────

    constructor(address pool, address swapRouter, address morpho, address aerodromeRouter) {
        POOL             = IAavePool(pool);
        SWAP_ROUTER      = ISwapRouter(swapRouter);
        MORPHO           = IMorpho(morpho);
        AERODROME_ROUTER = IAerodromeSwapRouter(aerodromeRouter);
        owner            = msg.sender;
        operators[msg.sender] = true;

        // Base debt/profit tokens (config.py DEBT_TOKENS, verified Phase 5 §5.6) + USDT
        // (real Base token, appears as Morpho loan asset — see config.py STABLECOINS comment).
        profitTokenList.push(0x4200000000000000000000000000000000000006); // WETH
        profitTokenList.push(0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913); // USDC
        profitTokenList.push(0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf); // cbBTC
        profitTokenList.push(0x6Bb7a212910682DCFdbd5BCBb3e28FB4E8da10Ee); // GHO
        profitTokenList.push(0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42); // EURC
        profitTokenList.push(0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2); // USDT
    }

    // ── Modifiers ─────────────────────────────────────────────────────────────

    modifier onlyOwner() {
        require(msg.sender == owner, "FLP: not owner");
        _;
    }

    modifier onlyOperator() {
        require(operators[msg.sender], "FLP: not operator");
        _;
    }

    modifier onlyPool() {
        require(msg.sender == address(POOL), "FLP: caller not Aave Pool");
        _;
    }

    modifier checkDeadline(uint256 deadline) {
        require(deadline == 0 || block.timestamp <= deadline, "FLP: EXPIRED");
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

    function _sweepToken(address token) internal {
        uint256 bal = IERC20(token).balanceOf(address(this));
        if (bal > 0) IERC20(token).transfer(owner, bal);
    }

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

    /**
     * @notice Compound v3 (Comet) liquidation.
     * Flow: Aave FL(baseToken) → absorb(borrower) → buyCollateral → swap → repay FL
     */
    function liquidateCompound(
        address comet,
        address baseToken,
        address borrower,
        address collateralAsset,
        uint256 flashAmount,
        bytes   calldata swapPath,
        uint256 minProfitWei,
        uint256 deadline,
        uint256 minCollateral
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_COMPOUND_LIQ, comet, borrower, collateralAsset, swapPath, minProfitWei, minCollateral
        );
        POOL.flashLoanSimple(address(this), baseToken, flashAmount, params, 0);
        _autosweep(baseToken);
    }

    /**
     * @notice Compound v3 multi-collateral liquidation in a single TX.
     * BUG-C8 (v2): minCollaterals[i] = per-asset slippage guard for buyCollateral.
     */
    function liquidateCompoundMulti(
        address            comet,
        address            baseToken,
        address            borrower,
        address[] calldata collateralAssets,
        uint256[] calldata flashAmounts,
        bytes[]   calldata swapPaths,
        uint256            flashAmount,
        uint256            minProfitWei,
        uint256            deadline,
        uint256[] calldata minCollaterals
    ) external onlyOperator checkDeadline(deadline) {
        uint256 n = collateralAssets.length;
        require(n > 0 && n <= 5, "FLP: bad N (1..5)");
        require(flashAmounts.length == n, "FLP: amounts length");
        require(swapPaths.length == n,    "FLP: paths length");
        require(minCollaterals.length == n, "FLP: minColl length");

        bytes memory params = abi.encode(
            OP_COMPOUND_MULTI, comet, borrower, collateralAssets, flashAmounts, swapPaths, minProfitWei, minCollaterals
        );
        POOL.flashLoanSimple(address(this), baseToken, flashAmount, params, 0);
        _autosweep(baseToken);
    }

    /**
     * @notice Euler v2 (EVC) liquidation.
     * Flow: Aave FL(liabilityAsset) → EVault.liquidate → redeem shares → swap → repay FL
     */
    function liquidateEuler(
        address liabilityVault,
        address collateralVault,
        address liabilityAsset,
        address collateralAsset,
        address violator,
        uint256 repayAssets,
        bytes   calldata swapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_EULER_LIQ, liabilityVault, collateralVault, collateralAsset, violator, swapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), liabilityAsset, repayAssets, params, 0);
        _autosweep(liabilityAsset);
    }

    /**
     * @notice Morpho Blue liquidation.
     * Flow: Aave FL(debtAsset) → approve Morpho → morpho.liquidate → swap collateral → repay FL
     *
     * @param marketParams  Morpho market: (loanToken, collateralToken, oracle, irm, lltv)
     * @param borrower      Under-collateralized Morpho borrower
     * @param seizedAssets  Amount of collateral to seize (repaidShares must be 0 in this mode)
     * @param debtAsset     Loan token (= flash loan asset, must equal marketParams.loanToken)
     * @param flashAmount   Amount to borrow from Aave (>= repaidAssets that Morpho will pull)
     * @param swapPath      UniV3 path: collateralToken → debtAsset
     * @param minProfitWei  Minimum profit in debt token units
     */
    function liquidateMorpho(
        IMorpho.MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        address debtAsset,
        uint256 flashAmount,
        bytes   calldata swapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_MORPHO_LIQ, marketParams, borrower, seizedAssets, swapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debtAsset, flashAmount, params, 0);
        _autosweep(debtAsset);
    }

    /**
     * @notice v4: Morpho Blue liquidation whose collateral is sold on Aerodrome SlipStream.
     *
     * Flow: Aave FL(debtAsset) → approve Morpho → morpho.liquidate → seize collateral
     *       → AERODROME_ROUTER.exactInputSingle(collateral → aeroTokenOut, tickSpacing)
     *       → if tailSwapPath non-empty: UniV3.exactInput(aeroTokenOut → debtAsset)
     *       → repay FL
     *
     * One Aerodrome leg + an optional Uniswap tail covers every route that matters on
     * Base: the deep Aerodrome pools are collateral→WETH (LSTs, AAVE), collateral→cbBTC
     * (LBTC, tBTC) and cbBTC/WETH→USDC, and the mid→loan hop is a deep Uniswap pair.
     *
     * @param aeroTokenOut    Output of the Aerodrome leg (WETH / cbBTC / the loan token)
     * @param aeroTickSpacing SlipStream pool tick spacing for (collateralToken, aeroTokenOut)
     *                        — pools are keyed by tickSpacing, not by a fee tier
     *                        (config.AERODROME_LEGS, all verified via Factory.getPool)
     * @param tailSwapPath    UniV3 path aeroTokenOut → debtAsset; empty when the Aerodrome
     *                        leg already lands in the loan token
     */
    function liquidateMorphoAerodrome(
        IMorpho.MarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        address debtAsset,
        uint256 flashAmount,
        address aeroTokenOut,
        int24   aeroTickSpacing,
        bytes   calldata tailSwapPath,
        uint256 minProfitWei,
        uint256 deadline
    ) external onlyOperator checkDeadline(deadline) {
        bytes memory params = abi.encode(
            OP_MORPHO_AERO_LIQ, marketParams, borrower, seizedAssets,
            aeroTokenOut, aeroTickSpacing, tailSwapPath, minProfitWei
        );
        POOL.flashLoanSimple(address(this), debtAsset, flashAmount, params, 0);
        _autosweep(debtAsset);
    }

    // ── Aave flash loan callback ───────────────────────────────────────────────

    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes   calldata params
    ) external onlyPool returns (bool) {
        require(initiator == address(this), "FLP: invalid initiator");

        uint8 opType = abi.decode(params, (uint8));

        if (opType == OP_COMPOUND_LIQ) {
            return _executeCompoundLiquidation(asset, amount, premium, params);
        } else if (opType == OP_COMPOUND_MULTI) {
            return _executeCompoundMultiLiquidation(asset, amount, premium, params);
        } else if (opType == OP_EULER_LIQ) {
            return _executeEulerLiquidation(asset, amount, premium, params);
        } else if (opType == OP_MORPHO_LIQ) {
            return _executeMorphoLiquidation(asset, amount, premium, params);
        } else if (opType == OP_MORPHO_AERO_LIQ) {
            return _executeMorphoAerodromeLiquidation(asset, amount, premium, params);
        } else if (opType == OP_DOLOMITE_LIQ) {
            revert("FLP: Dolomite v2 pending");
        } else if (opType == OP_SILO_LIQ) {
            revert("FLP: Silo v2 pending");
        }

        revert("FLP: unknown opType");
    }

    // ── Internal handlers ─────────────────────────────────────────────────────

    function _executeCompoundLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address comet,
            address borrower,
            address collateralAsset,
            bytes memory swapPath,
            uint256 minProfitWei,
            uint256 minCollateral
        ) = abi.decode(params, (uint8, address, address, address, bytes, uint256, uint256));

        uint256 repayAmount = amount + premium;
        uint256 preColl = IERC20(collateralAsset).balanceOf(address(this));

        address[] memory accounts = new address[](1);
        accounts[0] = borrower;
        IComet(comet).absorb(address(this), accounts);

        IERC20(asset).approve(comet, amount);
        // BUG-C8 (v2): real slippage guard. minCollateral=0 from caller → permissive
        // (allows fallback). Recommended: 95% of expected collateral.
        IComet(comet).buyCollateral(collateralAsset, minCollateral, amount, address(this));
        IERC20(asset).approve(comet, 0);

        uint256 collBalance = IERC20(collateralAsset).balanceOf(address(this)) - preColl;
        require(collBalance > 0, "FLP: compound: no collateral received");

        IERC20(collateralAsset).approve(address(SWAP_ROUTER), collBalance);
        uint256 swapOut = SWAP_ROUTER.exactInput(
            ISwapRouter.ExactInputParams({
                path:             swapPath,
                recipient:        address(this),
                amountIn:         collBalance,
                amountOutMinimum: repayAmount + minProfitWei
            })
        );

        IERC20(asset).approve(address(POOL), repayAmount);

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FLP: compound: profit insufficient");

        emit CompoundLiquidationExecuted(comet, borrower, collateralAsset, amount, collBalance, repayAmount, swapOut > repayAmount ? swapOut - repayAmount : 0);
        return true;
    }

    function _executeCompoundMultiLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address comet,
            address borrower,
            address[] memory collateralAssets,
            uint256[] memory flashAmounts,
            bytes[]   memory swapPaths,
            uint256 minProfitWei,
            uint256[] memory minCollaterals
        ) = abi.decode(params, (uint8, address, address, address[], uint256[], bytes[], uint256, uint256[]));

        uint256 n = collateralAssets.length;
        uint256 repayAmount = amount + premium;

        address[] memory accounts = new address[](1);
        accounts[0] = borrower;
        IComet(comet).absorb(address(this), accounts);

        uint256 sumFlash;
        uint256 sumSwapOut;
        for (uint256 i = 0; i < n; i++) {
            address collAsset = collateralAssets[i];
            uint256 flashI    = flashAmounts[i];
            sumFlash += flashI;

            uint256 preBal = IERC20(collAsset).balanceOf(address(this));
            IERC20(asset).approve(comet, flashI);
            // BUG-C8 (v2): per-asset slippage guard. minCollaterals[i]=0 → permissive.
            IComet(comet).buyCollateral(collAsset, minCollaterals[i], flashI, address(this));
            IERC20(asset).approve(comet, 0);

            uint256 collDelta = IERC20(collAsset).balanceOf(address(this)) - preBal;
            require(collDelta > 0, "FLP: compound multi: no collateral received");

            IERC20(collAsset).approve(address(SWAP_ROUTER), collDelta);
            uint256 swapOutI = SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             swapPaths[i],
                    recipient:        address(this),
                    amountIn:         collDelta,
                    amountOutMinimum: 1
                })
            );
            sumSwapOut += swapOutI;
        }

        require(sumFlash == amount, "FLP: compound multi: sum(flashAmounts) mismatch");

        IERC20(asset).approve(address(POOL), repayAmount);
        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FLP: compound multi: profit insufficient");

        emit CompoundMultiLiquidationExecuted(comet, borrower, finalBalance > repayAmount ? finalBalance - repayAmount : 0);
        return true;
    }

    function _executeEulerLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            address liabilityVault,
            address collateralVault,
            address collateralAsset,
            address violator,
            bytes memory swapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, address, address, address, address, bytes, uint256));

        uint256 repayAmount = amount + premium;
        uint256 preShares = IEVault(collateralVault).balanceOf(address(this));

        (, uint256 maxYield) = IEVault(liabilityVault).checkLiquidation(
            address(this), violator, collateralVault
        );
        uint256 minYieldBalance = (maxYield * 95) / 100;

        IERC20(asset).approve(liabilityVault, amount);
        IEVault(liabilityVault).liquidate(violator, collateralVault, amount, minYieldBalance);
        IERC20(asset).approve(liabilityVault, 0);

        uint256 shares = IEVault(collateralVault).balanceOf(address(this)) - preShares;
        require(shares > 0, "FLP: euler: no collateral shares received");

        uint256 collReceived = IEVault(collateralVault).redeem(shares, address(this), address(this));
        require(collReceived > 0, "FLP: euler: redeem returned zero collateral");

        IERC20(collateralAsset).approve(address(SWAP_ROUTER), collReceived);
        uint256 swapOut = SWAP_ROUTER.exactInput(
            ISwapRouter.ExactInputParams({
                path:             swapPath,
                recipient:        address(this),
                amountIn:         collReceived,
                amountOutMinimum: repayAmount + minProfitWei
            })
        );

        IERC20(asset).approve(address(POOL), repayAmount);

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FLP: euler: profit insufficient");

        emit EulerLiquidationExecuted(violator, liabilityVault, collateralVault, asset, collateralAsset, amount, collReceived, repayAmount, swapOut > repayAmount ? swapOut - repayAmount : 0);
        return true;
    }

    function _executeMorphoLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            IMorpho.MarketParams memory marketParams,
            address borrower,
            uint256 seizedAssets,
            bytes memory swapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, IMorpho.MarketParams, address, uint256, bytes, uint256));

        uint256 repayAmount = amount + premium;

        // Approve Morpho to pull debt tokens; liquidate() will take exactly repaidAssets.
        IERC20(asset).approve(address(MORPHO), amount);
        uint256 preColl = IERC20(marketParams.collateralToken).balanceOf(address(this));
        (, uint256 repaidAssets) = MORPHO.liquidate(marketParams, borrower, seizedAssets, 0, "");
        IERC20(asset).approve(address(MORPHO), 0);

        uint256 collBalance = IERC20(marketParams.collateralToken).balanceOf(address(this)) - preColl;
        require(collBalance > 0, "FLP: morpho: no collateral received");

        IERC20(marketParams.collateralToken).approve(address(SWAP_ROUTER), collBalance);
        SWAP_ROUTER.exactInput(
            ISwapRouter.ExactInputParams({
                path:             swapPath,
                recipient:        address(this),
                amountIn:         collBalance,
                // v4: the swap only has to cover what Morpho actually took plus the flash
                // premium — the unspent flash (amount − repaidAssets) is still sitting on
                // this contract and is counted by the finalBalance check below. Charging
                // the swap for it (repayAmount = amount + premium) taxed every liquidation
                // by the full flash buffer (fixplan B2).
                amountOutMinimum: repaidAssets + premium + minProfitWei
            })
        );

        IERC20(asset).approve(address(POOL), repayAmount);

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FLP: morpho: profit insufficient");

        emit MorphoLiquidationExecuted(borrower, marketParams.collateralToken, asset, repaidAssets, collBalance, finalBalance - repayAmount);
        return true;
    }

    // v4 ── Morpho Blue liquidation, collateral sold on Aerodrome SlipStream ────

    function _executeMorphoAerodromeLiquidation(
        address asset,
        uint256 amount,
        uint256 premium,
        bytes calldata params
    ) internal returns (bool) {
        (
            ,
            IMorpho.MarketParams memory marketParams,
            address borrower,
            uint256 seizedAssets,
            address aeroTokenOut,
            int24   aeroTickSpacing,
            bytes memory tailSwapPath,
            uint256 minProfitWei
        ) = abi.decode(params, (uint8, IMorpho.MarketParams, address, uint256, address, int24, bytes, uint256));

        uint256 repayAmount = amount + premium;

        IERC20(asset).approve(address(MORPHO), amount);
        uint256 preColl = IERC20(marketParams.collateralToken).balanceOf(address(this));
        (, uint256 repaidAssets) = MORPHO.liquidate(marketParams, borrower, seizedAssets, 0, "");
        IERC20(asset).approve(address(MORPHO), 0);

        uint256 collBalance = IERC20(marketParams.collateralToken).balanceOf(address(this)) - preColl;
        require(collBalance > 0, "FLP: morpho-aero: no collateral received");

        // Leg 1 — Aerodrome SlipStream. When it already lands in the loan token the profit
        // guard binds here; otherwise the tail leg below carries it.
        IERC20(marketParams.collateralToken).approve(address(AERODROME_ROUTER), collBalance);
        uint256 midOut = AERODROME_ROUTER.exactInputSingle(
            IAerodromeSwapRouter.ExactInputSingleParams({
                tokenIn:           marketParams.collateralToken,
                tokenOut:          aeroTokenOut,
                tickSpacing:       aeroTickSpacing,
                recipient:         address(this),
                deadline:          block.timestamp,
                amountIn:          collBalance,
                amountOutMinimum:  tailSwapPath.length > 0 ? 1 : repaidAssets + premium + minProfitWei,
                sqrtPriceLimitX96: 0
            })
        );
        require(midOut > 0, "FLP: morpho-aero: zero out from Aerodrome");

        // Leg 2 — Uniswap V3 tail (aeroTokenOut → loan token), when the venues differ.
        if (tailSwapPath.length > 0) {
            IERC20(aeroTokenOut).approve(address(SWAP_ROUTER), midOut);
            SWAP_ROUTER.exactInput(
                ISwapRouter.ExactInputParams({
                    path:             tailSwapPath,
                    recipient:        address(this),
                    amountIn:         midOut,
                    amountOutMinimum: repaidAssets + premium + minProfitWei
                })
            );
        }

        IERC20(asset).approve(address(POOL), repayAmount);

        uint256 finalBalance = IERC20(asset).balanceOf(address(this));
        require(finalBalance >= repayAmount + minProfitWei, "FLP: morpho-aero: profit insufficient");

        emit MorphoLiquidationExecuted(borrower, marketParams.collateralToken, asset, repaidAssets, collBalance, finalBalance - repayAmount);
        return true;
    }

    // ── Profit collection ─────────────────────────────────────────────────────

    // amount == 0 → withdraw entire balance
    function withdraw(address token, uint256 amount) external onlyOwner {
        uint256 bal = IERC20(token).balanceOf(address(this));
        uint256 toSend = (amount == 0 || amount > bal) ? bal : amount;
        require(toSend > 0, "FLP: zero balance");
        IERC20(token).transfer(owner, toSend);
    }

    // amount == 0 → withdraw entire ETH balance
    function withdrawETH(uint256 amount) external onlyOwner {
        uint256 bal = address(this).balance;
        uint256 toSend = (amount == 0 || amount > bal) ? bal : amount;
        require(toSend > 0, "FLP: zero ETH");
        (bool ok, ) = owner.call{value: toSend}("");
        require(ok, "FLP: ETH transfer failed");
    }

    receive() external payable {}
}
