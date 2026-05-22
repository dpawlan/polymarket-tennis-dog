from __future__ import annotations

import argparse
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .auth import (
    collateral_balance,
    conditional_token_balance,
    describe_trading_wallet,
    ensure_conditional_allowance,
    funder_address,
    get_authed_client,
    keychain_service,
    assert_wallet_isolation,
    select_trading_keychain_service,
    trading_keychain,
    wallet_private_key,
)
from .collect import DEFAULT_DB
from .polymarket import (
    Market,
    fetch_order_book,
    list_live_tennis_match_markets,
    market_for_slug,
    utc_now_iso,
)
from .storage import (
    close_live_position,
    get_live_position,
    insert_live_position,
    clear_live_position_sell,
    list_open_dog_positions,
    session,
    update_live_position_sell,
    update_live_position_underdog_token,
    upsert_market,
)
from .strategy import (
    choose_best_bucket_hold,
    choose_buy_favorite_hold,
    choose_dog_take_profit,
    choose_entry,
)

DEFAULT_RPC_ENV = "TENNIS_LAB_POLYGON_RPC_URL"
FALLBACK_RPC_ENV = "POLYGON_RPC_URL"
_MIN_POSITION_SHARES = 0.01


def _extract_order_id(resp: Any) -> str:
    if isinstance(resp, dict):
        order_id = resp.get("orderID") or resp.get("order_id") or resp.get("id")
        if order_id:
            return str(order_id)
    raise RuntimeError(f"post_order returned no order id: {resp!r}")


def _quantize_order_shares(shares: float) -> float:
    """CLOB rejects sizes with too many decimals on buy/sell amounts."""
    return math.floor(shares * 100 + 1e-9) / 100


def _quantize_usdc(amount: float) -> float:
    return math.floor(amount * 100 + 1e-9) / 100


def _dog_fok_usdc_budget(*, max_spend: float, estimated_spend: float) -> float:
    """Spend at the book (estimated), capped by max_spend — not worst-case limit price."""
    return _quantize_usdc(min(max_spend, estimated_spend))


def _order_asset_id(order: Any) -> str:
    if not isinstance(order, dict):
        return ""
    return str(
        order.get("asset_id") or order.get("token_id") or order.get("tokenId") or ""
    ).strip()


def _order_book_token_id(order: dict[str, Any]) -> str:
    return str(
        order.get("asset_id") or order.get("token_id") or order.get("tokenId") or ""
    ).strip()


def _position_token_ids(pos: Any) -> list[str]:
    ids: list[str] = []
    for key in ("underdog_token_id", "favorite_token_id"):
        tid = str(pos[key] or "").strip()
        if tid and tid not in ids:
            ids.append(tid)
    return ids


def _token_with_max_balance(*token_ids: str) -> tuple[str, float]:
    best_id = ""
    best_bal = 0.0
    for tid in token_ids:
        if not tid:
            continue
        bal = conditional_token_balance(tid)
        if bal > best_bal:
            best_bal = bal
            best_id = tid
    return best_id, best_bal


def _outcome_token_for_label(market: Market, label: str) -> str:
    label = label.strip()
    if label == market.outcome_a:
        return market.token_a
    if label == market.outcome_b:
        return market.token_b
    return ""


def _refresh_position_tokens(
    client: httpx.Client, pos: Any
) -> tuple[Market | None, list[str]]:
    slug = str(pos["market_slug"])
    market = market_for_slug(client, slug)
    if market is None:
        return None, _position_token_ids(pos)
    tokens = [market.token_a, market.token_b]
    underdog_label = str(pos["underdog_label"] or "").strip()
    favorite_label = str(pos["favorite_label"] or "").strip()
    underdog_token = _outcome_token_for_label(market, underdog_label)
    favorite_token = _outcome_token_for_label(market, favorite_label)
    ordered: list[str] = []
    for tid in (underdog_token, favorite_token, market.token_a, market.token_b):
        if tid and tid not in ordered:
            ordered.append(tid)
    return market, ordered or tokens


def _orderbook_exists(client: httpx.Client, token_id: str) -> bool:
    try:
        fetch_order_book(client, token_id)
        return True
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return False
        raise


def _resolve_sell_token_for_position(
    pos: Any, *, token_candidates: list[str] | None = None
) -> tuple[str, float]:
    candidates = token_candidates or _position_token_ids(pos)
    token_id, balance = _token_with_max_balance(*candidates)
    if token_id:
        return token_id, balance
    fallback = str(pos["underdog_token_id"] or "").strip()
    return fallback, conditional_token_balance(fallback) if fallback else 0.0


def _sellable_shares(*, token_id: str, target_shares: float) -> float:
    try:
        ensure_conditional_allowance(token_id)
    except Exception:
        pass
    wallet = conditional_token_balance(token_id)
    return _quantize_order_shares(min(target_shares, wallet))


def _wait_for_token_settlement(
    token_id: str, *, min_shares: float, timeout_seconds: float
) -> float:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        available = _sellable_shares(token_id=token_id, target_shares=min_shares)
        if available + 1e-9 >= min_shares:
            return available
        time.sleep(0.5)
    return _sellable_shares(token_id=token_id, target_shares=min_shares)


def _fetch_order_optional(order_id: str) -> dict[str, Any] | None:
    order = get_authed_client().get_order(order_id)
    return order if isinstance(order, dict) else None


