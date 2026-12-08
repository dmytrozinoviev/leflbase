// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;
interface IPool { function swap(address,bool,int256,uint160,bytes calldata) external returns (int256,int256); }
contract Q {
    function q(address pool, bool zeroForOne, int256 amt) external returns (int256 a0, int256 a1) {
        uint160 lim = zeroForOne ? 4295128740 : 1461446703485210103287273052203988822378723970341;
        try IPool(pool).swap(address(this), zeroForOne, amt, lim, "") { } catch (bytes memory r) {
            if (r.length == 64) { (a0, a1) = abi.decode(r, (int256, int256)); }
        }
    }
    fallback() external {
        assembly { let a := calldataload(4) let b := calldataload(36) mstore(0, a) mstore(32, b) revert(0, 64) }
    }
}
