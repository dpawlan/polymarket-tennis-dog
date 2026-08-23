from __future__ import annotations

import argparse
import time
from pathlib import Path

import httpx

from .match_state import (
    build_match_state,
    fetch_live_matches,
    match_live_match,
    resolve_api_key,
)
from .polymarket import (
    Market,
    fetch_order_book,
    list_live_tennis_match_markets,
    utc_now_iso,
)
from .storage import (
    get_position,
    insert_book_snapshot,
    insert_match_state_snapshot,
    insert_position,
    mark_underdog_sold,
    session,
    touch_position,
    upsert_market,
)
from .strategy import choose_entry, estimate_sell_fill

DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "tennis_lab.sqlite"


def _book_for_label(market: Market, label: str, book_a, book_b):
    if label == market.outcome_a:
        return book_a
    if label == market.outcome_b:
        return book_b
    raise ValueError(f"unknown label {label!r} for {market.slug}")


def collect_once(args: argparse.Namespace) -> None:
    timeout = httpx.Timeout(args.timeout_seconds)
    headers = {"User-Agent": "polymarket-tennis-lab/0.1 paper-collector"}
    with httpx.Client(timeout=timeout, headers=headers) as client, session(args.db) as conn:
        try:
            markets = list_live_tennis_match_markets(
                client,
                min_volume=args.min_volume,
                limit_pages=args.gamma_pages,
            )
        except httpx.HTTPError as exc:
            print(f"{utc_now_iso()} cycle skipped: market discovery failed: {exc}")
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 403
                and args.discovery_backoff_seconds > 0
            ):
                time.sleep(args.discovery_backoff_seconds)
            return
        print(f"{utc_now_iso()} discovered {len(markets)} live tennis match markets")

        opened = 0
        updated = 0
        skipped = 0
        captured_at = utc_now_iso()

        # Observe-only live match-state enrichment. One Live Tennis API call per
        # cycle (free tier: 30/min, 100/day); any failure is logged and the
        # cycle proceeds on book data alone — match state never gates trading.
        live_matches: list[dict] = []
        match_state_api_key = ""
        if args.with_match_state:
            match_state_api_key = resolve_api_key(args.match_state_api_key)
            if not match_state_api_key:
                print(
                    f"{utc_now_iso()} match-state disabled: no API key "
                    "(set LIVETENNIS_API_KEY or --match-state-api-key)"
                )
            else:
                try:
                    live_matches = fetch_live_matches(
                        client, api_key=match_state_api_key
                    )
                    print(
                        f"{utc_now_iso()} match-state: {len(live_matches)} live matches"
                    )
                except (httpx.HTTPError, RuntimeError) as exc:
                    print(f"{utc_now_iso()} match-state fetch failed: {exc}")
                    live_matches = []

        for market in markets[: args.max_markets or None]:
            upsert_market(conn, market, seen_at=captured_at)
            try:
                book_a = fetch_order_book(client, market.token_a)
                book_b = fetch_order_book(client, market.token_b)
            except httpx.HTTPError as exc:
                skipped += 1
                print(f"skip {market.slug}: book fetch failed: {exc}")
                continue

            insert_book_snapshot(
                conn,
                market_slug=market.slug,
                token_label=market.outcome_a,
                book=book_a,
                captured_at=captured_at,
            )
            insert_book_snapshot(
                conn,
                market_slug=market.slug,
                token_label=market.outcome_b,
                book=book_b,
                captured_at=captured_at,
            )

            if live_matches:
                link = match_live_match(
                    market,
                    live_matches,
                    threshold=args.match_state_min_confidence,
                )
                if link is not None:
                    state = build_match_state(market, link)
                    insert_match_state_snapshot(
                        conn,
                        market_slug=market.slug,
                        state=state,
                        captured_at=captured_at,
                    )
                    if args.verbose:
                        bp = {True: "BP", False: "-", None: "?"}[state.break_point]
                        print(
                            f"match-state {market.slug}: "
                            f"sets={state.sets_a}-{state.sets_b} "
                            f"server={state.server_label} bp={bp} "
                            f"status={state.status} conf={state.confidence}"
                        )

            position = get_position(conn, market.slug)
            if position is None:
                decision = choose_entry(
                    market,
                    book_a=book_a,
                    book_b=book_b,
                    paper_shares=args.paper_shares,
                    max_favorite=args.max_favorite,
                    max_favorite_slippage=args.max_favorite_slippage,
                )
                if not decision.should_open:
                    skipped += 1
                    if args.verbose:
                        print(f"skip {market.slug}: {decision.note}")
                    continue

                assert decision.favorite_fill is not None
                assert decision.favorite_fill.vwap is not None
                assert decision.favorite_fill.worst_price is not None
                insert_position(
                    conn,
                    market_slug=market.slug,
                    paper_shares=args.paper_shares,
                    favorite_label=decision.favorite_label or "",
                    favorite_token_id=decision.favorite_token_id or "",
                    underdog_label=decision.underdog_label or "",
                    underdog_token_id=decision.underdog_token_id or "",
                    favorite_open_bid=decision.favorite_open_bid or 0.0,
                    favorite_vwap=decision.favorite_fill.vwap,
                    favorite_worst_price=decision.favorite_fill.worst_price,
                    underdog_target=args.underdog_target,
                    note=decision.note,
                )
                opened += 1
                print(
                    f"open {market.slug}: favorite={decision.favorite_label} "
                    f"vwap={decision.favorite_fill.vwap:.3f}, "
                    f"dog={decision.underdog_label} target={args.underdog_target:.2f}"
                )
                continue

            if position["status"] != "open":
                continue

            underdog_book = _book_for_label(
                market,
                str(position["underdog_label"]),
                book_a,
                book_b,
            )
            fill = estimate_sell_fill(
                underdog_book.bids,
                shares=float(position["paper_shares"]),
                min_price=float(position["underdog_target"]),
            )
            if fill.fillable and fill.vwap is not None and fill.worst_price is not None:
                mark_underdog_sold(
                    conn,
                    market_slug=market.slug,
                    underdog_vwap=fill.vwap,
                    underdog_worst_price=fill.worst_price,
                )
                updated += 1
                print(
                    f"dog sold {market.slug}: {position['underdog_label']} "
                    f"vwap={fill.vwap:.3f}, pnl updated"
                )
            else:
                touch_position(conn, market.slug)

        print(
            f"{utc_now_iso()} cycle done: opened={opened}, "
            f"updated={updated}, skipped={skipped}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Paper collect Polymarket tennis split strategy order-book data."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--once", action="store_true", help="Run one collection cycle and exit.")
    parser.add_argument("--poll-seconds", type=float, default=30.0)
    parser.add_argument("--duration-minutes", type=float, default=0.0)
    parser.add_argument("--min-volume", type=float, default=100_000.0)
    parser.add_argument("--max-favorite", type=float, default=0.80)
    parser.add_argument("--underdog-target", type=float, default=0.70)
    parser.add_argument("--paper-shares", type=float, default=10.0)
    parser.add_argument("--max-favorite-slippage", type=float, default=0.03)
    parser.add_argument("--max-markets", type=int, default=0)
    parser.add_argument("--gamma-pages", type=int, default=4)
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    parser.add_argument("--discovery-backoff-seconds", type=float, default=300.0)
    parser.add_argument(
        "--with-match-state",
        action="store_true",
        help=(
            "Enrich each market with live match state (score/server/break-point/"
            "retirement) from the Live Tennis API. Observe-only; one API call per "
            "cycle. Requires LIVETENNIS_API_KEY or --match-state-api-key."
        ),
    )
    parser.add_argument(
        "--match-state-api-key",
        type=str,
        default=None,
        help="Live Tennis API key (overrides the LIVETENNIS_API_KEY env var).",
    )
    parser.add_argument(
        "--match-state-min-confidence",
        type=float,
        default=0.70,
        help="Minimum name-agreement score to pair a market with a live match.",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.once or args.duration_minutes <= 0:
        collect_once(args)
        return

    deadline = time.monotonic() + args.duration_minutes * 60.0
    while time.monotonic() < deadline:
        try:
            collect_once(args)
        except Exception as exc:  # noqa: BLE001
            print(f"{utc_now_iso()} cycle skipped: unexpected error: {type(exc).__name__}: {exc}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(args.poll_seconds, remaining))


if __name__ == "__main__":
    main()
