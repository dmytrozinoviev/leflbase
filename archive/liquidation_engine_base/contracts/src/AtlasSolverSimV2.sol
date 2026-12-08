// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {AtlasSolverV2, IERC20, IOracle} from "./AtlasSolverV2.sol";

/**
 * AtlasSolverSimV2 — eth_call-only twin of AtlasSolverV2 for the dry-run bidder (scripts/atlas_solver_bot/).
 * Never deployed: its runtime code is injected with a state override at a scratch address, together with a stub
 * of the SVR aggregator that returns the auction's `medianPrice`. `sim` runs the exact solve path of the live
 * contract (plan → Morpho flash → liquidate → sell → buy-back) on the latest state and returns what the bid could be.
 */
contract AtlasSolverSimV2 is AtlasSolverV2 {
    constructor(address morpho, address atlas, address weth) AtlasSolverV2(morpho, atlas, weth) {}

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

    // HOLD: same solve, then the bid funding swap. Returns what the bot needs to price the round itself.
    // @return n, repaid           liquidations / loan repaid
    // @return seized              collateral now in our Morpho position from this round
    // @return collValueLoan       its value at the (stubbed) oracle price, loan units
    // @return borrowedTotal       our position's debt after the round (loan units)
    // @return ownLoanUsed         drop of the contract's own loan-token balance
    // @return gasUsed             solve + bid swap gas
    function simHold(bytes calldata planData, uint256 bidWei)
        external
        returns (uint256 n, uint256 repaid, uint256 seized, uint256 collValueLoan, uint256 borrowedTotal,
                 uint256 ownLoanUsed, uint256 gasUsed)
    {
        uint256 g = gasleft();
        Plan memory p = abi.decode(planData, (Plan));
        bytes32 id = keccak256(abi.encode(p.mp));
        uint256 loan0 = IERC20(p.mp.loanToken).balanceOf(address(this));
        (,, uint128 col0) = MORPHO.position(id, address(this));
        (, n, repaid) = _solve(p);
        if (bidWei != 0) _fundEth(p, bidWei);
        gasUsed = g - gasleft();
        (, uint128 bsh, uint128 col1) = MORPHO.position(id, address(this));
        seized = uint256(col1) - uint256(col0);
        collValueLoan = _mulDivDown(seized, IOracle(p.mp.oracle).price(), ORACLE_PRICE_SCALE);
        (,, uint128 tba, uint128 tbs,,) = MORPHO.market(id);
        borrowedTotal = _mulDivUp(bsh, uint256(tba) + VIRTUAL_ASSETS, uint256(tbs) + VIRTUAL_SHARES);
        uint256 loan1 = IERC20(p.mp.loanToken).balanceOf(address(this));
        ownLoanUsed = loan0 > loan1 ? loan0 - loan1 : 0;
    }
}
