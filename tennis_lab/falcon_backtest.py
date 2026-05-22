from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import statistics
import subprocess
from dataclasses import dataclass
from typing import Any

import httpx

FALCON_URL = "https://narrative.agent.heisenberg.so/api/v2/semantic/retrieve/parameterized"
TENNIS_TAG_ID = 864
DEFAULT_TARGETS = (0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)

_VS_RE = re.compile(r"\bvs\.?\b|\bv\.\b", re.IGNORECASE)
_BAD_QUESTION_RE = re.compile(
    r"handicap|total|o/u|over|under|set\b|games|completed match|"
    r"win the|singles|champion|outright|winner\b",
    re.IGNORECASE,
)
_BAD_SLUG_RE = re.compile(
    r"first-set|set-total|match-total|handicap|completed-match",
    re.IGNORECASE,
)
_BAD_OUTCOMES = {"Yes", "No", "Over", "Under", "Over 2.5", "Under 2.5"}


@dataclass(frozen=True)
class MarketCandidate:
    slug: str
    question: str
    volume: float
    start_ts: int
    end_ts: int
    outcomes: tuple[str, str]
    token_ids: tuple[str, str]
    winner_idx: int


@dataclass(frozen=True)
class Snapshot:
    ts: int
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class EntryResult:
    slug: str
    volume: float
    fav_idx: int
    dog_idx: int
    winner_idx: int
    fav_bid_vwap: float
    fav_ask_vwap: float
    min_fav_ask_vwap: float
    max_fav_bid_vwap: float
    dog_bid_vwap: float
    dog_exit_vwap: dict[float, float | None]


@dataclass(frozen=True)
class SkipResult:
    slug: str
    reason: str


AnalysisResult = EntryResult | SkipResult


def _loads_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return value if isinstance(value, list) else []
    return []


def _float_value(raw: Any) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _timestamp(raw: Any) -> int | None:
    if not raw:
        return None
    try:
        return int(dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _is_match_winner_market(raw: dict[str, Any]) -> bool:
    question = str(raw.get("question") or "")
    slug = str(raw.get("slug") or "")
    outcomes = _loads_list(raw.get("outcomes"))
    tokens = _loads_list(raw.get("clobTokenIds"))
    return (
        len(outcomes) == 2
        and len(tokens) == 2
        and not (set(map(str, outcomes)) & _BAD_OUTCOMES)
        and bool(_VS_RE.search(question))
        and not _BAD_QUESTION_RE.search(question)
        and not _BAD_SLUG_RE.search(slug)
    )


def _falcon_key() -> str:
    return subprocess.check_output(
        [
            "security",
            "find-generic-password",
            "-a",
            "falcon_api_key",
            "-s",
            "polymarket-tennis-lab",
            "-w",
        ],
        text=True,
    ).strip()


def _levels(raw: Any) -> tuple[tuple[float, float], ...]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return ()
    levels: list[tuple[float, float]] = []
    for level in raw or []:
        try:
            price = float(level["price"])
            size = float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            levels.append((price, size))
    return tuple(levels)


def _buy_vwap(asks: tuple[tuple[float, float], ...], size: float) -> float | None:
    remaining = size
    cost = 0.0
    for price, level_size in sorted(asks):
        take = min(remaining, level_size)
        cost += take * price
        remaining -= take
        if remaining <= 1e-9:
            return cost / size
    return None


def _sell_vwap(
    bids: tuple[tuple[float, float], ...],
    size: float,
    *,
    min_price: float = 0.0,
) -> float | None:
    remaining = size
    proceeds = 0.0
    for price, level_size in sorted(bids, reverse=True):
        if price < min_price:
            break
        take = min(remaining, level_size)
        proceeds += take * price
        remaining -= take
        if remaining <= 1e-9:
            return proceeds / size
    return None


async def fetch_gamma_markets(
    client: httpx.AsyncClient,
    *,
    days_back: int,
    max_markets: int,
) -> list[MarketCandidate]:
    cutoff = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_back)).timestamp())
    markets: list[MarketCandidate] = []
    for offset in range(0, 12_000, 500):
        resp = await client.get(
            "https://gamma-api.polymarket.com/events",
            params={
                "limit": 500,
                "offset": offset,
                "tag_id": TENNIS_TAG_ID,
                "closed": "true",
            },
        )
        resp.raise_for_status()
        events = resp.json()
        if not events:
            break
        for event in events:
            for raw_market in event.get("markets") or []:
                if not isinstance(raw_market, dict) or not _is_match_winner_market(raw_market):
                    continue
                start_ts = _timestamp(raw_market.get("gameStartTime")) or _timestamp(
                    raw_market.get("createdAt")
                )
                end_ts = _timestamp(raw_market.get("endDate")) or _timestamp(
                    raw_market.get("updatedAt")
                )
                if not start_ts or not end_ts or start_ts < cutoff:
                    continue
                outcomes = [str(x) for x in _loads_list(raw_market.get("outcomes"))]
                tokens = [str(x) for x in _loads_list(raw_market.get("clobTokenIds"))]
                prices = _loads_list(raw_market.get("outcomePrices"))
                if len(prices) != 2:
                    continue
                winner_idx = 0 if _float_value(prices[0]) > _float_value(prices[1]) else 1
                markets.append(
                    MarketCandidate(
                        slug=str(raw_market.get("slug")),
                        question=str(raw_market.get("question") or ""),
                        volume=_float_value(
                            raw_market.get("volumeNum", raw_market.get("volume"))
                        ),
                        start_ts=start_ts,
                        end_ts=end_ts,
                        outcomes=(outcomes[0], outcomes[1]),
                        token_ids=(tokens[0], tokens[1]),
                        winner_idx=winner_idx,
                    )
                )
        if len(events) < 500:
            break

    unique = {market.slug: market for market in markets}.values()
    return sorted(unique, key=lambda market: (market.start_ts, market.volume), reverse=True)[
        :max_markets
    ]


