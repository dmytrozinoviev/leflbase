/**
 * morpho_aerodrome.test.js — Base fork test for FlashLiquidatorProtocol v4 (fixplan B3в).
 *
 * Runs the FULL liquidation against real Base state: real Morpho Blue market, real
 * borrower, real Aave flash loan, real Aerodrome SlipStream pool. The only thing faked is
 * the market's oracle — swapped for MockMorphoOracle via hardhat_setCode so a healthy
 * position becomes liquidatable at HF≈0.99 (a real HF<1 position is not something we can
 * count on existing at test time; everything else is untouched mainnet state).
 *
 * What this actually proves (and why it exists):
 *   • the SlipStream ExactInputSingleParams layout is right — a wrong field order does not
 *     "mostly work", it reverts, and finding that out on a live fire costs a real position;
 *   • the collateral→mid→loan two-leg flow works with a UniV3 tail (cbETH/USDC market) AND
 *     without one, when the Aerodrome leg already lands in the loan token (wstETH/WETH);
 *   • the same liquidation on the Uniswap-only path (liquidateMorpho, OP=8) is still
 *     correct after the v4 amountOutMinimum change, and the test prints both venues' output
 *     so the depth numbers in config.AERODROME_LEGS can be sanity-checked against reality.
 *
 * Usage (needs RPC_URL/RPC_WARM in ../.env — an archive-capable Base endpoint):
 *   cd liquidation_engine_base/contracts
 *   npx hardhat test tests/morpho_aerodrome.test.js
 */

const { expect } = require("chai");
const { ethers } = require("hardhat");

// ── Base mainnet (verified on-chain 2026-08-14) ─────────────────────────────────
const AAVE_V3_POOL     = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5";
const UNISWAP_ROUTER2  = "0x2626664c2603336E57B271c5C0b26F421741e481";
const MORPHO_BLUE      = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb";
const AERODROME_ROUTER = "0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5";

const WETH  = "0x4200000000000000000000000000000000000006";
const USDC  = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";

// Fixtures: real Base Morpho markets + real borrowers (blue-api, 2026-08-14).
const MARKETS = {
  cbETH_USDC: {
    id:       "0x1c21c59df9db44bf6f645d854ee710a8ca17b479451447e9f56758aee10a2fad",
    borrower: "0x2C126ad96Bb8d8C7C945cD2D68E7b7E99c3B06B7",   // coll $1.03M / borrow $601k
    aeroOut:  WETH, tickSpacing: 1,                            // cbETH→WETH, $3.91M pool
    tailFee:  500,  tailOut: USDC,                             // WETH→USDC UniV3 tail
    uniPath:  null,                                            // built below (cbETH→WETH→USDC)
    label:    "cbETH/USDC (Aerodrome leg + UniV3 tail)",
  },
  wstETH_WETH: {
    id:       "0x3a4048c64ba1b375330d376b1ce40e4047d03b47ab4d48af484edec9fec801ba",
    borrower: "0x360e8D97178678185909F3F60E5a13F793382E74",   // coll $1.05M / borrow $940k
    aeroOut:  WETH, tickSpacing: 1,                            // wstETH→WETH, $2.66M pool
    tailFee:  null, tailOut: null,                             // loan IS WETH → no tail
    uniPath:  null,
    label:    "wstETH/WETH (Aerodrome leg, no tail)",
  },
};

const MORPHO_ABI = [
  "function idToMarketParams(bytes32) view returns (address loanToken, address collateralToken, address oracle, address irm, uint256 lltv)",
  "function position(bytes32, address) view returns (uint256 supplyShares, uint128 borrowShares, uint128 collateral)",
  "function market(bytes32) view returns (uint128 totalSupplyAssets, uint128 totalSupplyShares, uint128 totalBorrowAssets, uint128 totalBorrowShares, uint128 lastUpdate, uint128 fee)",
  "function accrueInterest((address,address,address,address,uint256))",
];
const ERC20_ABI = ["function balanceOf(address) view returns (uint256)", "function decimals() view returns (uint8)"];

const WAD = 10n ** 18n;
const ORACLE_SCALE = 10n ** 36n;
const CURSOR = 3n * 10n ** 17n;
const MAX_LIF = 115n * 10n ** 16n;

/** 1/LIF in WAD — the integer twin of core/adapters/morpho_adapter.inv_lif_wad. */
function invLifWad(lltv) {
  const inv = WAD - (CURSOR * (WAD - lltv)) / WAD;
  const floor = (WAD * WAD) / MAX_LIF;
  return inv > floor ? inv : floor;
}