def _fetch_order(order_id: str) -> dict[str, Any]:
    order = _fetch_order_optional(order_id)
    if order is None:
        raise RuntimeError(f"get_order returned no order for {order_id}")
    return order


def _sell_order_is_resting(order_id: str) -> bool:
    order = _fetch_order_optional(order_id)
    if order is None:
        return False
    status = str(order.get("status") or "").upper()
    return status == "LIVE"


def _open_sell_size_on_book(token_id: str) -> float:
    total = 0.0
    for order in get_authed_client().get_open_orders() or []:
        if not isinstance(order, dict):
            continue
        if _order_book_token_id(order) != token_id:
            continue
        if str(order.get("side") or "").upper() != "SELL":
            continue
        if str(order.get("status") or "").upper() != "LIVE":
            continue
        remaining = float(order.get("original_size") or 0) - float(
            order.get("size_matched") or 0
        )
        if remaining > 0:
            total += remaining
    return _quantize_order_shares(total)


def _open_sell_size_for_tokens(*token_ids: str) -> float:
    return _quantize_order_shares(
        sum(_open_sell_size_on_book(token_id) for token_id in token_ids if token_id)
    )


def _post_sell_limit_verified(*, token_id: str, contracts: float, price: float) -> str:
    order_id = _post_sell_limit(token_id=token_id, contracts=contracts, price=price)
    deadline = time.monotonic() + 12.0
    last_status = ""
    while time.monotonic() < deadline:
        order = _fetch_order_optional(order_id)
        if order is not None:
            last_status = str(order.get("status") or "").upper()
            if last_status == "LIVE":
                return order_id
            if last_status in {"CANCELED", "CANCELLED", "INVALID", "REJECTED", "EXPIRED"}:
                break
        time.sleep(0.35)
    raise RuntimeError(
        f"sell order {order_id} is not on the book (status={last_status or 'unknown'})"
    )


def _max_wallet_balance(*token_ids: str) -> float:
    best = 0.0
    for tid in token_ids:
        if not tid:
            continue
        try:
            best = max(best, conditional_token_balance(tid))
        except Exception:
            continue
    return best


def _position_has_open_exposure(
    pos: Any, *, token_candidates: list[str] | None = None
) -> tuple[bool, str]:
    tokens = token_candidates or _position_token_ids(pos)
    wallet = _max_wallet_balance(*tokens)
    if wallet + 1e-9 >= _MIN_POSITION_SHARES:
        return True, f"wallet_balance={wallet:.4f}"

    open_sell = _open_sell_size_for_tokens(*tokens)
    if open_sell + 1e-9 >= _MIN_POSITION_SHARES:
        return True, f"open_sell={open_sell:.4f}"

    sell_id = str(pos["underdog_order_id"] or "").strip()
    if sell_id:
        order = _fetch_order_optional(sell_id)
        if order is not None:
            status = str(order.get("status") or "").upper()
            if status == "LIVE":
                remaining = float(order.get("original_size") or 0) - float(
                    order.get("size_matched") or 0
                )
                if remaining + 1e-9 >= _MIN_POSITION_SHARES:
                    return True, f"sell_order_live={remaining:.4f}"

    return False, "no_wallet_or_resting_sell"


def _reconcile_dog_live_positions(
    conn: Any, client: httpx.Client, args: argparse.Namespace
) -> None:
    if not args.live:
        return
    closed = 0
    kept = 0
    for pos in list_open_dog_positions(conn):
        slug = str(pos["market_slug"])
        _, token_candidates = _refresh_position_tokens(client, pos)
        active, reason = _position_has_open_exposure(
            pos, token_candidates=token_candidates
        )
        if active:
            kept += 1
            if args.verbose:
                print(f"reconcile keep {slug}: {reason}")
            continue
        close_live_position(
            conn,
            market_slug=slug,
            note_append=f"reconciled_closed:{reason}",
        )
        closed += 1
        print(f"{utc_now_iso()} reconciled closed {slug}: {reason}")
    if closed or (kept and args.verbose):
        print(
            f"{utc_now_iso()} reconcile done: kept={kept} closed={closed} "
            f"(checked wallet + open sells)"
        )


def _position_needs_resting_sell(pos: Any) -> bool:
    contracts = float(pos["contracts"])
    if _open_sell_size_for_tokens(*_position_token_ids(pos)) + 1e-9 >= contracts:
        return False

    sell_id = str(pos["underdog_order_id"] or "").strip()
    if not sell_id:
        return True
    try:
        return not _sell_order_is_resting(sell_id)
    except Exception:
        return True


def _retry_pending_dog_sells(conn: Any, args: argparse.Namespace) -> None:
    if not args.live:
        return
    for pos in list_open_dog_positions(conn):
        if not _position_needs_resting_sell(pos):
            continue
        slug = str(pos["market_slug"])
        sell_id = str(pos["underdog_order_id"] or "").strip()
        if sell_id and args.verbose:
            try:
                status = _fetch_order(sell_id).get("status")
            except Exception:
                status = "unknown"
            print(f"replace non-resting sell for {slug}: prior={sell_id} status={status}")
        pos = get_live_position(conn, slug)
        if pos is None:
            continue
        try:
            with httpx.Client(timeout=20.0) as http_client:
                fresh, _ = _refresh_position_tokens(http_client, pos)
                if fresh is None:
                    if args.verbose:
                        print(
                            f"skip sell repair {slug}: market closed on Gamma "
                            "(settle in Polymarket UI)"
                        )
                    continue
                clear_live_position_sell(conn, slug)
                pos = get_live_position(conn, slug)
                if pos is None:
                    continue
                _complete_pending_dog_sell(
                    conn, pos, args=args, http_client=http_client
                )
        except Exception as exc:
            print(f"{utc_now_iso()} pending sell failed for {slug}: {exc!r}")


