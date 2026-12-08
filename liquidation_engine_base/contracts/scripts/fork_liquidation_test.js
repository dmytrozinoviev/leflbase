/**
 * fork_liquidation_test.js — Tier 3 Test: Hardhat + Anvil Mainnet Fork
 *
 * Тестирует полный стек FlashLiquidator без реальных денег:
 *   1. Разворачивает MockAggregator с ценой $54,000
 *   2. Заменяет bytecode Chainlink WBTC источника через anvil_setCode (без admin)
 *   3. AaveOracle.getAssetPrice(WBTC) → $54,000 → HF < 1.0
 *   4. Вызывает FlashLiquidator.liquidate() → flash loan → liquidationCall → swap
 *   5. Проверяет успех и выводит gas, profit
 *
 * Целевая позиция (историческая, из Arbitrum-БД NYC, 2026-04-02 — держим как
 * пример сценария; для реального Base-теста нужна свежая Base-позиция):
 *   Borrower:   0xeb08982BC87DeFf6fa9bF29B50B6145567e2Fa36
 *   Collateral: WBTC  (0.00189812 WBTC = $126.94, liq_bonus=5%)
 *   Debt:       USDT  ($2,615.27 total, liq_price=$54,525)
 *   HF at scan: 1.0064
 *
 * Запуск (anvil должен быть запущен):
 *   source ~/.zshenv && anvil --fork-url <BASE_RPC> --port 8545 --chain-id 8453 &
 *   npx hardhat run scripts/fork_liquidation_test.js --network localhost
 */

const hre = require("hardhat");
const { ethers } = hre;

// ── Целевая позиция ────────────────────────────────────────────────────────
const BORROWER   = "0xeb08982BC87DeFf6fa9bF29B50B6145567e2Fa36";
const COLLATERAL = "0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f"; // WBTC
const DEBT       = "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"; // USDT

// max_debt_to_cover = collateral_usd / (1 + liq_bonus) = $126.94 / 1.05 = $120.89
// Используем $119 USDT (6 dec) — чуть ниже лимита
const DEBT_AMOUNT = "119000000"; // $119 USDT

// Uniswap V3 path: WBTC →(fee=500)→ WETH →(fee=500)→ USDT
// Роутер (select_best_route) выбирает этот multihop (0.1%) вместо прямого WBTC→USDT fee=3000 (0.3%)
// Подтверждено Tier 4 unit тестами (2026-04-02)
const SWAP_PATH = "0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f0001F482aF49447D8a07e3bd95BD0d56f35241523fBab10001F4Fd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9";

// ── Контракты ──────────────────────────────────────────────────────────────
const FLASH_LIQ          = "0x039FF00282e2eF71320A11D5C43eb8922a7ab7ff";
const AAVE_POOL          = "0x794a61358D6845594F94dc1DB02A252b5b4814aD";
const ADDRESSES_PROVIDER = "0xa97684ead0e402dC232d5A977953DF7ECBaB3CDb";
const OWNER              = "0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019";

// Mock price: $53,000 (реальный liq_price оказался ~$54,001, нужен margin)
const MOCK_WBTC_PRICE = 5_300_000_000_000n; // 53000 * 1e8

