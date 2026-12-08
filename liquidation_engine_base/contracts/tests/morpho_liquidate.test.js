/**
 * morpho_liquidate.test.js — Stage 20 Session 3 Hardhat fork tests.
 *
 * Tests FlashLiquidator.morphoLiquidate() on a live Arbitrum One fork.
 *
 * Usage (requires RPC_URL in .env):
 *   cd liquidation_engine_v2/contracts
 *   npx hardhat compile
 *   npx hardhat test tests/morpho_liquidate.test.js --network hardhat
 *
 * Test matrix:
 *   1. Contract deploys and exposes morphoLiquidate() ABI
 *   2. Only owner can call morphoLiquidate() — revert for non-owner
 *   3. morphoLiquidate() with invalid market reverts (not silently succeeds)
 *   4. Constants: POOL and SWAP_ROUTER match Arbitrum One addresses
 *   5. MorphoLiquidationExecuted event is defined in ABI
 */

const { expect } = require("chai");
const { ethers }  = require("hardhat");

// ── Arbitrum One mainnet addresses ──────────────────────────────────────────
const AAVE_V3_POOL    = "0x794a61358D6845594F94dc1DB02A252b5b4814aD";
const UNISWAP_ROUTER2 = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45";
const MORPHO_BLUE     = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb";
const WETH_ADDR       = "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1";
const USDC_ADDR       = "0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8";

// Dummy MarketParams (lltv, irm, oracle don't need to be real for revert tests)
const DUMMY_MARKET_PARAMS = {
  loanToken:       USDC_ADDR,
  collateralToken: WETH_ADDR,
  oracle:          "0x0000000000000000000000000000000000000001",
  irm:             "0x0000000000000000000000000000000000000002",
  lltv:            ethers.parseEther("0.86"),   // 86% as wad
};

// Dummy 43-byte Uniswap V3 single-hop path: WETH →[500]→ USDC.e
// packed encoding: tokenIn(20) + fee(3) + tokenOut(20)
function encodeSingleHopPath(tokenIn, fee, tokenOut) {
  const feeHex = fee.toString(16).padStart(6, "0");
  return ethers.concat([tokenIn, "0x" + feeHex, tokenOut]);
}

describe("FlashLiquidator — morphoLiquidate (fork)", function () {
  let contract, owner, stranger;

  // Deploy fresh FlashLiquidator before each test
  before(async function () {
    [owner, stranger] = await ethers.getSigners();
    const Factory = await ethers.getContractFactory("FlashLiquidator");
    contract = await Factory.deploy(AAVE_V3_POOL, UNISWAP_ROUTER2);
    await contract.waitForDeployment();
  });

  // ── 1. Deployment ──────────────────────────────────────────────────────────
  it("deploys successfully and morphoLiquidate() is exposed", async function () {
    const addr = await contract.getAddress();
    expect(addr).to.match(/^0x[0-9a-fA-F]{40}$/);
    expect(typeof contract.morphoLiquidate).to.equal("function");
  });

  // ── 2. POOL and SWAP_ROUTER constants ────────────────────────────────────
  it("POOL constant matches Aave v3 Pool on Arbitrum", async function () {
    const pool = await contract.POOL();
    expect(pool.toLowerCase()).to.equal(AAVE_V3_POOL.toLowerCase());
  });

  it("SWAP_ROUTER constant matches Uniswap SwapRouter02 on Arbitrum", async function () {
    const router = await contract.SWAP_ROUTER();
    expect(router.toLowerCase()).to.equal(UNISWAP_ROUTER2.toLowerCase());
  });

  // ── 3. Owner access control ───────────────────────────────────────────────
  it("non-owner cannot call morphoLiquidate()", async function () {
    const swapPath = encodeSingleHopPath(WETH_ADDR, 500, USDC_ADDR);

    // Stranger attempts to call — must revert
    await expect(
      contract.connect(stranger).morphoLiquidate(
        MORPHO_BLUE,
        DUMMY_MARKET_PARAMS,
        await stranger.getAddress(),   // borrower (dummy)
        ethers.parseEther("1"),        // seizedAssets
        ethers.parseUnits("2000", 6),  // flashAmount (USDC 6 dec)
        swapPath,
        0,                             // minProfitWei
      )
    ).to.be.reverted;   // Ownable: not owner
  });

  it("owner call with zero seizedAssets reverts (flash loan cannot be zero)", async function () {
    const swapPath = encodeSingleHopPath(WETH_ADDR, 500, USDC_ADDR);

    // seizedAssets=0 → repaid=0 → flash=0 → Aave flash loan with 0 should revert
    await expect(
      contract.connect(owner).morphoLiquidate(
        MORPHO_BLUE,
        DUMMY_MARKET_PARAMS,
        await owner.getAddress(),
        0,                              // seizedAssets = 0
        0,                              // flashAmount  = 0
        swapPath,
        0,
      )
    ).to.be.reverted;
  });

  // ── 4. MorphoLiquidationExecuted event exists in ABI ─────────────────────
  it("MorphoLiquidationExecuted event is defined in contract interface", async function () {
    // Verify the event fragment exists
    const eventFrag = contract.interface.getEvent("MorphoLiquidationExecuted");
    expect(eventFrag).to.not.be.null;
    expect(eventFrag.name).to.equal("MorphoLiquidationExecuted");
    // Check indexed fields
    const indexedInputs = eventFrag.inputs.filter(i => i.indexed);
    expect(indexedInputs.length).to.equal(3);   // borrower, collateralToken, loanToken
  });

  // ── 5. Existing liquidate() still works (regression) ─────────────────────
  it("legacy liquidate() function still exists in ABI", async function () {
    expect(typeof contract.liquidate).to.equal("function");
  });
});