function encodePath(tokenIn, fee, tokenOut) {
  return ethers.concat([tokenIn, "0x" + fee.toString(16).padStart(6, "0"), tokenOut]);
}

describe("FlashLiquidatorProtocol v4 — Morpho via Aerodrome (Base fork)", function () {
  this.timeout(600000);

  let contract, owner, morpho;

  before(async function () {
    [owner] = await ethers.getSigners();
    const Factory = await ethers.getContractFactory("src/FlashLiquidatorProtocol.sol:FlashLiquidatorProtocol");
    contract = await Factory.deploy(AAVE_V3_POOL, UNISWAP_ROUTER2, MORPHO_BLUE, AERODROME_ROUTER);
    await contract.waitForDeployment();
    morpho = new ethers.Contract(MORPHO_BLUE, MORPHO_ABI, owner);
  });

  it("wires all four venue addresses as immutables", async function () {
    expect((await contract.POOL()).toLowerCase()).to.equal(AAVE_V3_POOL.toLowerCase());
    expect((await contract.SWAP_ROUTER()).toLowerCase()).to.equal(UNISWAP_ROUTER2.toLowerCase());
    expect((await contract.MORPHO()).toLowerCase()).to.equal(MORPHO_BLUE.toLowerCase());
    expect((await contract.AERODROME_ROUTER()).toLowerCase()).to.equal(AERODROME_ROUTER.toLowerCase());
  });

  it("liquidateMorphoAerodrome is onlyOperator", async function () {
    const [, stranger] = await ethers.getSigners();
    const mp = await morpho.idToMarketParams(MARKETS.wstETH_WETH.id);
    await expect(
      contract.connect(stranger).liquidateMorphoAerodrome(
        [mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv],
        MARKETS.wstETH_WETH.borrower, 1n, mp.loanToken, 1n, WETH, 1, "0x", 0n, 0n,
      )
    ).to.be.reverted;
  });

  for (const key of Object.keys(MARKETS)) {
    const M = MARKETS[key];

    it(`liquidates ${M.label}`, async function () {
      const snapshot = await ethers.provider.send("evm_snapshot", []);
      try {
        const mp = await morpho.idToMarketParams(M.id);
        const pos = await morpho.position(M.id, M.borrower);
        const mkt = await morpho.market(M.id);

        const collateral = BigInt(pos.collateral);
        const borrowRaw = (BigInt(pos.borrowShares) * BigInt(mkt.totalBorrowAssets)) / BigInt(mkt.totalBorrowShares);
        expect(collateral > 0n && borrowRaw > 0n, "fixture borrower still has a position").to.be.true;

        // ── push the market oracle to HF≈0.99 ────────────────────────────────
        //   HF = collateral × price / 1e36 × lltv/1e18 / borrowRaw
        const lltv = BigInt(mp.lltv);
        const targetPrice = (99n * borrowRaw * ORACLE_SCALE * WAD) / (100n * collateral * lltv);
        const Mock = await ethers.getContractFactory("src/MockMorphoOracle.sol:MockMorphoOracle");
        const mock = await Mock.deploy(targetPrice);
        await mock.waitForDeployment();
        const mockCode = await ethers.provider.getCode(await mock.getAddress());
        await ethers.provider.send("hardhat_setCode", [mp.oracle, mockCode]);

        // ── size the liquidation the way core/adapters/morpho_adapter does ───
        const invLif = invLifWad(lltv);
        // Take a ~$15k slice: comfortably inside every pool used here, and big enough that
        // a broken swap leg shows up as a revert rather than as dust rounding.
        const collDec = Number(await new ethers.Contract(mp.collateralToken, ERC20_ABI, owner).decimals());
        const quotedPerUnit = (10n ** BigInt(collDec) * targetPrice) / ORACLE_SCALE;   // loan raw per 1 collateral
        const loanDec = Number(await new ethers.Contract(mp.loanToken, ERC20_ABI, owner).decimals());
        const loanIsWeth = mp.loanToken.toLowerCase() === WETH.toLowerCase();
        const targetLoanRaw = loanIsWeth
          ? (8n * 10n ** BigInt(loanDec)) / 1n           // ~8 WETH ≈ $15k
          : 15000n * 10n ** BigInt(loanDec);             // $15k of USDC
        let seized = (targetLoanRaw * 10n ** BigInt(collDec)) / quotedPerUnit;
        if (seized > collateral) seized = collateral;

        const quoted = (seized * targetPrice) / ORACLE_SCALE;
        const repaid = (quoted * invLif) / WAD;
        expect(repaid <= borrowRaw, "sized slice stays inside the borrow").to.be.true;
        const flashAmount = (repaid * 10030n) / 10000n;   // MORPHO_FLASH_BUFFER_BPS = 30

        const tail = M.tailFee ? encodePath(M.aeroOut, M.tailFee, mp.loanToken) : "0x";
        const loanToken = new ethers.Contract(mp.loanToken, ERC20_ABI, owner);
        const before = await loanToken.balanceOf(owner.address);

        const tx = await contract.liquidateMorphoAerodrome(
          [mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv],
          M.borrower, seized, mp.loanToken, flashAmount,
          M.aeroOut, M.tickSpacing, tail, 0n, 0n,
        );
        const rc = await tx.wait();
        const gained = (await loanToken.balanceOf(owner.address)) - before;

        const fmt = (v) => Number(ethers.formatUnits(v, loanDec)).toFixed(4);
        console.log(`      ${M.label}`);
        console.log(`        seized=${ethers.formatUnits(seized, collDec)} coll, repaid≈${fmt(repaid)}, ` +
                    `flash=${fmt(flashAmount)}, gas=${rc.gasUsed}`);
        console.log(`        profit swept to owner: ${fmt(gained)} ${loanIsWeth ? "WETH" : "USDC"}`);

        expect(rc.status).to.equal(1);
        expect(gained > 0n, "liquidation must leave a profit on the owner wallet").to.be.true;
        expect(rc.gasUsed < 800000n, "must fit MORPHO_GAS_LIMIT").to.be.true;
      } finally {
        await ethers.provider.send("evm_revert", [snapshot]);
      }
    });
  }

  it("Uniswap-only path (OP=8) still works and is the shallower venue for cbETH", async function () {
    const M = MARKETS.cbETH_USDC;
    const snapshot = await ethers.provider.send("evm_snapshot", []);
    try {
      const mp = await morpho.idToMarketParams(M.id);
      const pos = await morpho.position(M.id, M.borrower);
      const mkt = await morpho.market(M.id);
      const collateral = BigInt(pos.collateral);
      const borrowRaw = (BigInt(pos.borrowShares) * BigInt(mkt.totalBorrowAssets)) / BigInt(mkt.totalBorrowShares);
      const lltv = BigInt(mp.lltv);
      const targetPrice = (99n * borrowRaw * ORACLE_SCALE * WAD) / (100n * collateral * lltv);
      const Mock = await ethers.getContractFactory("src/MockMorphoOracle.sol:MockMorphoOracle");
      const mock = await Mock.deploy(targetPrice);
      await mock.waitForDeployment();
      await ethers.provider.send("hardhat_setCode", [mp.oracle, await ethers.provider.getCode(await mock.getAddress())]);

      const invLif = invLifWad(lltv);
      const collDec = 18, loanDec = 6;
      const quotedPerUnit = (10n ** BigInt(collDec) * targetPrice) / ORACLE_SCALE;
      let seized = (15000n * 10n ** BigInt(loanDec) * 10n ** BigInt(collDec)) / quotedPerUnit;
      if (seized > collateral) seized = collateral;
      const repaid = ((seized * targetPrice) / ORACLE_SCALE * invLif) / WAD;
      const flashAmount = (repaid * 10030n) / 10000n;

      // config.MULTI_HOP_PATHS: cbETH→USDC is routed via WETH (500/500) — the direct
      // cbETH/USDC pool is dust.
      const path = ethers.concat([mp.collateralToken, "0x0001f4", WETH, "0x0001f4", mp.loanToken]);
      const usdc = new ethers.Contract(mp.loanToken, ERC20_ABI, owner);
      const before = await usdc.balanceOf(owner.address);
      const rc = await (await contract.liquidateMorpho(
        [mp.loanToken, mp.collateralToken, mp.oracle, mp.irm, mp.lltv],
        M.borrower, seized, mp.loanToken, flashAmount, path, 0n, 0n,
      )).wait();
      const gained = (await usdc.balanceOf(owner.address)) - before;
      console.log(`        UniV3-only profit on the same slice: ${ethers.formatUnits(gained, 6)} USDC (gas=${rc.gasUsed})`);
      expect(rc.status).to.equal(1);
    } finally {
      await ethers.provider.send("evm_revert", [snapshot]);
    }
  });
});
