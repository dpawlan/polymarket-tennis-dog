from __future__ import annotations

from typing import Final

from eth_abi import encode
from eth_utils import to_bytes, to_checksum_address
from web3 import Web3

from .safe_tx import build_signed_exec_transaction

CTF_ADDRESS: Final[str] = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
PUSD_ADDRESS: Final[str] = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
CTF_COLLATERAL_ADAPTER_ADDRESS: Final[str] = "0xAdA100Db00Ca00073811820692005400218FcE1f"
POLYGON_CHAIN_ID: Final[int] = 137

_SPLIT_SELECTOR: Final[bytes] = Web3.keccak(
    text="splitPosition(address,bytes32,bytes32,uint256[],uint256)"
)[:4]
_MERGE_SELECTOR: Final[bytes] = Web3.keccak(
    text="mergePositions(address,bytes32,bytes32,uint256[],uint256)"
)[:4]
_APPROVE_SELECTOR: Final[bytes] = Web3.keccak(text="approve(address,uint256)")[:4]
_ROOT_PARENT_COLLECTION: Final[bytes] = b"\x00" * 32
_BINARY_PARTITION: Final[list[int]] = [1, 2]
_PUSD_DECIMALS: Final[int] = 6
MAX_UINT256: Final[int] = 2**256 - 1


def dollars_to_pusd(amount_usd: float) -> int:
    if amount_usd < 0:
        raise ValueError(f"Negative pUSD amount: {amount_usd}")
    return int(round(amount_usd * (10**_PUSD_DECIMALS)))


def condition_id_bytes(condition_id: str) -> bytes:
    value = to_bytes(hexstr=condition_id)
    if len(value) != 32:
        raise ValueError(f"condition_id must be 32 bytes, got {len(value)}")
    return value


def encode_split_position(condition_id: bytes, amount_pusd_base: int) -> bytes:
    if len(condition_id) != 32:
        raise ValueError(f"condition_id must be 32 bytes, got {len(condition_id)}")
    return _SPLIT_SELECTOR + encode(
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [
            to_checksum_address(PUSD_ADDRESS),
            _ROOT_PARENT_COLLECTION,
            condition_id,
            _BINARY_PARTITION,
            amount_pusd_base,
        ],
    )


def encode_merge_positions(condition_id: bytes, amount_pusd_base: int) -> bytes:
    if len(condition_id) != 32:
        raise ValueError(f"condition_id must be 32 bytes, got {len(condition_id)}")
    return _MERGE_SELECTOR + encode(
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [
            to_checksum_address(PUSD_ADDRESS),
            _ROOT_PARENT_COLLECTION,
            condition_id,
            _BINARY_PARTITION,
            amount_pusd_base,
        ],
    )


def encode_pusd_approve(
    spender: str = CTF_COLLATERAL_ADAPTER_ADDRESS,
    amount: int = MAX_UINT256,
) -> bytes:
    return _APPROVE_SELECTOR + encode(
        ["address", "uint256"],
        [to_checksum_address(spender), amount],
    )


def query_safe_nonce(w3: Web3, safe_address: str) -> int:
    selector = Web3.keccak(text="nonce()")[:4]
    raw = w3.eth.call(
        {
            "to": to_checksum_address(safe_address),
            "data": "0x" + selector.hex(),
        }
    )
    return int.from_bytes(raw, "big")


def submit_split_via_safe(
    *,
    w3: Web3,
    safe_address: str,
    eoa_private_key: str,
    condition_id: bytes,
    amount_pusd_base: int,
    chain_id: int = POLYGON_CHAIN_ID,
    gas_limit: int = 500_000,
) -> str:
    safe_nonce = query_safe_nonce(w3, safe_address)
    inner_calldata = encode_split_position(condition_id, amount_pusd_base)
    exec_calldata = build_signed_exec_transaction(
        inner_to=CTF_ADDRESS,
        inner_value=0,
        inner_data=inner_calldata,
        safe_address=safe_address,
        safe_nonce=safe_nonce,
        chain_id=chain_id,
        private_key=eoa_private_key,
    )
    eoa = w3.eth.account.from_key(eoa_private_key)
    tx = {
        "from": eoa.address,
        "to": to_checksum_address(safe_address),
        "data": "0x" + exec_calldata.hex(),
        "value": 0,
        "gas": gas_limit,
        "nonce": w3.eth.get_transaction_count(eoa.address),
        "chainId": chain_id,
        "maxFeePerGas": w3.eth.gas_price * 2,
        "maxPriorityFeePerGas": Web3.to_wei(30, "gwei"),
    }
    signed = eoa.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return tx_hash.hex()
