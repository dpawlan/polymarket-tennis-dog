from __future__ import annotations

import argparse
import getpass
import sys

from .auth import DEFAULT_KEYCHAIN_SERVICE, DOG_KEYCHAIN_SERVICE, keychain_service

HOST = "https://clob.polymarket.com"
CHAIN_ID = 137

_SIGNATURE_TYPES = [
    (0, "EOA"),
    (1, "POLY_PROXY"),
    (2, "POLY_GNOSIS_SAFE"),
    (3, "POLY_1271"),
]


def _normalize_pk(raw: str) -> str:
    pk = raw.strip()
    if pk.lower().startswith("0x"):
        pk = pk[2:]
    pk = pk.lower()
    if len(pk) != 64:
        raise ValueError(f"private key must be 64 hex chars, got {len(pk)}")
    int(pk, 16)
    return pk


def _valid_address_or_empty(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if not value.startswith("0x") or len(value) != 42:
        raise ValueError("address must be a 0x-prefixed 20-byte address")
    int(value[2:], 16)
    return value


def _required_address(raw: str) -> str:
    value = _valid_address_or_empty(raw)
    if not value:
        raise ValueError("address is required")
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Store Polymarket credentials in Keychain.")
    parser.add_argument(
        "--skip-relayer",
        action="store_true",
        help="Skip relayer API prompts. Direct buy/sell strategies do not need relayer credentials.",
    )
    parser.add_argument(
        "--use-existing-clob-creds",
        action="store_true",
        help="Prompt for an existing CLOB API key/secret/passphrase instead of deriving one.",
    )
    parser.add_argument(
        "--funder-address",
        help="Public Polymarket proxy/Safe/funder address for proxy wallets.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        import keyring
        from py_clob_client_v2.client import ClobClient
        from py_clob_client_v2.clob_types import (
            ApiCreds,
            AssetType,
            BalanceAllowanceParams,
        )
    except ModuleNotFoundError:
        print("Live dependencies are not installed. Run:", file=sys.stderr)
        print('    uv pip install -e ".[realtrade]"', file=sys.stderr)
        return 10

    service = keychain_service()
    print("Tennis lab -> Polymarket credential setup")
    print("=" * 48)
    print(f"Keychain service: {service}")
    if service == DEFAULT_KEYCHAIN_SERVICE:
        print("This is separate from stocky-bot credentials.")
    print()
    print("Private-key input is hidden and stored only in macOS Keychain.")
    print("Do not paste private keys into chat or commit them to files.")
    print()

    if keyring.get_password(service, "wallet_private_key"):
        confirm = input("Credentials already exist. Overwrite? [y/N] ").strip().lower()
        if confirm != "y":
            print("Aborted; existing credentials untouched.")
            return 1

    try:
        pk = _normalize_pk(getpass.getpass("Wallet private key (hidden): "))
    except (ValueError, EOFError, KeyboardInterrupt) as exc:
        print(f"Aborted: {exc}", file=sys.stderr)
        return 2

    print()
    if args.use_existing_clob_creds:
        print("[1/3] Existing CLOB API credentials...")
        api_key = getpass.getpass("CLOB API key (hidden): ").strip()
        api_secret = getpass.getpass("CLOB API secret (hidden): ").strip()
        api_passphrase = getpass.getpass("CLOB API passphrase (hidden): ").strip()
        if not api_key or not api_secret or not api_passphrase:
            print("CLOB API key, secret, and passphrase are required.", file=sys.stderr)
            return 3
        creds = ApiCreds(
            api_key=api_key,
            api_secret=api_secret,
            api_passphrase=api_passphrase,
        )
    else:
        print("[1/3] Deriving CLOB API credentials...")
        try:
            bootstrap = ClobClient(HOST, CHAIN_ID, key=pk)
            creds = bootstrap.create_or_derive_api_key()
        except Exception as exc:  # noqa: BLE001
            print(f"Credential derivation failed: {exc}", file=sys.stderr)
            return 3
    print(f"      api_key starts {creds.api_key[:8]}...")

    print("[2/3] Probing wallet variants...")
    creds_obj = ApiCreds(
        api_key=creds.api_key,
        api_secret=creds.api_secret,
        api_passphrase=creds.api_passphrase,
    )
    best_sig = 0
    best_balance = -1.0
    for sig_type, label in _SIGNATURE_TYPES:
        try:
            kwargs = {"key": pk, "creds": creds_obj}
            if sig_type != 0:
                kwargs["signature_type"] = sig_type
            client = ClobClient(HOST, CHAIN_ID, **kwargs)
            resp = client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            )
            balance = float((resp or {}).get("balance") or "0") / 1_000_000
        except Exception as exc:  # noqa: BLE001
            print(f"      {label:<18} error: {exc}")
            continue
        marker = " <- selected" if balance > best_balance else ""
        print(f"      {label:<18} ${balance:,.2f}{marker}")
        if balance > best_balance:
            best_balance = balance
            best_sig = sig_type

    try:
        provided_funder = _valid_address_or_empty(args.funder_address or "")
    except ValueError as exc:
        print(f"Invalid --funder-address: {exc}", file=sys.stderr)
        return 4

    if provided_funder:
        print()
        print(f"Probing provided funder/Safe address: {provided_funder}")
        for sig_type, label in _SIGNATURE_TYPES:
            if sig_type == 0:
                continue
            try:
                client = ClobClient(
                    HOST,
                    CHAIN_ID,
                    key=pk,
                    creds=creds_obj,
                    signature_type=sig_type,
                    funder=provided_funder,
                )
                resp = client.get_balance_allowance(
                    BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
                )
                balance = float((resp or {}).get("balance") or "0") / 1_000_000
            except Exception as exc:  # noqa: BLE001
                print(f"      {label:<18} with funder error: {exc}")
                continue
            marker = " <- selected" if balance > best_balance else ""
            print(f"      {label:<18} with funder ${balance:,.2f}{marker}")
            if balance > best_balance:
                best_balance = balance
                best_sig = sig_type

    funder = provided_funder
    if best_sig != 0 and not funder:
        print()
        print(
            "This wallet appears to use a proxy/Safe wallet. The live split "
            "path needs that funder/Safe address."
        )
        try:
            funder = _valid_address_or_empty(
                input("Funder/Safe address for this test wallet: ")
            )
        except ValueError as exc:
            print(f"Invalid funder address: {exc}", file=sys.stderr)
            return 4

    relayer_key = ""
    relayer_key_address = ""
    if not args.skip_relayer:
        print("[3/4] Relayer API credentials...")
        print("Create these at https://polymarket.com/settings?tab=api-keys")
        print("They allow Polymarket's relayer to pay gas for split/approval txs.")
        relayer_key = getpass.getpass("Relayer API key (hidden): ").strip()
        try:
            relayer_key_address = _required_address(
                input("Relayer API key owner address: ")
            )
        except ValueError as exc:
            print(f"Invalid relayer key address: {exc}", file=sys.stderr)
            return 5
        if not relayer_key:
            print("Relayer API key is required for gasless live splits.", file=sys.stderr)
            return 6
    else:
        print("[3/4] Relayer API credentials skipped for direct buy/sell strategy.")

    print("[4/4] Writing credentials to Keychain...")
    keyring.set_password(service, "wallet_private_key", pk)
    keyring.set_password(service, "clob_api_key", creds.api_key)
    keyring.set_password(service, "clob_api_secret", creds.api_secret)
    keyring.set_password(service, "clob_api_passphrase", creds.api_passphrase)
    keyring.set_password(service, "signature_type", str(best_sig))
    if relayer_key:
        keyring.set_password(service, "relayer_api_key", relayer_key)
        keyring.set_password(service, "relayer_api_key_address", relayer_key_address)
    if funder:
        keyring.set_password(service, "funder_address", funder)
    print(f"      stored under service `{service}`")
    print()
    print("Dry-run check:")
    if service == DOG_KEYCHAIN_SERVICE:
        print(
            f"    TENNIS_LAB_KEYCHAIN_SERVICE={DOG_KEYCHAIN_SERVICE} "
            "uv run tennis-lab-live --strategy dog-take-profit --min-volume 0"
        )
    else:
        print(
            f"    TENNIS_LAB_KEYCHAIN_SERVICE={DEFAULT_KEYCHAIN_SERVICE} "
            "uv run tennis-lab-live --strategy best-buckets-hold --min-volume 0"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
