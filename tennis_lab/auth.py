from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

DEFAULT_KEYCHAIN_SERVICE = "tennis-lab-polymarket"
DOG_KEYCHAIN_SERVICE = "tennis-lab-polymarket-dog"
KEYCHAIN_SERVICE_ENV = "TENNIS_LAB_KEYCHAIN_SERVICE"
TRADING_KEYCHAIN_ENV = "TENNIS_LAB_TRADING_KEYCHAIN_SERVICE"

_HOST = "https://clob.polymarket.com"
_CHAIN_ID = 137

_ACCTS = {
    "wallet_private_key": "TENNIS_LAB_WALLET_PRIVATE_KEY",
    "clob_api_key": "TENNIS_LAB_CLOB_API_KEY",
    "clob_api_secret": "TENNIS_LAB_CLOB_API_SECRET",
    "clob_api_passphrase": "TENNIS_LAB_CLOB_API_PASSPHRASE",
    "signature_type": "TENNIS_LAB_SIGNATURE_TYPE",
    "funder_address": "TENNIS_LAB_FUNDER_ADDRESS",
    "relayer_api_key": "TENNIS_LAB_RELAYER_API_KEY",
    "relayer_api_key_address": "TENNIS_LAB_RELAYER_API_KEY_ADDRESS",
}

_active_trading_service: ContextVar[str | None] = ContextVar(
    "active_trading_service", default=None
)
_client_cache: dict[str, object] = {}


def keychain_service() -> str:
    return os.environ.get(KEYCHAIN_SERVICE_ENV, DEFAULT_KEYCHAIN_SERVICE)


def active_trading_service() -> str:
    return _active_trading_service.get() or keychain_service()


def _keyring_get(account: str, *, service: str) -> str | None:
    env_name = _ACCTS[account]
    env_value = os.environ.get(env_name)
    if env_value:
        return env_value

    try:
        import keyring
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "keyring is not installed. Install live dependencies with "
            '`uv pip install -e ".[realtrade]"`, or provide TENNIS_LAB_* '
            "environment variables."
        ) from exc

    return keyring.get_password(service, account)


def _required_secret(account: str, *, service: str) -> str:
    value = _keyring_get(account, service=service)
    if not value:
        raise RuntimeError(
            f"Missing Polymarket credential `{account}` for service "
            f"`{service}`. Run `uv run tennis-lab-setup-creds` "
            "for the separate tennis-lab wallet."
        )
    return value


def _signature_type_for_service(service: str) -> int:
    raw = _keyring_get("signature_type", service=service)
    if raw is None or raw == "":
        return 0
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid signature_type: {raw!r}") from exc
    if value not in (0, 1, 2, 3):
        raise RuntimeError(f"Invalid signature_type: {value}; expected 0, 1, 2, or 3")
    return value


def funder_address(*, service: str | None = None) -> str | None:
    svc = service or active_trading_service()
    return _keyring_get("funder_address", service=svc) or None


def wallet_private_key(*, service: str | None = None) -> str:
    svc = service or active_trading_service()
    return _required_secret("wallet_private_key", service=svc)


def relayer_api_key(*, service: str | None = None) -> str:
    svc = service or keychain_service()
    return _required_secret("relayer_api_key", service=svc)


def relayer_api_key_address(*, service: str | None = None) -> str:
    svc = service or keychain_service()
    return _required_secret("relayer_api_key_address", service=svc)


def _build_client(service: str):
    from py_clob_client_v2.client import ClobClient
    from py_clob_client_v2.clob_types import ApiCreds

    sig = _signature_type_for_service(service)
    funder = _keyring_get("funder_address", service=service)
    kwargs = {
        "key": _required_secret("wallet_private_key", service=service),
        "creds": ApiCreds(
            api_key=_required_secret("clob_api_key", service=service),
            api_secret=_required_secret("clob_api_secret", service=service),
            api_passphrase=_required_secret("clob_api_passphrase", service=service),
        ),
    }
    if sig != 0:
        kwargs["signature_type"] = sig
        if funder:
            kwargs["funder"] = funder
    return ClobClient(_HOST, _CHAIN_ID, **kwargs)


