// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title  MockAggregator
 * @notice Минимальный mock Chainlink AggregatorV3Interface для Hardhat fork тестов.
 *         Деплоится в fork_liquidation_test.js, затем oracle owner вызывает
 *         AaveOracle.setAssetSources([WBTC], [mockAddr]) чтобы опустить цену.
 */
contract MockAggregator {
    int256 public immutable answer;
    uint8  public constant decimals = 8;

    constructor(int256 _answer) {
        answer = _answer;
    }

    function latestAnswer() external view returns (int256) {
        return answer;
    }

    function latestRoundData() external view returns (
        uint80 roundId,
        int256 ans,
        uint256 startedAt,
        uint256 updatedAt,
        uint80 answeredInRound
    ) {
        return (1, answer, block.timestamp, block.timestamp, 1);
    }

    function getRoundData(uint80) external view returns (
        uint80, int256, uint256, uint256, uint80
    ) {
        return (1, answer, block.timestamp, block.timestamp, 1);
    }
}
