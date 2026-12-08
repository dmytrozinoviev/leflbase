require("@nomicfoundation/hardhat-toolbox");
require("dotenv").config({ path: "../.env" });  // use liquidation_engine_base/.env

const RPC_URL      = process.env.RPC_URL || process.env.RPC_WARM || "";
const PRIVATE_KEY  = process.env.PRIVATE_KEY  || "0x" + "0".repeat(64);  // dummy for compile

/** @type import('hardhat/config').HardhatUserConfig */
module.exports = {
  paths: {
    sources:   "./src",       // .sol files live in contracts/src/
    artifacts: "./artifacts",
    cache:     "./cache",
  },
  solidity: {
    version: "0.8.20",
    settings: {
      optimizer: {
        enabled: true,
        runs: 1,
      },
      viaIR: true,   // fixes "stack too deep" in executeOperation
      debug: {
        revertStrings: "strip",  // removes all revert reason strings to save bytecode size
      },
    },
  },
  networks: {
    // Deploy to Base mainnet
    base: {
      url:      RPC_URL,
      accounts: [PRIVATE_KEY],
      chainId:  8453,
    },
    // Local fork for testing (in-process)
    hardhat: {
      forking: {
        url:         RPC_URL,
        blockNumber: undefined,  // latest
      },
      chainId: 8453,
      hardfork: "cancun",
    },
    // Anvil fork node running on localhost (used for Tier 3 test)
    localhost: {
      url:     "http://127.0.0.1:8545",
      chainId: 8453,
    },
  },
  // Etherscan V2: single key works for all chains, including Base (via Basescan)
  etherscan: {
    apiKey: process.env.ETHERSCAN_API_KEY || process.env.ARBISCAN_API_KEY || "",
  },
  sourcify: {
    enabled: false,
  },
};
