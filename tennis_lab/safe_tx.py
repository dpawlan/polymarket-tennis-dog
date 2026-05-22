from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from eth_account import Account
from eth_utils import to_checksum_address
from web3 import Web3

_DOMAIN_TYPE_HASH: Final[bytes] = Web3.keccak(
    text="EIP712Domain(uint256 chainId,address verifyingContract)"
)
_SAFE_TX_TYPE_HASH: Final[bytes] = Web3.keccak(
    text=(
        "SafeTx(address to,uint256 value,bytes data,uint8 operation,"
        "uint256 safeTxGas,uint256 baseGas,uint256 gasPrice,"
        "address gasToken,address refundReceiver,uint256 nonce)"
    )
)
_EXEC_TRANSACTION_SELECTOR: Final[bytes] = Web3.keccak(
    text=(
        "execTransaction(address,uint256,bytes,uint8,uint256,"
        "uint256,uint256,address,address,bytes)"
    )
)[:4]


@dataclass(frozen=True)
class SafeTx:
    to: str
    value: int
    data: bytes
    operation: int = 0
    safe_tx_gas: int = 0
    base_gas: int = 0
    gas_price: int = 0
    gas_token: str = "0x0000000000000000000000000000000000000000"
    refund_receiver: str = "0x0000000000000000000000000000000000000000"
    nonce: int = 0


def _addr_to_bytes(addr: str) -> bytes:
    return bytes.fromhex(to_checksum_address(addr)[2:].rjust(64, "0"))


def domain_separator(safe_address: str, chain_id: int) -> bytes:
    return Web3.keccak(
        _DOMAIN_TYPE_HASH + chain_id.to_bytes(32, "big") + _addr_to_bytes(safe_address)
    )


def safe_tx_struct_hash(tx: SafeTx) -> bytes:
    encoded = (
        _SAFE_TX_TYPE_HASH
        + _addr_to_bytes(tx.to)
        + tx.value.to_bytes(32, "big")
        + Web3.keccak(tx.data)
        + tx.operation.to_bytes(32, "big")
        + tx.safe_tx_gas.to_bytes(32, "big")
        + tx.base_gas.to_bytes(32, "big")
        + tx.gas_price.to_bytes(32, "big")
        + _addr_to_bytes(tx.gas_token)
        + _addr_to_bytes(tx.refund_receiver)
        + tx.nonce.to_bytes(32, "big")
    )
    return Web3.keccak(encoded)


def safe_tx_hash(tx: SafeTx, safe_address: str, chain_id: int) -> bytes:
    return Web3.keccak(
        b"\x19\x01" + domain_separator(safe_address, chain_id) + safe_tx_struct_hash(tx)
    )


def sign_safe_tx(tx: SafeTx, safe_address: str, chain_id: int, private_key: str) -> bytes:
    signed = Account._sign_hash(
        safe_tx_hash(tx, safe_address, chain_id),
        private_key=private_key,
    )
    return (
        signed.r.to_bytes(32, "big")
        + signed.s.to_bytes(32, "big")
        + signed.v.to_bytes(1, "big")
    )


def encode_exec_transaction(tx: SafeTx, signature: bytes) -> bytes:
    from eth_abi import encode

    return _EXEC_TRANSACTION_SELECTOR + encode(
        [
            "address",
            "uint256",
            "bytes",
            "uint8",
            "uint256",
            "uint256",
            "uint256",
            "address",
            "address",
            "bytes",
        ],
        [
            to_checksum_address(tx.to),
            tx.value,
            tx.data,
            tx.operation,
            tx.safe_tx_gas,
            tx.base_gas,
            tx.gas_price,
            to_checksum_address(tx.gas_token),
            to_checksum_address(tx.refund_receiver),
            signature,
        ],
    )


def build_signed_exec_transaction(
    *,
    inner_to: str,
    inner_value: int,
    inner_data: bytes,
    safe_address: str,
    safe_nonce: int,
    chain_id: int,
    private_key: str,
) -> bytes:
    tx = SafeTx(
        to=inner_to,
        value=inner_value,
        data=inner_data,
        nonce=safe_nonce,
    )
    signature = sign_safe_tx(tx, safe_address, chain_id, private_key)
    return encode_exec_transaction(tx, signature)