def get_authed_client(*, service: str | None = None):
    svc = service or active_trading_service()
    if svc not in _client_cache:
        _client_cache[svc] = _build_client(svc)
    return _client_cache[svc]


def wallet_address(*, service: str | None = None) -> str:
    return get_authed_client(service=service).get_address()


def collateral_balance(*, service: str | None = None) -> float:
    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

    svc = service or active_trading_service()
    resp = get_authed_client(service=svc).get_balance_allowance(
        BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
    )
    raw = (resp or {}).get("balance") or "0"
    return float(raw) / 1_000_000


def conditional_token_balance(token_id: str) -> float:
    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

    resp = get_authed_client().get_balance_allowance(
        BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
    )
    raw = (resp or {}).get("balance") or "0"
    return float(raw) / 1_000_000


def ensure_conditional_allowance(token_id: str) -> None:
    """Refresh CLOB view of conditional token balance/allowance before sells."""
    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

    get_authed_client().update_balance_allowance(
        BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
    )


def assert_wallet_isolation(*, strategy: str) -> None:
    """Buckets and dog must use different Polymarket deposit (funder) addresses."""
    if strategy not in ("best-buckets-hold", "dog-take-profit"):
        return

    buckets_funder = (
        _keyring_get("funder_address", service=DEFAULT_KEYCHAIN_SERVICE) or ""
    ).lower()
    dog_funder = (_keyring_get("funder_address", service=DOG_KEYCHAIN_SERVICE) or "").lower()
    if buckets_funder and dog_funder and buckets_funder == dog_funder:
        raise RuntimeError(
            "Buckets and dog credentials share the same Polymarket funder "
            f"({buckets_funder}). Use two separate Polymarket accounts: run "
            f"`TENNIS_LAB_KEYCHAIN_SERVICE={DEFAULT_KEYCHAIN_SERVICE!r} "
            "uv run tennis-lab-setup-creds` with the buckets account private key "
            "and that account's deposit/proxy address (not the dog account's)."
        )


def select_trading_keychain_service(
    *, min_usd: float = 0.0, strategy: str | None = None
) -> str:
    """Each strategy trades only through its own Keychain service — no cross-wallet fallback."""
    explicit = os.environ.get(TRADING_KEYCHAIN_ENV)
    if explicit:
        return explicit

    if strategy == "dog-take-profit":
        if keychain_service() != DOG_KEYCHAIN_SERVICE:
            raise RuntimeError(
                f"dog-take-profit requires {KEYCHAIN_SERVICE_ENV}={DOG_KEYCHAIN_SERVICE!r}, "
                f"got {keychain_service()!r}. Run:\n"
                f"  TENNIS_LAB_KEYCHAIN_SERVICE={DOG_KEYCHAIN_SERVICE} "
                "uv run tennis-lab-live --strategy dog-take-profit --min-volume 0"
            )
        return DOG_KEYCHAIN_SERVICE

    if strategy == "best-buckets-hold":
        if keychain_service() != DEFAULT_KEYCHAIN_SERVICE:
            raise RuntimeError(
                f"best-buckets-hold requires {KEYCHAIN_SERVICE_ENV}="
                f"{DEFAULT_KEYCHAIN_SERVICE!r}, got {keychain_service()!r}"
            )
        return DEFAULT_KEYCHAIN_SERVICE

    return keychain_service()


@contextmanager
def trading_keychain(service: str) -> Iterator[None]:
    token = _active_trading_service.set(service)
    try:
        yield
    finally:
        _active_trading_service.reset(token)


def describe_trading_wallet(*, service: str | None = None) -> str:
    svc = service or active_trading_service()
    funder = _keyring_get("funder_address", service=svc) or "none"
    return (
        f"keychain={svc!r} signer={wallet_address(service=svc)} "
        f"funder={funder} collateral=${collateral_balance(service=svc):.2f}"
    )