def _post_sell_limit_when_ready(
    *,
    token_id: str,
    contracts: float,
    price: float,
    settle_timeout: float,
) -> tuple[str, float]:
    target = _quantize_order_shares(contracts)
    sell_size = _wait_for_token_settlement(
        token_id, min_shares=target, timeout_seconds=settle_timeout
    )
    if sell_size + 1e-9 < target:
        raise RuntimeError(
            f"token {token_id} has {sell_size:.4f} shares available, need {target:.4f} to sell"
        )

    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            order_id = _post_sell_limit_verified(
                token_id=token_id, contracts=sell_size, price=price
            )
            return order_id, sell_size
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if "not enough balance" not in msg and "allowance" not in msg:
                raise
            time.sleep(1.0 + attempt * 0.5)
            sell_size = _wait_for_token_settlement(
                token_id, min_shares=target, timeout_seconds=3.0
            )
            if sell_size + 1e-9 < target:
                continue
    raise RuntimeError(
        f"sell failed after settlement wait: target={target:.4f}, "
        f"available={sell_size:.4f}"
    ) from last_exc


def _complete_pending_dog_sell(
    conn: Any,
    pos: Any,
    *,
    args: argparse.Namespace,
    verbose_slug: str | None = None,
    http_client: httpx.Client | None = None,
) -> bool:
    slug = str(pos["market_slug"])
    with httpx.Client(timeout=20.0) as owned_client:
        client = http_client or owned_client
        fresh_market, token_candidates = _refresh_position_tokens(client, pos)
        if fresh_market is None:
            raise RuntimeError(
                f"{slug}: market closed or inactive on Gamma — "
                "cannot place a CLOB sell (redeem/settle in Polymarket UI)"
            )
        token_id, available = _resolve_sell_token_for_position(
            pos, token_candidates=token_candidates
        )
        if not token_id:
            raise RuntimeError(f"{slug}: no token id to sell")
        if not _orderbook_exists(client, token_id):
            raise RuntimeError(f"{slug}: no CLOB orderbook for token {token_id}")
    target = _quantize_order_shares(min(float(pos["contracts"]), available))
    if target < 0.01:
        raise RuntimeError(
            f"{slug}: wallet has {available:.4f} shares on {token_id}, "
            f"need at least 0.01 to place sell"
        )
    stored_token = str(pos["underdog_token_id"] or "").strip()
    if token_id != stored_token:
        update_live_position_underdog_token(
            conn,
            market_slug=slug,
            underdog_token_id=token_id,
            contracts=target,
            note_append=f"reconciled_sell_token from {stored_token or 'none'}",
        )
        if args.verbose:
            print(
                f"reconciled {slug}: sell token {token_id} "
                f"(db had {stored_token}, wallet {available:.4f} shares)"
            )
    price = float(pos["underdog_limit_price"])
    settle_timeout = max(args.post_buy_delay_seconds + 12.0, 15.0)
    sell_order_id, sell_shares = _post_sell_limit_when_ready(
        token_id=token_id,
        contracts=target,
        price=price,
        settle_timeout=settle_timeout,
    )
    update_live_position_sell(
        conn,
        market_slug=slug,
        contracts=sell_shares,
        underdog_order_id=sell_order_id,
        note_append=(
            f"sell_placed={sell_order_id}; sell_shares={sell_shares:.4f}; "
            f"matched_buy_shares={target:.4f}"
        ),
    )
    label = verbose_slug or slug
    print(
        f"LIVE sell completed {label}: dog_sell_order={sell_order_id}, "
        f"sell_shares={sell_shares:.4f} (bought {target:.4f})"
    )
    return True


def _post_buy_fok_usdc(*, token_id: str, usdc_amount: float, limit_price: float) -> str:
    """FOK buy by USDC budget; share-sized limit FOK fails CLOB decimal rules at some prices."""
    from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType

    client = get_authed_client()
    order_args = MarketOrderArgsV2(
        token_id=token_id,
        amount=_quantize_usdc(usdc_amount),
        side="BUY",
        price=float(limit_price),
    )
    signed = client.create_market_order(order_args)
    resp = client.post_order(signed, order_type=OrderType.FOK)
    return _extract_order_id(resp)


def _order_matched_shares(order: Any) -> float:
    if not isinstance(order, dict):
        return 0.0
    raw = order.get("size_matched")
    if raw is None:
        raw = order.get("sizeMatched", "0")
    return float(raw or 0)


def _wait_for_buy_fill(order_id: str, *, timeout_seconds: float) -> tuple[float, str]:
    client = get_authed_client()
    deadline = time.monotonic() + timeout_seconds
    last: Any = None
    while time.monotonic() < deadline:
        last = client.get_order(order_id)
        matched = _order_matched_shares(last)
        if matched > 1e-9:
            return matched, _order_asset_id(last)
        status = str((last or {}).get("status") or "").upper()
        if status in {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}:
            break
        time.sleep(0.5)
    matched = _order_matched_shares(last)
    if matched > 1e-9:
        return matched, _order_asset_id(last)
    raise RuntimeError(
        f"buy order {order_id} did not fill: status={(last or {}).get('status')!r}, "
        f"size_matched={matched}"
    )