async def fetch_orderbooks(
    client: httpx.AsyncClient,
    *,
    token_id: str,
    start_ms: int,
    end_ms: int,
    limit: int,
    max_snapshots: int,
) -> list[Snapshot]:
    snapshots: list[Snapshot] = []
    offset = 0
    while offset < max_snapshots:
        body = {
            "agent_id": 572,
            "params": {
                "token_id": token_id,
                "start_time": str(start_ms),
                "end_time": str(end_ms),
            },
            "pagination": {"limit": limit, "offset": offset},
            "formatter_config": {"format_type": "raw"},
        }
        try:
            resp = await client.post(FALCON_URL, json=body)
        except httpx.HTTPError:
            break
        if resp.status_code != 200:
            break
        payload = resp.json()
        results = ((payload.get("data") or {}).get("results") or [])
        for result in results:
            ts = _timestamp(result.get("timestamp"))
            if ts is None:
                continue
            snapshots.append(
                Snapshot(
                    ts=ts,
                    bids=_levels(result.get("bids")),
                    asks=_levels(result.get("asks")),
                )
            )
        if not (payload.get("pagination") or {}).get("has_more") or not results:
            break
        offset += limit
    return sorted(snapshots, key=lambda snap: snap.ts)


async def analyze_market(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    market: MarketCandidate,
    *,
    entry_delay_minutes: int,
    size: float,
    targets: tuple[float, ...],
    limit: int,
    max_snapshots: int,
) -> AnalysisResult:
    async with semaphore:
        start_ms = (market.start_ts + entry_delay_minutes * 60) * 1000
        end_ms = (market.end_ts + 3600) * 1000
        if end_ms <= start_ms:
            return SkipResult(market.slug, "invalid_time_window")
        books_a, books_b = await asyncio.gather(
            fetch_orderbooks(
                client,
                token_id=market.token_ids[0],
                start_ms=start_ms,
                end_ms=end_ms,
                limit=limit,
                max_snapshots=max_snapshots,
            ),
            fetch_orderbooks(
                client,
                token_id=market.token_ids[1],
                start_ms=start_ms,
                end_ms=end_ms,
                limit=limit,
                max_snapshots=max_snapshots,
            ),
        )
        if not books_a or not books_b:
            return SkipResult(market.slug, "missing_falcon_l2_for_one_or_both_tokens")

        entry_a = books_a[0]
        entry_b = books_b[0]
        bid_a = _sell_vwap(entry_a.bids, size)
        bid_b = _sell_vwap(entry_b.bids, size)
        ask_a = _buy_vwap(entry_a.asks, size)
        ask_b = _buy_vwap(entry_b.asks, size)
        if bid_a is None or bid_b is None or ask_a is None or ask_b is None:
            return SkipResult(market.slug, "insufficient_entry_depth_for_size")

        fav_idx = 0 if bid_a >= bid_b else 1
        dog_idx = 1 - fav_idx
        fav_bid = bid_a if fav_idx == 0 else bid_b
        dog_bid = bid_b if fav_idx == 0 else bid_a
        fav_ask = ask_a if fav_idx == 0 else ask_b
        dog_books = books_b if fav_idx == 0 else books_a

        if not (0.50 <= fav_bid < 0.80):
            return SkipResult(market.slug, "favorite_bid_outside_50_80")

        fav_books = books_a if fav_idx == 0 else books_b
        future_fav_ask_vwaps = [
            vwap
            for snapshot in fav_books
            if (vwap := _buy_vwap(snapshot.asks, size)) is not None
        ]
        future_fav_bid_vwaps = [
            vwap
            for snapshot in fav_books
            if (vwap := _sell_vwap(snapshot.bids, size)) is not None
        ]
        if not future_fav_ask_vwaps or not future_fav_bid_vwaps:
            return SkipResult(market.slug, "missing_future_favorite_depth")

        dog_exit_vwap: dict[float, float | None] = {}
        for target in targets:
            fill: float | None = None
            for snapshot in dog_books[1:]:
                fill = _sell_vwap(snapshot.bids, size, min_price=target)
                if fill is not None:
                    break
            dog_exit_vwap[target] = fill

        return EntryResult(
            slug=market.slug,
            volume=market.volume,
            fav_idx=fav_idx,
            dog_idx=dog_idx,
            winner_idx=market.winner_idx,
            fav_bid_vwap=fav_bid,
            fav_ask_vwap=fav_ask,
            min_fav_ask_vwap=min(future_fav_ask_vwaps),
            max_fav_bid_vwap=max(future_fav_bid_vwaps),
            dog_bid_vwap=dog_bid,
            dog_exit_vwap=dog_exit_vwap,
        )


