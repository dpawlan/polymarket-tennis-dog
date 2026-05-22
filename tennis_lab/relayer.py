from __future__ import annotations

import time
from typing import Any

import httpx

from .auth import keychain_service, relayer_api_key, relayer_api_key_address, wallet_private_key
from .ctf import (
    CTF_ADDRESS,
    CTF_COLLATERAL_ADAPTER_ADDRESS,
    PUSD_ADDRESS,
    POLYGON_CHAIN_ID,
    condition_id_bytes,
    dollars_to_pusd,
    encode_merge_positions,
    encode_pusd_approve,
    encode_split_position,
)

RELAYER_URL = "https://relayer-v2.polymarket.com"


def _headers() -> dict[str, str]:
    return {
        "RELAYER_API_KEY": relayer_api_key(),
        "RELAYER_API_KEY_ADDRESS": relayer_api_key_address(),
    }


def _expected_safe() -> str:
    from py_builder_relayer_client.client import RelayClient

    creds = keychain_service()
    client = RelayClient(
        RELAYER_URL, POLYGON_CHAIN_ID, private_key=wallet_private_key(service=creds)
    )
    return str(client.get_expected_safe())


def _signed_safe_request(transactions: list[Any], metadata: str) -> dict[str, Any]:
    from py_builder_relayer_client.builder.safe import build_safe_transaction_request
    from py_builder_relayer_client.client import RelayClient
    from py_builder_relayer_client.config import get_contract_config
    from py_builder_relayer_client.models import SafeTransactionArgs, TransactionType

    creds = keychain_service()
    client = RelayClient(
        RELAYER_URL, POLYGON_CHAIN_ID, private_key=wallet_private_key(service=creds)
    )
    from_address = client.signer.address()
    with httpx.Client(timeout=15) as http:
        resp = http.get(
            f"{RELAYER_URL}/nonce",
            params={"address": from_address, "type": TransactionType.SAFE.value},
        )
        resp.raise_for_status()
        nonce = resp.json().get("nonce")
    if nonce is None:
        raise RuntimeError("relayer returned no nonce for safe transaction")

    return build_safe_transaction_request(
        signer=client.signer,
        args=SafeTransactionArgs(
            from_address=from_address,
            nonce=str(nonce),
            chain_id=POLYGON_CHAIN_ID,
            transactions=transactions,
        ),
        config=get_contract_config(POLYGON_CHAIN_ID),
        metadata=metadata,
    ).to_dict()


def _poll_transaction(transaction_id: str, *, timeout_seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    terminal_success = {"STATE_CONFIRMED"}
    terminal_failure = {"STATE_FAILED", "STATE_INVALID"}
    with httpx.Client(timeout=15) as http:
        while time.monotonic() < deadline:
            resp = http.get(f"{RELAYER_URL}/transaction", params={"id": transaction_id})
            resp.raise_for_status()
            payload = resp.json()
            tx = payload[0] if isinstance(payload, list) and payload else payload
            if isinstance(tx, dict):
                state = tx.get("state")
                if state in terminal_success:
                    return tx
                if state in terminal_failure:
                    raise RuntimeError(f"relayer transaction {transaction_id} ended {state}")
            time.sleep(2)
    raise RuntimeError(f"relayer transaction {transaction_id} did not confirm in time")


def split_complete_sets_gasless(
    *,
    condition_id: str,
    contracts: float,
    wait_timeout_seconds: float = 120.0,
) -> str:
    from py_builder_relayer_client.models import OperationType, SafeTransaction

    expected_safe = _expected_safe()
    with httpx.Client(timeout=15) as http:
        deployed = http.get(f"{RELAYER_URL}/deployed", params={"address": expected_safe})
        deployed.raise_for_status()
        if not deployed.json().get("deployed"):
            raise RuntimeError(
                f"expected Safe {expected_safe} is not deployed. Deploy it through "
                "Polymarket first, or add a deploy step before live trading."
            )

    amount = dollars_to_pusd(contracts)
    approve_tx = SafeTransaction(
        to=PUSD_ADDRESS,
        operation=OperationType.Call,
        data="0x" + encode_pusd_approve().hex(),
        value="0",
    )
    split_tx = SafeTransaction(
        to=CTF_COLLATERAL_ADAPTER_ADDRESS,
        operation=OperationType.Call,
        data="0x" + encode_split_position(condition_id_bytes(condition_id), amount).hex(),
        value="0",
    )
    request = _signed_safe_request(
        [approve_tx, split_tx],
        metadata=f"tennis-lab split {contracts:g} complete sets",
    )
    with httpx.Client(timeout=15) as http:
        resp = http.post(f"{RELAYER_URL}/submit", headers=_headers(), json=request)
        resp.raise_for_status()
        submitted = resp.json()

    transaction_id = submitted.get("transactionID")
    if not transaction_id:
        raise RuntimeError(f"relayer returned no transactionID: {submitted!r}")
    confirmed = _poll_transaction(
        str(transaction_id),
        timeout_seconds=wait_timeout_seconds,
    )
    tx_hash = confirmed.get("transactionHash")
    return str(tx_hash or transaction_id)


def merge_direct_complete_sets_gasless(
    *,
    condition_id: str,
    contracts: float,
    wait_timeout_seconds: float = 120.0,
) -> str:
    from py_builder_relayer_client.models import OperationType, SafeTransaction

    amount = dollars_to_pusd(contracts)
    merge_tx = SafeTransaction(
        to=CTF_ADDRESS,
        operation=OperationType.Call,
        data="0x" + encode_merge_positions(condition_id_bytes(condition_id), amount).hex(),
        value="0",
    )
    request = _signed_safe_request(
        [merge_tx],
        metadata=f"tennis-lab recover direct CTF split {contracts:g} complete sets",
    )
    with httpx.Client(timeout=15) as http:
        resp = http.post(f"{RELAYER_URL}/submit", headers=_headers(), json=request)
        resp.raise_for_status()
        submitted = resp.json()

    transaction_id = submitted.get("transactionID")
    if not transaction_id:
        raise RuntimeError(f"relayer returned no transactionID: {submitted!r}")
    confirmed = _poll_transaction(
        str(transaction_id),
        timeout_seconds=wait_timeout_seconds,
    )
    tx_hash = confirmed.get("transactionHash")
    return str(tx_hash or transaction_id)
