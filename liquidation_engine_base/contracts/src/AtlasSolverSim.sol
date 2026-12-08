// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {AtlasSolverV1, IERC20} from "./AtlasSolverV1.sol";

/**
 * AtlasSolverSim — eth_call-only twin of AtlasSolverV1 for the dry-run bidder (scripts/atlas_solver_bot/).
 * Never deployed: its runtime code is injected with a state override at a scratch address, together with a stub
 * of the SVR aggregator that returns the auction's `medianPrice`. `sim` runs the exact solve path of the live
 * contract (plan → Morpho flash → liquidate → sell → buy-back) on the latest state and returns what the bid could be.
 */
contract AtlasSolverSim is AtlasSolverV1 {
    constructor(address morpho, address atlas, address weth) AtlasSolverV1(morpho, atlas, weth) {}

    /// @return capacityWeth WETH + ETH left after repaying the flash = the most we could bid (before gas)
    /// @return n            liquidations planned
    /// @return repaid       loan repaid in total
    /// @return gasUsed      gas of the solve (no Atlas overhead)
    function sim(bytes calldata planData)
        external returns (uint256 capacityWeth, uint256 n, uint256 repaid, uint256 gasUsed)
    {
        uint256 g = gasleft();
        Plan memory p = abi.decode(planData, (Plan));
        (, n, repaid) = _solve(p);
        gasUsed = g - gasleft();
        capacityWeth = IERC20(WETH).balanceOf(address(this)) + address(this).balance;
    }
}