def _volume_bucket(volume: float) -> str:
    if volume < 10_000:
        return "<10k"
    if volume < 50_000:
        return "10k-50k"
    if volume < 100_000:
        return "50k-100k"
    return ">=100k"


def _fav_bucket(price: float) -> str:
    if price < 0.60:
        return ".50-.60"
    if price < 0.70:
        return ".60-.70"
    return ".70-.80"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def summarize(entries: list[EntryResult], targets: tuple[float, ...]) -> None:
    def show_group(label: str, group: list[EntryResult]) -> None:
        print(f"\n== {label} n={len(group)} ==")
        if not group:
            return
        fav_wins = [entry.winner_idx == entry.fav_idx for entry in group]
        print(
            "avg_volume",
            round(_mean([entry.volume for entry in group]), 2),
            "avg_fav_bid",
            round(_mean([entry.fav_bid_vwap for entry in group]), 4),
            "avg_fav_ask",
            round(_mean([entry.fav_ask_vwap for entry in group]), 4),
            "avg_min_fav_ask",
            round(_mean([entry.min_fav_ask_vwap for entry in group]), 4),
            "avg_fav_ask_dip",
            round(
                _mean(
                    [
                        entry.fav_ask_vwap - entry.min_fav_ask_vwap
                        for entry in group
                    ]
                ),
                4,
            ),
            "fav_win_rate",
            f"{100 * _mean([1.0 if win else 0.0 for win in fav_wins]):.2f}%",
        )

        direct_rois = [
            ((1.0 if entry.winner_idx == entry.fav_idx else 0.0) - entry.fav_ask_vwap)
            / entry.fav_ask_vwap
            for entry in group
        ]
        print(
            "direct_buy_fav_hold",
            f"avg_roi={100 * _mean(direct_rois):.2f}%",
            f"median_roi={100 * statistics.median(direct_rois):.2f}%",
        )

        for discount in (0.00, 0.02, 0.05, 0.10, 0.15):
            limit_rois: list[float] = []
            filled = 0
            for entry in group:
                limit_price = max(0.01, entry.fav_ask_vwap - discount)
                if entry.min_fav_ask_vwap <= limit_price:
                    filled += 1
                    limit_rois.append(
                        (
                            (1.0 if entry.winner_idx == entry.fav_idx else 0.0)
                            - limit_price
                        )
                        / limit_price
                    )
                else:
                    limit_rois.append(0.0)
            print(
                f"direct_fav_limit_entry open_ask-{discount:.2f}",
                f"fill_rate={100 * filled / len(group):.2f}%",
                f"avg_roi_counting_misses={100 * _mean(limit_rois):.2f}%",
            )

        for target in targets:
            hold_fav_values: list[float] = []
            sell_fav_values: list[float] = []
            fills = 0
            for entry in group:
                dog_fill = entry.dog_exit_vwap[target]
                if dog_fill is not None:
                    dog_payoff = dog_fill
                    fills += 1
                else:
                    dog_payoff = 1.0 if entry.winner_idx == entry.dog_idx else 0.0
                fav_settlement = 1.0 if entry.winner_idx == entry.fav_idx else 0.0
                hold_fav_values.append(fav_settlement + dog_payoff - 1.0)
                sell_fav_values.append(entry.fav_bid_vwap + dog_payoff - 1.0)
            print(
                f"dog@{target:.2f}",
                f"split_hold_fav={100 * _mean(hold_fav_values):.2f}%",
                f"split_sell_fav_now={100 * _mean(sell_fav_values):.2f}%",
                f"dog_fill_rate={100 * fills / len(group):.2f}%",
            )

    show_group("all", entries)
    for volume_bucket in ("<10k", "10k-50k", "50k-100k", ">=100k"):
        show_group(
            f"volume {volume_bucket}",
            [entry for entry in entries if _volume_bucket(entry.volume) == volume_bucket],
        )
    for fav_bucket in (".50-.60", ".60-.70", ".70-.80"):
        show_group(
            f"favorite {fav_bucket}",
            [entry for entry in entries if _fav_bucket(entry.fav_bid_vwap) == fav_bucket],
        )


