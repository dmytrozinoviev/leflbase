from web3 import Web3
from eth_abi import decode

from config import AAVE_POOL_ADDRESS, MULTICALL_ADDRESS
from services.rpc_cold_pool import acquire_cold_slot as _acquire_slot

MULTICALL_ABI = [
    {
        "inputs": [
            {
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData", "type": "bytes"},
                ],
                "name": "calls",
                "type": "tuple[]",
            }
        ],
        "name": "aggregate3",
        "outputs": [
            {
                "components": [
                    {"name": "success", "type": "bool"},
                    {"name": "returnData", "type": "bytes"},
                ],
                "name": "",
                "type": "tuple[]",
            }
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

POOL_ABI = [
    {
        "inputs": [{"name": "user", "type": "address"}],
        "name": "getUserAccountData",
        "outputs": [
            {"name": "totalCollateralBase", "type": "uint256"},
            {"name": "totalDebtBase", "type": "uint256"},
            {"name": "availableBorrowsBase", "type": "uint256"},
            {"name": "currentLiquidationThreshold", "type": "uint256"},
            {"name": "ltv", "type": "uint256"},
            {"name": "healthFactor", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]


class AaveHFFetcher:

    def __init__(self, w3):

        self.w3 = w3

        self.pool = w3.eth.contract(
            address=Web3.to_checksum_address(AAVE_POOL_ADDRESS),
            abi=POOL_ABI
        )

        self.multicall = w3.eth.contract(
            address=Web3.to_checksum_address(MULTICALL_ADDRESS),
            abi=MULTICALL_ABI
        )

    def fetch_batch(self, addresses):

        calls = []

        for addr in addresses:

            call_data = self.pool.functions.getUserAccountData(
                Web3.to_checksum_address(addr)
            )._encode_transaction_data()

            calls.append(
                {
                    "target": self.pool.address,
                    "allowFailure": True,
                    "callData": call_data,
                }
            )

        try:

            _acquire_slot()
            result = self.multicall.functions.aggregate3(calls).call()
            # F11: defensive assertion against malformed RPC partial response.
            # Otherwise zip(addresses, result) silently truncates → batch coverage gap.
            if len(result) != len(addresses):
                raise Exception(
                    f"malformed_multicall_response: expected {len(addresses)}, got {len(result)}"
                )

        except Exception as e:
            # Re-raise rate-limit and malformed-response errors so caller rotates cold pool.
            msg = str(e)
            _is_malformed = (
                "return data: b'\\x00'" in msg
                or ("return data: b'" in msg and len(msg) < 200)
            )
            if _is_malformed:
                # BUG-89: same b'\x00' issue as aave_positions_fetcher — raise with detectable
                # keyword so rpc_cold_pool.on_cold_429() cools down the guilty RPC.
                print(f"[HF_FETCH] malformed_multicall_response: b'\\x00' — rotating RPC")
                raise Exception(f"malformed_multicall_response: {msg}") from e
            if (
                "429" in msg or "Too Many Requests" in msg or "402" in msg
                or "413" in msg or "malformed_multicall_response" in msg
            ):
                raise
            print(f"[HF_FETCH] multicall error: {e}")
            return []

        accounts = []

        for addr, res in zip(addresses, result):

            if not res[0]:
                continue

            decoded = decode(
                ["uint256","uint256","uint256","uint256","uint256","uint256"],
                res[1]
            )

            total_collateral = decoded[0]
            total_debt = decoded[1]
            hf_raw = decoded[5]

            if total_debt == 0:
                continue

            hf = hf_raw / 1e18

            accounts.append({
                "address": addr,
                "collateral_usd": total_collateral / 1e8,
                "debt_usd": total_debt / 1e8,
                "hf": hf,
                "distance_to_liq": hf - 1.0
            })

        return accounts