def _post_sell_limit(*, token_id: str, contracts: float, price: float) -> str:
    from py_clob_client_v2.clob_types import OrderArgs, OrderType

    client = get_authed_client()
    order_args = OrderArgs(
        token_id=token_id,
        price=float(price),
        size=_quantize_order_shares(contracts),
        side="SELL",
    )
    signed = client.create_order(order_args)
    resp = client.post_order(signed, order_type=OrderType.GTC)
    return _extract_order_id(resp)


def _post_buy_limit(*, token_id: str, shares: float, price: float, order_type: Any = None) -> str:
    from py_clob_client_v2.clob_types import OrderArgs, OrderType

    client = get_authed_client()
    if order_type is None:
        order_type = OrderType.GTC
    order_args = OrderArgs(
        token_id=token_id,
        price=float(price),
        size=_quantize_order_shares(shares),
        side="BUY",
    )
    signed = client.create_order(order_args)
    resp = client.post_order(signed, order_type=order_type)
    return _extract_order_id(resp)


def _split_complete_sets(
    *,
    condition_id: str,
    contracts: float,
    rpc_url: str,
    split_mode: str,
    wait_timeout_seconds: float,
) -> str:
    if split_mode == "relayer":
        from .relayer import split_complete_sets_gasless

        return split_complete_sets_gasless(
            condition_id=condition_id,
            contracts=contracts,
            wait_timeout_seconds=wait_timeout_seconds,
        )

    from web3 import Web3

    from .ctf import condition_id_bytes, dollars_to_pusd, submit_split_via_safe

    creds_service = keychain_service()
    safe_address = funder_address(service=creds_service)
    if not safe_address:
        raise RuntimeError(
            "Live split requires `funder_address` for the tennis-lab wallet. "
            "Store it with `uv run tennis-lab-setup-creds` or set "
            "TENNIS_LAB_FUNDER_ADDRESS."
        )

    w3 = Web3(Web3.HTTPProvider(rpc_url))
    if not w3.is_connected():
        raise RuntimeError(f"Polygon RPC unreachable: {rpc_url}")

    tx_hash = submit_split_via_safe(
        w3=w3,
        safe_address=safe_address,
        eoa_private_key=wallet_private_key(service=creds_service),
        condition_id=condition_id_bytes(condition_id),
        amount_pusd_base=dollars_to_pusd(contracts),
    )
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)
    if receipt["status"] != 1:
        raise RuntimeError(f"splitPosition reverted: tx_hash={tx_hash}")
    return tx_hash


def _rpc_url(args: argparse.Namespace) -> str:
    rpc_url = args.rpc_url or os.environ.get(DEFAULT_RPC_ENV) or os.environ.get(FALLBACK_RPC_ENV)
    if not rpc_url:
        raise RuntimeError(
            f"Missing Polygon RPC URL. Pass --rpc-url or set {DEFAULT_RPC_ENV}."
        )
    return rpc_url