async def run(args: argparse.Namespace) -> None:
    key = _falcon_key()
    timeout = httpx.Timeout(args.timeout_seconds)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
        markets = await fetch_gamma_markets(
            client,
            days_back=args.days_back,
            max_markets=args.max_markets,
        )
        semaphore = asyncio.Semaphore(args.concurrency)
        targets = tuple(args.dog_targets)
        results = await asyncio.gather(
            *[
                analyze_market(
                    client,
                    semaphore,
                    market,
                    entry_delay_minutes=args.entry_delay_minutes,
                    size=args.size,
                    targets=targets,
                    limit=args.page_limit,
                    max_snapshots=args.max_snapshots_per_token,
                )
                for market in markets
            ]
        )

    entries = [result for result in results if isinstance(result, EntryResult)]
    skip_counts: dict[str, int] = {}
    for result in results:
        if isinstance(result, SkipResult):
            skip_counts[result.reason] = skip_counts.get(result.reason, 0) + 1

    print(
        "settings",
        {
            "days_back": args.days_back,
            "markets_considered": len(markets),
            "usable_entries": len(entries),
            "entry_delay_minutes": args.entry_delay_minutes,
            "size": args.size,
            "dog_targets": list(targets),
        },
    )
    print("skip_counts", dict(sorted(skip_counts.items())))
    summarize(entries, targets)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Falcon L2 backtest for Polymarket tennis split/direct strategies."
    )
    parser.add_argument("--days-back", type=int, default=120)
    parser.add_argument("--max-markets", type=int, default=120)
    parser.add_argument("--entry-delay-minutes", type=int, default=10)
    parser.add_argument("--size", type=float, default=5.0)
    parser.add_argument("--dog-targets", type=float, nargs="+", default=list(DEFAULT_TARGETS))
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--page-limit", type=int, default=100)
    parser.add_argument("--max-snapshots-per-token", type=int, default=300)
    parser.add_argument("--timeout-seconds", type=float, default=45.0)
    return parser.parse_args()


def main() -> None:
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
