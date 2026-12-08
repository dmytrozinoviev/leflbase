// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// eth_call-only stub put over an SVR aggregator's code (state override): answer/round/time/decimals come from
/// storage slots 0..3 that the caller overrides too. Covers what Chainlink proxies and Morpho oracles read.
contract AggregatorStub {
    int256 internal answer;      // slot 0
    uint256 internal round;      // slot 1
    uint256 internal ts;         // slot 2
    uint8 internal dec;          // slot 3

    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80) {
        return (uint80(round), answer, ts, ts, uint80(round));
    }
    function getRoundData(uint80) external view returns (uint80, int256, uint256, uint256, uint80) {
        return (uint80(round), answer, ts, ts, uint80(round));
    }
    function latestAnswer() external view returns (int256) { return answer; }
    function latestTimestamp() external view returns (uint256) { return ts; }
    function latestRound() external view returns (uint256) { return round; }
    function decimals() external view returns (uint8) { return dec; }
}
