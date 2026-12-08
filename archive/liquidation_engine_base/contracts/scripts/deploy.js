/**
 * deploy.js — Deploy FlashLiquidator v21 to Base mainnet
 *
 * v21 (2026-08-12, Phase 7 le-base decoupling):
 *   - Removed bool payKairos from all entry functions + setKairosBid/_payKairos/
 *     KAIROS_PAYMENT — no Kairos Express Lane equivalent exists on Base.
 *   - Replaced Camelot (Algebra DEX, never deployed on Base) with Aerodrome SlipStream
 *     as the second swap venue for LST collateral (OP_AERODROME_LIQ / _ATOKEN / split).
 *   - Fixed this script itself: constructor addresses, OHIO_WALLET/OPERATORS (were
 *     literally the Arbitrum v3 server wallet + operator addresses — deploying as-is
 *     would have granted the v3 wallet operator rights on the Base contract), and the
 *     `cd liquidation_engine_v2/contracts` / `network === "arbitrum"` leftovers from
 *     the fork. Operator addresses are now derived from the same OPERATOR_KEY_1..4
 *     private-key env vars config.py already uses (via Wallet(pk).address), not
 *     hardcoded — so this script can never again hold a stale cross-chain address.
 *
 * v20 (2026-06-25, Arbitrum): payKairos flag added — superseded by this rewrite.
 * v19 (2026-05-23, Arbitrum): liquidateManyBalancer, weETH/tBTC profitTokenList.
 * v18 (2026-05-20, Arbitrum): checkDeadline, aToken fallback, Camelot/Fluid split routing.
 * (Full pre-Base history: see liquidation_engine_v3/contracts/scripts/deploy.js.)
 *
 * Usage:
 *   cd liquidation_engine_base/contracts
 *   npx hardhat compile
 *   npx hardhat run scripts/deploy.js --network base
 *
 * Deployer (from PRIVATE_KEY in .env, via hardhat.config.js) becomes owner + operator
 * automatically via constructor. Additional operators are added from
 * OPERATOR_KEY_1..4 env vars (private keys — same source config.py's
 * PROTOCOL_OPERATOR_KEYS["aave"] reads), address derived via Wallet(pk).address.
 *
 * After deploy: update CONTRACT_ADDRESS in .env on the server.
 */

const hre = require("hardhat");

// Base mainnet addresses (verified on-chain 2026-08-12, see docs/RPC_MAP_BASE.md /
// docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §5 finding 5 for method)
const AAVE_V3_POOL              = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5";
const UNISWAP_ROUTER2           = "0x2626664c2603336E57B271c5C0b26F421741e481"; // SwapRouter02, factory() confirmed
const AERODROME_SLIPSTREAM_ROUTER = "0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5"; // paired factory 0x5e7BB104...
const BALANCER_VAULT            = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"; // same on all EVM chains

// Additional operator wallets — derived from private keys, never hardcoded addresses.
// Matches config.py's OPERATOR_KEYS pattern exactly (same env vars, same tolerance for gaps).
function loadOperatorAddresses() {
  const addrs = [];
  for (const envVar of ["OPERATOR_KEY_1", "OPERATOR_KEY_2", "OPERATOR_KEY_3", "OPERATOR_KEY_4"]) {
    const pk = process.env[envVar];
    if (pk) addrs.push(new hre.ethers.Wallet(pk).address);
  }
  return addrs;
}

async function main() {
  const [deployer] = await hre.ethers.getSigners();
  const network    = hre.network.name;

  console.log(`\n=== FlashLiquidator v21 Deploy (Base — Aerodrome SlipStream, no Kairos) ===`);
  console.log(`Network:  ${network}`);
  console.log(`Deployer: ${deployer.address}`);

  const balanceWei = await hre.ethers.provider.getBalance(deployer.address);
  const balanceEth = hre.ethers.formatEther(balanceWei);
  console.log(`Balance:  ${balanceEth} ETH`);

  if (parseFloat(balanceEth) < 0.0001 && network === "base") {
    console.error("\nERROR: Insufficient ETH for deployment (~0.0001 ETH needed on Base)");
    process.exit(1);
  }

  // §7-R P2-4 (2026-08-12): fail-fast BEFORE spending gas if no operator keys are
  // configured. loadOperatorAddresses() silently returning [] used to let this script
  // deploy a contract where only the deployer is an operator — the engine's
  // multi-operator broadcast lanes (workers/sniper_broadcast.py, cache/operator_pool.py)
  // would then hit "FL: not operator" reverts for every non-deployer operator, only
  // discovered after the deploy tx already landed.
  const operators = loadOperatorAddresses();
  if (operators.length === 0 && process.env.ALLOW_NO_OPERATORS !== "true") {
    console.error(
      "\nERROR: no OPERATOR_KEY_1..4 found in env — deploying now would leave only " +
      "the deployer as operator, silently breaking multi-operator broadcast. If a " +
      "single-operator deploy is intentional, set ALLOW_NO_OPERATORS=true and re-run."
    );
    process.exit(1);
  }

  console.log(`\nDeploying with:`);
  console.log(`  Aave v3 Pool:              ${AAVE_V3_POOL}`);
  console.log(`  Uniswap V3 SwapRouter02:   ${UNISWAP_ROUTER2}`);
  console.log(`  Aerodrome SlipStream Router: ${AERODROME_SLIPSTREAM_ROUTER}`);
  console.log(`  Balancer Vault:            ${BALANCER_VAULT}`);

  const FlashLiquidator = await hre.ethers.getContractFactory("src/FlashLiquidator.sol:FlashLiquidator");
  const contract = await FlashLiquidator.deploy(
    AAVE_V3_POOL, UNISWAP_ROUTER2, AERODROME_SLIPSTREAM_ROUTER, BALANCER_VAULT
  );

  console.log("\nWaiting for deployment transaction...");
  await contract.waitForDeployment();

  const contractAddress = await contract.getAddress();

  console.log(`\nFlashLiquidator v21 deployed!`);
  console.log(`   Address: ${contractAddress}`);
  if (network === "base") {
    console.log(`   Basescan: https://basescan.org/address/${contractAddress}`);
  }

  // Constructor already sets owner = deployer = first operator.
  console.log(`\nDeployer already operator (constructor): ${deployer.address}`);

  // Add additional operator wallets, derived from OPERATOR_KEY_1..4 private keys
  // (computed above, before deploy, so the fail-fast check runs before gas is spent).
  console.log(`\nAdding ${operators.length} additional operators (from OPERATOR_KEY_1..4)...`);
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

  // Final operator check
  const deployerOk = await contract.operators(deployer.address);
  console.log(`\nOperator check:`);
  console.log(`   Deployer (${deployer.address}): ${deployerOk}`);
  for (const op of operators) {
    const ok = await contract.operators(op);
    console.log(`   ${op}: ${ok}`);
  }

  if (!deployerOk) {
    console.error("\nERROR: operator setup failed!");
    process.exit(1);
  }

  console.log(`\n─── Update CONTRACT_ADDRESS in .env ───`);
  console.log(`CONTRACT_ADDRESS=${contractAddress}`);
  console.log(`────────────────────────────────────────\n`);
  console.log(`NEXT STEPS:`);
  console.log(`  1. Update CONTRACT_ADDRESS in .env locally and on the server.`);
  console.log(`  2. rsync + restart the engine.`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