async function main() {
  const provider = ethers.provider;

  console.log("=".repeat(60));
  console.log("  Tier 3 — Hardhat Fork Liquidation Test");
  console.log("=".repeat(60));
  console.log(`  Network:  ${hre.network.name}`);
  console.log(`  Block:    ${await provider.getBlockNumber()}`);
  console.log();

  // ── 1. Impersonate нашего кошелька ───────────────────────────────────────
  await hre.network.provider.send("hardhat_setBalance", [
    OWNER, "0x56BC75E2D63100000", // 100 ETH
  ]);
  await hre.network.provider.request({
    method: "hardhat_impersonateAccount",
    params: [OWNER],
  });
  const signer = await ethers.getSigner(OWNER);
  const bal = await provider.getBalance(OWNER);
  console.log(`[1] Owner: ${OWNER}`);
  console.log(`    Balance: ${ethers.formatEther(bal)} ETH`);

  // ── 2. Текущий HF позиции ─────────────────────────────────────────────────
  const poolAbi = ["function getUserAccountData(address) view returns (uint256,uint256,uint256,uint256,uint256,uint256)"];
  const pool = new ethers.Contract(AAVE_POOL, poolAbi, provider);
  const [,,,,,hfBefore] = await pool.getUserAccountData(BORROWER);
  console.log(`\n[2] HF before: ${(Number(hfBefore) / 1e18).toFixed(6)}`);

  // ── 3. Deploy MockAggregator ($54,000) ────────────────────────────────────
  const MockFactory = await ethers.getContractFactory("MockAggregator", signer);
  const mock = await MockFactory.deploy(MOCK_WBTC_PRICE);
  await mock.waitForDeployment();
  const mockAddr = await mock.getAddress();
  // Берём deployed bytecode (immutable answer=54000 уже зашит в bytecode)
  const mockCode = await provider.getCode(mockAddr);
  console.log(`\n[3] MockAggregator: ${mockAddr}`);
  console.log(`    Price: $${Number(MOCK_WBTC_PRICE) / 1e8} | bytecode: ${mockCode.length / 2 - 1} bytes`);

  // ── 4. Найти источник цены WBTC в AaveOracle и заменить bytecode ──────────
  const addrProvAbi = ["function getPriceOracle() view returns (address)"];
  const addrProv = new ethers.Contract(ADDRESSES_PROVIDER, addrProvAbi, provider);
  const oracleAddr = await addrProv.getPriceOracle();

  const oracleAbi = [
    "function getAssetPrice(address) view returns (uint256)",
    "function getSourceOfAsset(address) view returns (address)",
  ];
  const oracle = new ethers.Contract(oracleAddr, oracleAbi, provider);

  const wbtcSource = await oracle.getSourceOfAsset(COLLATERAL);
  const priceBefore = await oracle.getAssetPrice(COLLATERAL);
  console.log(`\n[4] AaveOracle: ${oracleAddr}`);
  console.log(`    WBTC source: ${wbtcSource}`);
  console.log(`    Price before: $${(Number(priceBefore) / 1e8).toFixed(2)}`);

  // Заменяем bytecode источника напрямую — без admin, работает в anvil fork
  await hre.network.provider.send("anvil_setCode", [wbtcSource, mockCode]);

  const priceAfter = await oracle.getAssetPrice(COLLATERAL);
  console.log(`    Price after:  $${(Number(priceAfter) / 1e8).toFixed(2)}`);

  // ── 5. Проверить HF < 1.0 ─────────────────────────────────────────────────
  const [,,,,,hfAfter] = await pool.getUserAccountData(BORROWER);
  const hfNum = Number(hfAfter) / 1e18;
  console.log(`\n[5] HF after:  ${hfNum.toFixed(6)}`);
  if (hfNum >= 1.0) {
    console.error("❌ HF still >= 1.0 — нужно сильнее опустить цену");
    process.exit(1);
  }
  console.log(`    ✓ Liquidatable`);

  // ── 6. Вызвать FlashLiquidator.liquidate() ───────────────────────────────
  const liqAbi = ["function liquidate(address,address,address,uint256,bytes,uint256) external"];
  const flashLiq = new ethers.Contract(FLASH_LIQ, liqAbi, signer);

  const erc20Abi = ["function balanceOf(address) view returns (uint256)"];
  const wbtcContract = new ethers.Contract(COLLATERAL, erc20Abi, provider);
  const usdtContract = new ethers.Contract(DEBT,       erc20Abi, provider);

  const wbtcBefore = await wbtcContract.balanceOf(OWNER);
  const usdtBefore = await usdtContract.balanceOf(OWNER);

  console.log(`\n[6] Calling liquidate()...`);
  console.log(`    debtAmount:  $${Number(DEBT_AMOUNT) / 1e6} USDT`);
  console.log(`    minProfit:   $0 (тест)`);

  const tx = await flashLiq.liquidate(
    BORROWER, COLLATERAL, DEBT, DEBT_AMOUNT, SWAP_PATH,
    0 // minProfit = 0 для теста
  );
  const receipt = await tx.wait();

  // ── 7. Результаты ─────────────────────────────────────────────────────────
  const wbtcAfter = await wbtcContract.balanceOf(OWNER);
  const usdtAfter = await usdtContract.balanceOf(OWNER);
  const wbtcDelta = Number(wbtcAfter - wbtcBefore) / 1e8;
  const usdtDelta = Number(usdtAfter - usdtBefore) / 1e6;

  console.log(`\n${"=".repeat(60)}`);
  if (receipt.status === 1) {
    console.log(`  РЕЗУЛЬТАТ: ✓ SUCCESS`);
  } else {
    console.log(`  РЕЗУЛЬТАТ: ✗ REVERTED`);
  }
  console.log(`${"=".repeat(60)}`);
  console.log(`  TX hash:      ${receipt.hash}`);
  console.log(`  Gas used:     ${receipt.gasUsed.toLocaleString()}`);
  console.log(`  Status:       ${receipt.status === 1 ? "confirmed" : "reverted"}`);
  console.log(`  WBTC delta:   ${wbtcDelta >= 0 ? "+" : ""}${wbtcDelta.toFixed(8)} WBTC`);
  console.log(`  USDT delta:   ${usdtDelta >= 0 ? "+" : ""}${usdtDelta.toFixed(4)} USDT`);
  console.log(`  Block:        ${receipt.blockNumber}`);
  console.log("=".repeat(60));
}

main().catch((err) => {
  console.error("\n❌ FAILED:", err.message || err);
  process.exit(1);
});
