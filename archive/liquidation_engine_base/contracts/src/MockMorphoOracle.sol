// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title MockMorphoOracle
 * @notice Fork-test only. Morpho Blue oracles expose a single `price()` (collateral quoted
 *         in loan-token units, ×1e36). The price is an immutable so it lives in the RUNTIME
 *         bytecode — which is what makes `hardhat_setCode` at a real market's oracle address
 *         work: setCode copies code, not storage, so a storage-backed mock would read 0.
 *         Same technique as scripts/fork_liquidation_test.js uses for Chainlink.
 */
contract MockMorphoOracle {
    uint256 public immutable P;

    constructor(uint256 p) {
        P = p;
    }

    function price() external view returns (uint256) {
        return P;
    }
}
