/**
 * deploy_protocol_morpho.js — Deploy FlashLiquidatorProtocol (Compound/Euler/Morpho) to
 * Base mainnet, with a LIVE Morpho core.
 *
 * v4 (2026-08-14, fixplan B3в): the contract now takes a FOURTH constructor arg, the
 * Aerodrome SlipStream router (OP=11 sells the seized collateral there). A v3 contract
 * cannot be upgraded into this — OP=11 and the router immutable only exist in a fresh
 * deploy, which is why closing B3в meant redeploying.
 *
 * Phase 7 (2026-08-12, le-base decoupling) fixes to this script (was carried over
 * unmodified from the Arbitrum v3 fork, never adapted for Base):
 *   - AAVE_V3_POOL / UNISWAP_ROUTER2: were still Arbitrum addresses.
 *   - MORPHO_CORE: was still the Arbitrum core (0x6c247b1F…). On Base the Morpho Blue
 *     canonical CREATE2 address IS live (config.MORPHO_BLUE_ADDRESS, verified live
 *     2026-08-04) — the Arbitrum/Base situation is the OPPOSITE of each other (on
 *     Arbitrum the canonical address has code_len=0 and a redeploy at a different
 *     address is the real core; on Base the canonical address is itself the real core).
 *   - OHIO_WALLET / MORPHO_OPERATORS: were literally the Arbitrum v3 server wallet and
 *     dedicated Morpho operator addresses — deploying as-is would have granted those
 *     Arbitrum wallets operator rights on the Base contract. Operator addresses are now
 *     derived from the same MORPHO_OPERATOR_KEY_1..4 private-key env vars config.py's
 *     PROTOCOL_OPERATOR_KEYS["morpho"] already reads, via Wallet(pk).address.
 *   - Removed setKairosBid call — no Kairos Express Lane equivalent exists on Base
 *     (see FlashLiquidatorProtocol.sol v3 changelog).
 *   - Fixed `cd liquidation_engine_v3/contracts` / `network === "arbitrum"` / Arbiscan
 *     leftovers from the fork.
 *
 * Compound + Euler + Morpho all live on this one contract on Base (le-base does not
 * carry over v3's Arbitrum split between a separate Compound-only deployment and this
 * Morpho-core redeploy — that split was itself a v3-specific historical artifact, SR-C).
 *
 * Usage:
 *   cd liquidation_engine_base/contracts
 *   npx hardhat compile
 *   npx hardhat run scripts/deploy_protocol_morpho.js --network base
 *
 * After deploy:
 *   1. Set MORPHO_CONTRACT_ADDRESS=<new> in .env (local + server) — also read as
 *      PROTOCOL_CONTRACT_ADDRESS fallback for "compound"/"euler" (config.py:211).
 */

const hre = require("hardhat");

// Base mainnet addresses (verified on-chain 2026-08-12 / config.py, see header note above)
const AAVE_V3_POOL    = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5";
const UNISWAP_ROUTER2 = "0x2626664c2603336E57B271c5C0b26F421741e481"; // SwapRouter02, factory() confirmed
const MORPHO_CORE     = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"; // Base core, live (config.MORPHO_BLUE_ADDRESS)
// v4 (fixplan B3в, 2026-08-14): Aerodrome SlipStream SwapRouter — the venue that actually
// holds Base's depth for LST/BTC-wrapper collateral. factory() verified on-chain the same
// day to return 0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A, the factory every pool in
// config.AERODROME_LEGS was resolved through (a mismatch = every Aerodrome fire reverts).
const AERODROME_ROUTER = "0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5";

// Dedicated Morpho operator wallets — derived from private keys, never hardcoded addresses.
// Matches config.py's PROTOCOL_OPERATOR_KEYS["morpho"] pattern exactly.
function loadMorphoOperatorAddresses() {
  const addrs = [];
  for (const envVar of ["MORPHO_OPERATOR_KEY_1", "MORPHO_OPERATOR_KEY_2", "MORPHO_OPERATOR_KEY_3", "MORPHO_OPERATOR_KEY_4"]) {
    const pk = process.env[envVar];
    if (pk) addrs.push(new hre.ethers.Wallet(pk).address);
  }
  return addrs;
}

