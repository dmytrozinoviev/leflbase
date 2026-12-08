// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/**
 * ATLAS-SOLVER шаг 1 — AtlasSolverV1 inside the REAL metacall of cbBTC round at block 57 196 211 (14.11.2026).
 *
 *   FORK_URL=https://base.gateway.tenderly.co forge test --mc AtlasSolverV1Round57196211 -vv
 *
 * Winner 0x91D68269 is an INVENTORY solver: it hands the 21.79 cbBTC to its own contract 0xd1d42cbc at the oracle price
 * (no sale) and bids 89.5% of the $60.9k premium. We must sell in the same tx — this round shows whether the flash model
 * can beat an inventory bid on a mid-size round. Route = cf2.py greedy split (6.25% Uni cbBTC/USDC, 6.25% Aero CL
 * cbBTC/USDC, 12.5% Uni cbBTC/WETH 0.05%, rest Aero CL cbBTC/WETH; buy-back USDC in Uni WETH/USDC 0.3%).
 * Harness — AtlasSolverRoundForkBase (AtlasSolverV1Round16195.fork.t.sol).
 */

import {AtlasSolverV1} from "../src/AtlasSolverV1.sol";
import {AtlasSolverRoundForkBase, console} from "./AtlasSolverV1Round16195.fork.t.sol";

contract AtlasSolverV1Round57196211ForkTest is AtlasSolverRoundForkBase {
    function _tx() internal pure override returns (bytes32) {
        return 0xd6dec7bad916dd79855991771e01e6447295758485fd967d4d5172c85fbbb086;
    }
    function _gasPrice() internal pure override returns (uint256) { return 15005054814; }
    function _metacallGas() internal pure override returns (uint256) { return 24_000_000; }
    function _file() internal pure override returns (string memory) { return "foundry/data/atlas_57196211_metacall.hex"; }

    // the 26 borrowers the winner liquidated (Morpho Liquidate logs), 1.39M USDC repaid, 21.79 cbBTC
    function _borrowers() internal pure override returns (address[] memory b) {
        b = new address[](26);
        b[0] = 0x40e78A06AE52659b066BC90debac3a3446692C1F;
        b[1] = 0x0F5bDf9EBC72e9b05EF7253eBdDC68Ec934aBc3C;
        b[2] = 0x0D2BBF5A31BaddB921b540F1E6bAAb498aEa680E;
        b[3] = 0x241e29705C686Ce23e0e3Ba537E26777599CC319;
        b[4] = 0x31Cfcd8223ba98E612a20e7Fd143dBF6C7957A0A;
        b[5] = 0x0eAeadBAAf20c246Be6d2AF1fCF7368d92307e5C;
        b[6] = 0x0e719783f17CC6915cAb9912555626108976dBDa;
        b[7] = 0x2EfB9CF0b6Fa38a8defB42Cf0465F90e3A1395A0;
        b[8] = 0xC28e55f31F78C677C42d3A6Bf52fC825b4a9D0d3;
        b[9] = 0x055575Cc2Ec885df08dB14ad71C2c229629f90F1;
        b[10] = 0x99339C4E4915091074477ACB70234514aCC2D054;
        b[11] = 0x1dE41Ba664C3aD60EABf4FE18241d56F31051e6e;
        b[12] = 0x9902502DdADa89193C6E1d42025624166930327A;
        b[13] = 0xC3bE8c313a39fa30BBfB145400a97335bEbD9213;
        b[14] = 0x425672Be6dED5AcC7bfDBDC80fB81Cefecf80203;
        b[15] = 0x97B6Fb7ca202A3E75417d6DE381288d5c599E569;
        b[16] = 0x34E78092DAb4Ae555111cB5483951051811278Fd;
        b[17] = 0xbFE678fd303782e9706174dfa2479aCb7eaA817a;
        b[18] = 0x0D319482eb79BE58449707B88691525C7e93939E;
        b[19] = 0xA762172E02331CF1cbe5a4072c5f6FDA24ABaa49;
        b[20] = 0x76758c2c03fe3f6fE0145e52012661456A4F5Fbd;
        b[21] = 0x2e37f7CbE61E8aFe6372Fe9527F0ba90123856A2;
        b[22] = 0xAC5DB678F1218360bdFb7242325E9EAbda752258;
        b[23] = 0x1Fcb50aAB9aec7a72118E01Be771996963bAC444;
        b[24] = 0x9daA4fbE8427461CEc03C6E0937b8Cdd99aAFd67;
        b[25] = 0xAc5Fc2472f6e01Bc610a69DD40fD8875a65dD971;
    }

    ///  1: cf2 split; buy-back 100% Uni WETH/USDC 0.3%
    ///  2: cf2 split; buy-back 30% Uni WETH/USDC 0.05% + rest 0.3%
    ///  3: all into WETH (Aero CL 75% / Uni 0.05% rest); buy-back 0.3%
    function _route(uint256 v) internal pure override
        returns (AtlasSolverV1.Leg[] memory s, AtlasSolverV1.BuyLeg[] memory b)
    {
        if (v == 3) {
            s = new AtlasSolverV1.Leg[](2);
            s[0] = AtlasSolverV1.Leg(7500, _hop(P_AERO_BTC_WETH, WETH));
            s[1] = AtlasSolverV1.Leg(0, _hop(P_UNI_BTC_WETH_005, WETH));
        } else {
            s = new AtlasSolverV1.Leg[](4);
            s[0] = AtlasSolverV1.Leg(625, _hop(P_UNI_BTC_USDC_005, USDC));
            s[1] = AtlasSolverV1.Leg(625, _hop(P_AERO_BTC_USDC, USDC));
            s[2] = AtlasSolverV1.Leg(1250, _hop(P_UNI_BTC_WETH_005, WETH));
            s[3] = AtlasSolverV1.Leg(0, _hop(P_AERO_BTC_WETH, WETH));
        }
        if (v == 2) {
            b = new AtlasSolverV1.BuyLeg[](2);
            b[0] = AtlasSolverV1.BuyLeg(P_UNI_WETH_USDC_005, 3000);
            b[1] = AtlasSolverV1.BuyLeg(P_UNI_WETH_USDC_03, 0);
        } else {
            b = new AtlasSolverV1.BuyLeg[](1);
            b[0] = AtlasSolverV1.BuyLeg(P_UNI_WETH_USDC_03, 0);
        }
    }

    function test_C1_capacity() public { _run(1, 0, false, "C1"); }
    function test_C2_capacity() public { _run(2, 0, false, "C2"); }
    function test_C3_capacity() public { _run(3, 0, false, "C3"); }

    /// the real auction at winner + 0.2%: if our capacity is below that bid our op reverts and the inventory winner
    /// still takes the round — we pay only our gas
    function test_A1_auction() public {
        Res memory r = _run(1, 10_020, true, "A1");
        console.log("A1 net after gas (wei)", int256(r.wethLeft) - int256(r.bondSpent));
    }

    /// the highest bid we can afford (capacity measured by C1, minus 0.1 ETH) still wins against the second solver?
    function test_A2_bid_95pct() public {
        Res memory r = _run(1, 9_500, true, "A2");
        console.log("A2 net after gas (wei)", int256(r.wethLeft) - int256(r.bondSpent));
    }
}