def _parse_market_start(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _minutes_until_start(raw: str | None) -> float | None:
    start = _parse_market_start(raw)
    if start is None:
        return None
    return (start - datetime.now(timezone.utc)).total_seconds() / 60.0


def _in_dog_entry_window(market_start_time: str | None, args: argparse.Namespace) -> tuple[bool, str]:
    minutes = _minutes_until_start(market_start_time)
    if minutes is None:
        return False, "missing_or_invalid_game_start_time"
    if minutes > args.dog_entry_start_minutes_before_start:
        return False, f"too_early:{minutes:.1f}m_until_start"
    if minutes < args.dog_entry_end_minutes_before_start:
        return False, f"too_late:{minutes:.1f}m_until_start"
    return True, f"{minutes:.1f}m_until_start"


def _is_pre_match(market_start_time: str | None) -> tuple[bool, str]:
    minutes = _minutes_until_start(market_start_time)
    if minutes is None:
        return False, "missing_or_invalid_game_start_time"
    if minutes <= 0:
        return False, f"match_already_started:{minutes:.1f}m_until_start"
    return True, f"{minutes:.1f}m_until_start"


def live_once(args: argparse.Namespace) -> None:
    if args.max_contracts_per_market <= 0:
        raise ValueError("--max-contracts-per-market must be positive")
    if args.max_contracts_per_market > 5:
        raise ValueError("hard guardrail: max contracts per market cannot exceed 5")
    if args.max_spend_per_market <= 0:
        raise ValueError("--max-spend-per-market must be positive")
    if args.max_spend_per_market > 5:
        raise ValueError("hard guardrail: max spend per market cannot exceed $5")
    if args.min_buy_spend <= 0 or args.min_buy_spend > args.max_spend_per_market:
        raise ValueError("--min-buy-spend must be positive and <= --max-spend-per-market")
    if args.dog_take_profit_target <= 0 or args.dog_take_profit_target >= 1:
        raise ValueError("--dog-take-profit-target must be between 0 and 1")
    if args.dog_max_entry_price <= 0 or args.dog_max_entry_price >= args.dog_take_profit_target:
        raise ValueError("--dog-max-entry-price must be positive and below --dog-take-profit-target")
    if args.dog_entry_end_minutes_before_start < 0:
        raise ValueError("--dog-entry-end-minutes-before-start cannot be negative")
    if args.dog_entry_start_minutes_before_start <= args.dog_entry_end_minutes_before_start:
        raise ValueError(
            "--dog-entry-start-minutes-before-start must be greater than "
            "--dog-entry-end-minutes-before-start"
        )
    if args.live and not args.i_understand_live_trading:
        raise RuntimeError("live mode requires --i-understand-live-trading")

    if args.live:
        assert_wallet_isolation(strategy=args.strategy)

    trading_svc = select_trading_keychain_service(strategy=args.strategy)

    contracts = float(args.max_contracts_per_market)
    timeout = httpx.Timeout(args.timeout_seconds)
    with trading_keychain(trading_svc), httpx.Client(timeout=timeout) as client, session(
        args.db
    ) as conn:
        if args.live:
            print(f"{utc_now_iso()} {describe_trading_wallet()}")

        markets = list_live_tennis_match_markets(
            client,
            min_volume=args.min_volume,
            limit_pages=args.gamma_pages,
        )
        print(f"{utc_now_iso()} discovered {len(markets)} live tennis match markets")

        if args.strategy == "dog-take-profit":
            _reconcile_dog_live_positions(conn, client, args)
            _retry_pending_dog_sells(conn, args)

        for market in markets[: args.max_markets or None]:
            existing = get_live_position(conn, market.slug)
            if existing is not None:
                if args.strategy == "dog-take-profit" and args.live:
                    if _position_needs_resting_sell(existing):
                        sell_id = str(existing["underdog_order_id"] or "").strip()
                        if sell_id and args.verbose:
                            try:
                                st = _fetch_order(sell_id).get("status")
                            except Exception:
                                st = "unknown"
                            print(
                                f"replace non-resting sell for {market.slug}: "
                                f"prior={sell_id} status={st}"
                            )
                        clear_live_position_sell(conn, market.slug)
                        existing = get_live_position(conn, market.slug)
                        if existing is not None:
                            try:
                                _complete_pending_dog_sell(conn, existing, args=args)
                            except Exception as exc:
                                print(
                                    f"{utc_now_iso()} pending sell failed for "
                                    f"{market.slug}: {exc!r}"
                                )
                    elif args.verbose:
                        print(f"skip {market.slug}: open_position")
                elif args.verbose:
                    print(f"skip {market.slug}: open_position")
                continue
            if args.max_volume > 0 and market.volume > args.max_volume:
                if args.verbose:
                    print(f"skip {market.slug}: volume_too_high:{market.volume:.2f}")
                continue

            captured_at = utc_now_iso()
            upsert_market(conn, market, seen_at=captured_at)
            if args.strategy == "dog-take-profit":
                in_window, window_note = _in_dog_entry_window(market.game_start_time, args)
                if not in_window:
                    if args.verbose:
                        print(f"skip {market.slug}: {window_note}")
                    continue
            elif args.require_pre_match:
                is_pre_match, pre_match_note = _is_pre_match(market.game_start_time)
                if not is_pre_match:
                    if args.verbose:
                        print(f"skip {market.slug}: {pre_match_note}")
                    continue

            try:
                book_a = fetch_order_book(client, market.token_a)
                book_b = fetch_order_book(client, market.token_b)
            except httpx.HTTPError as exc:
                if args.verbose:
                    print(f"skip {market.slug}: order_book_unavailable:{type(exc).__name__}")
                continue

            if args.strategy == "dog-take-profit":

                decision = choose_dog_take_profit(
                    market,
                    book_a=book_a,
                    book_b=book_b,
                    max_spend=args.max_spend_per_market,
                    max_entry_price=args.dog_max_entry_price,
                    sell_target_price=args.dog_take_profit_target,
                    min_order_spend=args.min_buy_spend,
                )
                if not decision.should_open:
                    if args.verbose:
                        print(f"skip {market.slug}: {decision.note}")
                    continue

                assert decision.underdog_token_id is not None
                assert decision.underdog_label is not None
                assert decision.favorite_label is not None
                assert decision.favorite_token_id is not None
                assert decision.buy_limit_price is not None
                assert decision.sell_limit_price is not None
                assert decision.shares is not None
                assert decision.spend is not None
                assert decision.underdog_ask is not None

                worst_case_spend = decision.shares * decision.buy_limit_price
                if worst_case_spend > args.max_spend_per_market + 1e-9:
                    raise RuntimeError(
                        f"internal guardrail violated: worst_case_spend={worst_case_spend:.2f}"
                    )

                buy_usdc = _dog_fok_usdc_budget(
                    max_spend=args.max_spend_per_market,
                    estimated_spend=decision.spend,
                )
                print(
                    f"candidate {market.slug}: BUY underdog {decision.underdog_label} "
                    f"~{decision.shares:.2f} shares (${buy_usdc:.2f} USDC FOK) "
                    f"@ limit {decision.buy_limit_price:.3f}; "
                    f"then SELL @ {decision.sell_limit_price:.3f} "
                    f"(ask {decision.underdog_ask:.3f}, est spend ${decision.spend:.2f}, "
                    f"limit-cap ${worst_case_spend:.2f}, volume ${market.volume:,.0f}, "
                    f"{window_note})"
                )

                if not args.live:
                    print(
                        "DRY RUN only. Add --live --i-understand-live-trading to submit "
                        f"using Keychain service `{keychain_service()}`."
                    )
                    return

                if not args.skip_balance_check:
                    balance = collateral_balance()
                    if balance + 1e-9 < buy_usdc:
                        raise RuntimeError(
                            f"insufficient collateral: need ${buy_usdc:.2f} pUSD, "
                            f"wallet has ${balance:.2f}"
                        )
                elif args.verbose:
                    print("skip local balance check; CLOB will validate funder collateral")

                buy_order_id = _post_buy_fok_usdc(
                    token_id=decision.underdog_token_id,
                    usdc_amount=buy_usdc,
                    limit_price=decision.buy_limit_price,
                )
                fill_timeout = max(args.post_buy_delay_seconds + 12.0, 15.0)
                filled_raw, buy_asset_id = _wait_for_buy_fill(
                    buy_order_id, timeout_seconds=fill_timeout
                )
                filled_shares = _quantize_order_shares(filled_raw)
                sell_token_id = buy_asset_id or decision.underdog_token_id
                if buy_asset_id and buy_asset_id != decision.underdog_token_id:
                    print(
                        f"buy filled on token {buy_asset_id} "
                        f"(gamma underdog id {decision.underdog_token_id})"
                    )
                if args.verbose and abs(filled_shares - decision.shares) > 0.01:
                    print(
                        f"buy fill size {filled_shares:.2f} shares "
                        f"(planned {decision.shares:.4f}, budget ${buy_usdc:.2f})"
                    )

                insert_live_position(
                    conn,
                    market_slug=market.slug,
                    contracts=filled_shares,
                    split_tx_hash=None,
                    favorite_label=decision.favorite_label,
                    favorite_token_id=decision.favorite_token_id,
                    favorite_limit_price=0.0,
                    favorite_order_id=None,
                    underdog_label=decision.underdog_label,
                    underdog_token_id=sell_token_id,
                    underdog_limit_price=decision.sell_limit_price,
                    underdog_order_id=None,
                    note=(
                        f"live dog-take-profit via service={keychain_service()}; "
                        f"buy_order={buy_order_id}; buy_limit={decision.buy_limit_price:.3f}; "
                        f"buy_filled_shares={filled_shares:.4f}; buy_usdc={buy_usdc:.2f}; "
                        f"sell_target={decision.sell_limit_price:.3f}; "
                        f"max_spend={args.max_spend_per_market:.2f}; {window_note}; "
                        f"{decision.note}"
                    ),
                )

                with httpx.Client(timeout=20.0) as http_client:
                    if not _orderbook_exists(http_client, sell_token_id):
                        raise RuntimeError(
                            f"{market.slug}: no CLOB orderbook for token {sell_token_id}"
                        )
                settle_timeout = max(args.post_buy_delay_seconds + 12.0, 15.0)
                sell_order_id, sell_shares = _post_sell_limit_when_ready(
                    token_id=sell_token_id,
                    contracts=filled_shares,
                    price=decision.sell_limit_price,
                    settle_timeout=settle_timeout,
                )
                if not _sell_order_is_resting(sell_order_id):
                    raise RuntimeError(
                        f"sell order {sell_order_id} failed verification after submit"
                    )
                update_live_position_sell(
                    conn,
                    market_slug=market.slug,
                    contracts=sell_shares,
                    underdog_order_id=sell_order_id,
                    note_append=f"sell_shares={sell_shares:.4f}; sell_status=LIVE",
                )
                if abs(sell_shares - filled_shares) > 0.01:
                    raise RuntimeError(
                        f"sell size {sell_shares:.4f} != buy fill {filled_shares:.4f}"
                    )
                print(
                    f"LIVE submitted {market.slug}: dog_buy_order={buy_order_id}, "
                    f"dog_sell_order={sell_order_id}, "
                    f"shares={sell_shares:.4f} (buy_usdc=${buy_usdc:.2f})"
                )
                return

            if args.strategy in ("buy-favorite-hold", "best-buckets-hold"):
                if args.strategy == "best-buckets-hold":
                    bucket_decision = choose_best_bucket_hold(
                        market,
                        book_a=book_a,
                        book_b=book_b,
                        max_spend=args.max_spend_per_market,
                        min_order_spend=args.min_buy_spend,
                    )
                    if not bucket_decision.should_open:
                        if args.verbose:
                            print(f"skip {market.slug}: {bucket_decision.note}")
                        continue
                    assert bucket_decision.target_ask is not None
                    assert bucket_decision.limit_price is not None
                    assert bucket_decision.shares is not None
                    assert bucket_decision.spend is not None
                    decision_side = bucket_decision.target_side or ""
                    decision_label = bucket_decision.target_label or ""
                    decision_token_id = bucket_decision.target_token_id or ""
                    decision_ask = bucket_decision.target_ask
                    decision_limit = bucket_decision.limit_price
                    decision_shares = bucket_decision.shares
                    decision_spend = bucket_decision.spend
                    decision_rule = bucket_decision.rule_name or ""
                    favorite_label = bucket_decision.favorite_label or ""
                    favorite_token_id = bucket_decision.favorite_token_id or ""
                    underdog_label = bucket_decision.underdog_label or ""
                    underdog_token_id = bucket_decision.underdog_token_id or ""
                    decision_note = bucket_decision.note
                else:
                    decision = choose_buy_favorite_hold(
                        market,
                        book_a=book_a,
                        book_b=book_b,
                        max_spend=args.max_spend_per_market,
                        min_favorite_price=args.buy_favorite_min_price,
                        max_favorite_price=args.buy_favorite_max_price,
                        min_order_spend=args.min_buy_spend,
                    )
                    if not decision.should_open:
                        if args.verbose:
                            print(f"skip {market.slug}: {decision.note}")
                        continue
                    assert decision.favorite_ask is not None
                    assert decision.shares is not None
                    assert decision.spend is not None
                    decision_side = "favorite"
                    decision_label = decision.favorite_label or ""
                    decision_token_id = decision.favorite_token_id or ""
                    decision_ask = decision.favorite_ask
                    decision_limit = args.buy_favorite_max_price
                    decision_shares = decision.shares
                    decision_spend = decision.spend
                    decision_rule = (
                        f"favorite:{args.buy_favorite_min_price:.2f}-"
                        f"{args.buy_favorite_max_price:.2f}"
                    )
                    favorite_label = decision.favorite_label or ""
                    favorite_token_id = decision.favorite_token_id or ""
                    underdog_label = decision.underdog_label or ""
                    underdog_token_id = decision.underdog_token_id or ""
                    decision_note = decision.note

                worst_case_spend = decision_shares * decision_limit
                if worst_case_spend > args.max_spend_per_market + 1e-9:
                    raise RuntimeError(
                        f"internal guardrail violated: worst_case_spend={worst_case_spend:.2f}"
                    )

                buy_usdc = _dog_fok_usdc_budget(
                    max_spend=args.max_spend_per_market,
                    estimated_spend=decision_spend,
                )
                print(
                    f"candidate {market.slug}: BUY {decision_side} {decision_label} "
                    f"~{decision_shares:.2f} shares (${buy_usdc:.2f} USDC FOK) "
                    f"@ limit {decision_limit:.3f} "
                    f"(ask {decision_ask:.3f}, est spend ${decision_spend:.2f}, "
                    f"limit-cap ${worst_case_spend:.2f}, volume ${market.volume:,.0f})"
                )

                if not args.live:
                    print(
                        "DRY RUN only. Add --live --i-understand-live-trading to submit "
                        f"using Keychain service `{keychain_service()}`."
                    )
                    return

                if not args.skip_balance_check:
                    balance = collateral_balance()
                    if balance + 1e-9 < buy_usdc:
                        raise RuntimeError(
                            f"insufficient collateral on {trading_svc!r}: "
                            f"need ${buy_usdc:.2f} pUSD, wallet has ${balance:.2f}. "
                            f"Deposit to the buckets Polymarket account "
                            f"({describe_trading_wallet()})."
                        )
                elif args.verbose:
                    print("skip local balance check; CLOB will validate funder collateral")

                buy_order_id = _post_buy_fok_usdc(
                    token_id=decision_token_id,
                    usdc_amount=buy_usdc,
                    limit_price=decision_limit,
                )
                fill_timeout = max(args.post_buy_delay_seconds + 12.0, 15.0)
                filled_raw, buy_asset_id = _wait_for_buy_fill(
                    buy_order_id, timeout_seconds=fill_timeout
                )
                filled_shares = _quantize_order_shares(filled_raw)
                position_token_id = buy_asset_id or decision_token_id
                if buy_asset_id and buy_asset_id != decision_token_id and args.verbose:
                    print(
                        f"buy filled on token {buy_asset_id} "
                        f"(gamma {decision_side} id {decision_token_id})"
                    )
                if args.verbose and abs(filled_shares - decision_shares) > 0.01:
                    print(
                        f"buy fill size {filled_shares:.2f} shares "
                        f"(planned {decision_shares:.4f}, budget ${buy_usdc:.2f})"
                    )

                insert_live_position(
                    conn,
                    market_slug=market.slug,
                    contracts=filled_shares,
                    split_tx_hash=None,
                    favorite_label=favorite_label,
                    favorite_token_id=favorite_token_id,
                    favorite_limit_price=decision_limit if decision_side == "favorite" else 0.0,
                    favorite_order_id=(
                        buy_order_id if decision_side == "favorite" else None
                    ),
                    underdog_label=underdog_label,
                    underdog_token_id=position_token_id,
                    underdog_limit_price=decision_limit if decision_side == "underdog" else 0.0,
                    underdog_order_id=(
                        buy_order_id if decision_side == "underdog" else None
                    ),
                    note=(
                        f"live {args.strategy} via service={keychain_service()}; "
                        f"trading={trading_svc}; rule={decision_rule}; side={decision_side}; "
                        f"buy_filled_shares={filled_shares:.4f}; buy_usdc={buy_usdc:.2f}; "
                        f"max_spend={args.max_spend_per_market:.2f}; {decision_note}"
                    ),
                )
                print(
                    f"LIVE submitted {market.slug}: {decision_side}_buy_order={buy_order_id}, "
                    f"shares={filled_shares:.4f} (buy_usdc=${buy_usdc:.2f})"
                )
                return

            decision = choose_entry(
                market,
                book_a=book_a,
                book_b=book_b,
                paper_shares=contracts,
                max_favorite=args.max_favorite,
                max_favorite_slippage=args.max_favorite_slippage,
            )
            if not decision.should_open:
                if args.verbose:
                    print(f"skip {market.slug}: {decision.note}")
                continue

            if not market.condition_id:
                raise RuntimeError(f"market {market.slug} has no conditionId")
            assert decision.favorite_fill is not None
            assert decision.favorite_fill.worst_price is not None
            favorite_price = decision.favorite_fill.worst_price

            print(
                f"candidate {market.slug}: split {contracts:g} complete sets, "
                f"sell favorite {decision.favorite_label} @ {favorite_price:.3f}, "
                f"sell underdog {decision.underdog_label} @ {args.underdog_target:.3f}"
            )

            if not args.live:
                print(
                    "DRY RUN only. Add --live --i-understand-live-trading to submit "
                    f"using Keychain service `{keychain_service()}`."
                )
                return

            if not args.skip_balance_check:
                balance = collateral_balance()
                if balance + 1e-9 < contracts:
                    raise RuntimeError(
                        f"insufficient collateral: need ${contracts:.2f} pUSD, "
                        f"wallet has ${balance:.2f}"
                    )

            split_hash = _split_complete_sets(
                condition_id=market.condition_id,
                contracts=contracts,
                rpc_url=_rpc_url(args) if args.split_mode == "onchain" else "",
                split_mode=args.split_mode,
                wait_timeout_seconds=args.relayer_wait_timeout_seconds,
            )
            # Give CLOB a moment to reflect the freshly minted outcome-token balances.
            time.sleep(args.post_split_delay_seconds)
            favorite_order_id = _post_sell_limit(
                token_id=decision.favorite_token_id or "",
                contracts=contracts,
                price=favorite_price,
            )
            underdog_order_id = _post_sell_limit(
                token_id=decision.underdog_token_id or "",
                contracts=contracts,
                price=args.underdog_target,
            )
            insert_live_position(
                conn,
                market_slug=market.slug,
                contracts=contracts,
                split_tx_hash=split_hash,
                favorite_label=decision.favorite_label or "",
                favorite_token_id=decision.favorite_token_id or "",
                favorite_limit_price=favorite_price,
                favorite_order_id=favorite_order_id,
                underdog_label=decision.underdog_label or "",
                underdog_token_id=decision.underdog_token_id or "",
                underdog_limit_price=args.underdog_target,
                underdog_order_id=underdog_order_id,
                note=(
                    f"live split strategy via service={keychain_service()}; "
                    f"paper_note={decision.note}"
                ),
            )
            print(
                f"LIVE submitted {market.slug}: split_tx={split_hash}, "
                f"favorite_order={favorite_order_id}, underdog_order={underdog_order_id}"
            )
            return

        print(f"{utc_now_iso()} no eligible live entry found")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Live-gated tennis split strategy runner. Dry-run by default."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--strategy",
        choices=("split-exit", "buy-favorite-hold", "best-buckets-hold", "dog-take-profit"),
        default="split-exit",
    )
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--i-understand-live-trading", action="store_true")
    parser.add_argument(
        "--skip-balance-check",
        action="store_true",
        help="Skip local pUSD balance precheck and let CLOB validate the configured funder.",
    )
    parser.add_argument(
        "--require-pre-match",
        action="store_true",
        help="Skip markets whose scheduled start time has already passed.",
    )
    parser.add_argument("--split-mode", choices=("relayer", "onchain"), default="relayer")
    parser.add_argument("--rpc-url")
    parser.add_argument("--max-contracts-per-market", type=float, default=5.0)
    parser.add_argument("--max-spend-per-market", type=float, default=5.0)
    parser.add_argument("--min-buy-spend", type=float, default=4.5)
    parser.add_argument("--min-volume", type=float, default=100_000.0)
    parser.add_argument("--max-volume", type=float, default=0.0)
    parser.add_argument("--max-favorite", type=float, default=0.80)
    parser.add_argument("--buy-favorite-min-price", type=float, default=0.70)
    parser.add_argument("--buy-favorite-max-price", type=float, default=0.75)
    parser.add_argument("--underdog-target", type=float, default=0.70)
    parser.add_argument("--dog-max-entry-price", type=float, default=0.47)
    parser.add_argument("--dog-take-profit-target", type=float, default=0.50)
    parser.add_argument("--dog-entry-start-minutes-before-start", type=float, default=60.0)
    parser.add_argument("--dog-entry-end-minutes-before-start", type=float, default=0.0)
    parser.add_argument("--max-favorite-slippage", type=float, default=0.03)
    parser.add_argument("--max-markets", type=int, default=0)
    parser.add_argument("--gamma-pages", type=int, default=4)
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    parser.add_argument("--once", action="store_true", help="Run one live scan and exit.")
    parser.add_argument("--poll-seconds", type=float, default=30.0)
    parser.add_argument("--duration-minutes", type=float, default=0.0)
    parser.add_argument("--post-split-delay-seconds", type=float, default=2.0)
    parser.add_argument("--post-buy-delay-seconds", type=float, default=2.0)
    parser.add_argument("--relayer-wait-timeout-seconds", type=float, default=120.0)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.once or args.duration_minutes <= 0:
        live_once(args)
        return

    deadline = time.monotonic() + args.duration_minutes * 60.0
    while time.monotonic() < deadline:
        try:
            live_once(args)
        except Exception as exc:  # noqa: BLE001
            print(f"{utc_now_iso()} live cycle failed: {type(exc).__name__}: {exc}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(args.poll_seconds, remaining))


if __name__ == "__main__":
    main()