async function main() {
  const [deployer] = await hre.ethers.getSigners();
  const network    = hre.network.name;

  console.log(`\n=== FlashLiquidatorProtocol v3 (Base, Morpho core) Deploy ===`);
  console.log(`Network:  ${network}`);
  console.log(`Deployer: ${deployer.address}`);

  const balanceWei = await hre.ethers.provider.getBalance(deployer.address);
  console.log(`Balance:  ${hre.ethers.formatEther(balanceWei)} ETH`);

  // §7-R P2-4 (2026-08-12): fail-fast BEFORE spending gas if no Morpho operator keys
  // are configured — same issue as deploy.js. Without this, the script would silently
  // deploy a Morpho contract where only the deployer is an operator, and
  // workers/morpho_gate.py's multi-operator fire path would hit "FL: not operator"
  // reverts only after the deploy tx already landed.
  const operators = loadMorphoOperatorAddresses();
  if (operators.length === 0 && process.env.ALLOW_NO_OPERATORS !== "true") {
    console.error(
      "\nERROR: no MORPHO_OPERATOR_KEY_1..4 found in env — deploying now would leave " +
      "only the deployer as operator, silently breaking multi-operator broadcast. If a " +
      "single-operator deploy is intentional, set ALLOW_NO_OPERATORS=true and re-run."
    );
    process.exit(1);
  }

  console.log(`\nDeploying with:`);
  console.log(`  Aave v3 Pool:     ${AAVE_V3_POOL}`);
  console.log(`  Uniswap Router2:  ${UNISWAP_ROUTER2}`);
  console.log(`  Morpho core:      ${MORPHO_CORE}`);
  console.log(`  Aerodrome Router: ${AERODROME_ROUTER}`);

  const Factory = await hre.ethers.getContractFactory(
    "src/FlashLiquidatorProtocol.sol:FlashLiquidatorProtocol"
  );
  const contract = await Factory.deploy(AAVE_V3_POOL, UNISWAP_ROUTER2, MORPHO_CORE, AERODROME_ROUTER);

  console.log("\nWaiting for deployment transaction...");
  await contract.waitForDeployment();

  const contractAddress = await contract.getAddress();
  console.log(`\nFlashLiquidatorProtocol (Morpho) deployed!`);
  console.log(`   Address: ${contractAddress}`);
  if (network === "base") {
    console.log(`   Basescan: https://basescan.org/address/${contractAddress}`);
  }

  // Verify the venue immutables — a wrong one is unfixable after deploy (immutable) and
  // shows up only as a revert on a live fire.
  const morphoOnChain = await contract.MORPHO();
  const aeroOnChain   = await contract.AERODROME_ROUTER();
  const morphoOk = morphoOnChain.toLowerCase() === MORPHO_CORE.toLowerCase();
  const aeroOk   = aeroOnChain.toLowerCase() === AERODROME_ROUTER.toLowerCase();
  console.log(`\nMORPHO() on-chain:           ${morphoOnChain}  → ${morphoOk ? "OK" : "MISMATCH"}`);
  console.log(`AERODROME_ROUTER() on-chain: ${aeroOnChain}  → ${aeroOk ? "OK" : "MISMATCH"}`);
  if (!morphoOk || !aeroOk) {
    console.error("\nERROR: venue immutable mismatch — aborting operator setup.");
    process.exit(1);
  }

  // Add Morpho operators derived from MORPHO_OPERATOR_KEY_1..4 (deployer is already
  // operator via constructor; `operators` computed above, before deploy, so the
  // fail-fast check runs before gas is spent).
  console.log(`\nAdding ${operators.length} Morpho operators (from MORPHO_OPERATOR_KEY_1..4)...`);
  for (const op of operators) {
    const already = await contract.operators(op);
    if (!already) {
      const tx = await contract.addOperator(op);
      await tx.wait();
      console.log(`   addOperator(${op}): ${tx.hash}`);
    } else {
      console.log(`   ${op}: already operator`);
    }
  }

  // Verify operators
  console.log(`\nOperator check:`);
  console.log(`   Deployer (${deployer.address}): ${await contract.operators(deployer.address)}`);
  for (const op of operators) {
    console.log(`   ${op}: ${await contract.operators(op)}`);
  }

  console.log(`\n─── Set in .env (local + server) ───`);
  console.log(`MORPHO_CONTRACT_ADDRESS=${contractAddress}`);
  console.log(`─────────────────────────────────────\n`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
