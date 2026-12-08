// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {AtlasSolverV3, IERC20} from "./AtlasSolverV3.sol";

/**
 * AtlasSolverSimV3 — eth_call-only twin of AtlasSolverV3 for the bidder (scripts/atlas_solver_bot/, AGG-LEG 16.11).
 * Never deployed. Its runtime code is injected with a state override AT THE LIVE SOLVER ADDRESS (the aggregator
 * calldata is built for recipient = that address), so storage (signers, routers) is the live one; balances the live
 * contract already holds are excluded (capacity = delta). The router whitelist is NOT checked here — the bot checks
 * `routers(router)` on the live contract at start and drops the leg if it is not allowed.
 */
contract AtlasSolverSimV3 is AtlasSolverV3 {
    constructor(address morpho, address atlas, address weth) AtlasSolverV3(morpho, atlas, weth) {}

    /// @return capacityWeth WETH + ETH gained by the solve = the most we could bid (before Atlas gas)
    /// @return n            liquidations planned
    /// @return repaid       loan repaid in total
    /// @return gasUsed      gas of the solve (no Atlas overhead)
    /// @return aggOut       tokenOut received from the aggregator leg (0 = no leg / fallback)
    function sim(bytes calldata planData)
        external returns (uint256 capacityWeth, uint256 n, uint256 repaid, uint256 gasUsed, uint256 aggOut)
    {
        uint256 w0 = IERC20(WETH).balanceOf(address(this)) + address(this).balance;
        uint256 g = gasleft();
        Plan memory p = abi.decode(planData, (Plan));
        (, n, repaid) = _solve(p);
        gasUsed = g - gasleft();
        uint256 w1 = IERC20(WETH).balanceOf(address(this)) + address(this).balance;
        capacityWeth = w1 > w0 ? w1 - w0 : 0;
        aggOut = _tload(T_AGG_OUT);
    }

    function _routerOk(address) internal pure override returns (bool) { return true; }
}
