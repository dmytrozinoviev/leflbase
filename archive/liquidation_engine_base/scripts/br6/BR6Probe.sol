// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;
interface IERC20B { function balanceOf(address) external view returns (uint256); }
/// eth_call-зонд BR6: исполняет calldata на v5 (зонд — оператор через state override) и меряет owner.
contract BR6Probe {
    function run(address liq, bytes calldata cd, address loan, address coll, address own)
        external returns (bool ok, uint256 dLoan, uint256 dColl, uint256 gasUsed, bytes memory ret)
    {
        uint256 l0 = IERC20B(loan).balanceOf(own);
        uint256 c0 = IERC20B(coll).balanceOf(own);
        uint256 g = gasleft();
        (ok, ret) = liq.call(cd);
        gasUsed = g - gasleft();
        dLoan = IERC20B(loan).balanceOf(own) - l0;
        dColl = IERC20B(coll).balanceOf(own) - c0;
    }
}
