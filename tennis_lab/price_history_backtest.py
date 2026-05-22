from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx

TENNIS_TAG_ID = 864
DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "price_history_cache.sqlite"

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

SCHEMA = """
CREATE TABLE IF NOT EXISTS token_history_cache (
  token_id TEXT NOT NULL,
  start_ts INTEGER NOT NULL,
  end_ts INTEGER NOT NULL,
  history_json TEXT NOT NULL,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (token_id, start_ts, end_ts)
);

CREATE TABLE IF NOT EXISTS market_universe_cache (
  cache_key TEXT PRIMARY KEY,
  markets_json TEXT NOT NULL,
  fetched_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS favorite_hold_results_v3 (
  slug TEXT NOT NULL,
  entry_mode TEXT NOT NULL,
  entry_anchor TEXT NOT NULL,
  max_entry_lag_seconds INTEGER NOT NULL,
  entry_ts INTEGER NOT NULL,
  entry_source TEXT NOT NULL,
  volume REAL NOT NULL,
  fav_price REAL NOT NULL,
  fav_win INTEGER NOT NULL,
  profit REAL NOT NULL,
  roi REAL NOT NULL,
  PRIMARY KEY (slug, entry_mode, entry_anchor, max_entry_lag_seconds)
);
"""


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


def _market_reference_ts(raw: dict[str, Any]) -> int:
    return (
        _timestamp(raw.get("gameStartTime"))
        or _timestamp(raw.get("endDate"))
        or _timestamp(raw.get("createdAt"))
        or 0
    )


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


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def fetch_markets(
    conn: sqlite3.Connection,
    client: httpx.Client,
    *,
    refresh: bool,
) -> list[dict[str, Any]]:
    cache_key = f"tag={TENNIS_TAG_ID}:closed=true:match_winner"
    if not refresh:
        row = conn.execute(
            "SELECT markets_json, fetched_at FROM market_universe_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
        if row is not None:
            markets = json.loads(row["markets_json"])
            print(
                f"markets_cache_hit count={len(markets)} fetched_at={row['fetched_at']}",
                flush=True,
            )
            return markets

    markets: dict[str, dict[str, Any]] = {}
    for offset in range(0, 12_000, 500):
        print(f"fetch_events offset={offset}", flush=True)
        resp = client.get(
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
                if isinstance(raw_market, dict) and _is_match_winner_market(raw_market):
                    markets[str(raw_market.get("slug"))] = raw_market
        print(
            f"fetch_events_done offset={offset} events={len(events)} "
            f"candidate_markets={len(markets)}",
            flush=True,
        )
        if len(events) < 500:
            break
    result = list(markets.values())
    conn.execute(
        """
        INSERT OR REPLACE INTO market_universe_cache (
          cache_key, markets_json, fetched_at
        ) VALUES (?,?,?)
        """,
        (cache_key, json.dumps(result), int(time.time())),
    )
    conn.commit()
    return result


def cached_history(
    conn: sqlite3.Connection,
    client: httpx.Client,
    *,
    token_id: str,
    start_ts: int,
    end_ts: int,
) -> list[tuple[int, float]]:
    row = conn.execute(
        """
        SELECT history_json FROM token_history_cache
        WHERE token_id=? AND start_ts=? AND end_ts=?
        """,
        (token_id, start_ts, end_ts),
    ).fetchone()
    if row is not None:
        return [(int(t), float(p)) for t, p in json.loads(row["history_json"])]

    history: list[tuple[int, float]] = []
    try:
        resp = client.get(
            "https://clob.polymarket.com/prices-history",
            params={
                "market": token_id,
                "startTs": start_ts,
                "endTs": end_ts,
                "interval": "max",
                "fidelity": 1,
            },
        )
        if resp.status_code == 200:
            history = [
                (int(item["t"]), float(item["p"]))
                for item in resp.json().get("history", [])
                if "t" in item and "p" in item
            ]
    except httpx.HTTPError:
        history = []

    conn.execute(
        """
        INSERT OR REPLACE INTO token_history_cache (
          token_id, start_ts, end_ts, history_json, fetched_at
        ) VALUES (?,?,?,?,?)
        """,
        (
            token_id,
            start_ts,
            end_ts,
            json.dumps(history),
            int(time.time()),
        ),
    )
    conn.commit()
    return history


def first_price_within(
    history: list[tuple[int, float]],
    *,
    start_ts: int,
    max_entry_lag_seconds: int,
) -> float | None:
    latest = start_ts + max_entry_lag_seconds
    for observed_ts, price in history:
        if start_ts <= observed_ts <= latest:
            return price
    return None


def first_observed_entry(
    history_a: list[tuple[int, float]],
    history_b: list[tuple[int, float]],
    *,
    start_ts: int,
    end_ts: int,
) -> tuple[int, float, float, str] | None:
    candidates: list[tuple[int, int, float]] = []
    candidates.extend((observed_ts, 0, price) for observed_ts, price in history_a)
    candidates.extend((observed_ts, 1, price) for observed_ts, price in history_b)
    candidates = [
        (observed_ts, side, price)
        for observed_ts, side, price in candidates
        if start_ts <= observed_ts <= end_ts
    ]
    if not candidates:
        return None

    observed_ts, side, price = min(candidates, key=lambda item: item[0])
    same_time_a = [p for t, p in history_a if t == observed_ts]
    same_time_b = [p for t, p in history_b if t == observed_ts]
    if same_time_a and same_time_b:
        return observed_ts, same_time_a[0], same_time_b[0], "both_tokens_same_ts"
    if side == 0:
        return observed_ts, price, 1.0 - price, "token_a_implied_pair"
    return observed_ts, 1.0 - price, price, "token_b_implied_pair"


def analyze_market(
    conn: sqlite3.Connection,
    client: httpx.Client,
    raw_market: dict[str, Any],
    *,
    entry_mode: str,
    entry_anchor: str,
    max_entry_lag_seconds: int,
) -> tuple[str, dict[str, Any] | None]:
    slug = str(raw_market.get("slug") or "")
    tokens = [str(token) for token in _loads_list(raw_market.get("clobTokenIds"))]
    if len(tokens) != 2:
        return "bad_tokens", None

    created_ts = _timestamp(raw_market.get("createdAt"))
    game_start_ts = _timestamp(raw_market.get("gameStartTime"))
    if entry_anchor == "created_at":
        anchor_ts = created_ts
    else:
        anchor_ts = game_start_ts or created_ts
    if anchor_ts is None:
        return "missing_start", None

    prices = _loads_list(raw_market.get("outcomePrices"))
    if len(prices) != 2:
        return "missing_outcome_prices", None
    final_a = _float_value(prices[0])
    final_b = _float_value(prices[1])
    if final_a >= 0.99 and final_b <= 0.01:
        winner_idx = 0
    elif final_b >= 0.99 and final_a <= 0.01:
        winner_idx = 1
    else:
        return "unresolved_or_not_binary_settled", None

    query_start = max(0, anchor_ts - 3600)
    if entry_mode == "first_observed_pre_start":
        if created_ts is None or game_start_ts is None:
            return "missing_created_or_game_start", None
        if game_start_ts <= created_ts:
            return "created_after_game_start", None
        entry_start_ts = created_ts
        entry_end_ts = game_start_ts
        query_start = max(0, created_ts - 3600)
        query_end = game_start_ts
    else:
        entry_start_ts = anchor_ts
        entry_end_ts = anchor_ts + max_entry_lag_seconds
        query_end = entry_end_ts
    hist_a = cached_history(
        conn,
        client,
        token_id=tokens[0],
        start_ts=query_start,
        end_ts=query_end,
    )
    hist_b = cached_history(
        conn,
        client,
        token_id=tokens[1],
        start_ts=query_start,
        end_ts=query_end,
    )
    if not hist_a or not hist_b:
        return "missing_price_history", None

    if entry_mode == "first_observed_pre_start":
        entry = first_observed_entry(
            hist_a,
            hist_b,
            start_ts=entry_start_ts,
            end_ts=entry_end_ts,
        )
        if entry is None:
            return "no_pre_start_price_history", None
        entry_ts, price_a, price_b, entry_source = entry
    else:
        price_a = first_price_within(
            hist_a,
            start_ts=anchor_ts,
            max_entry_lag_seconds=max_entry_lag_seconds,
        )
        price_b = first_price_within(
            hist_b,
            start_ts=anchor_ts,
            max_entry_lag_seconds=max_entry_lag_seconds,
        )
        if price_a is None or price_b is None:
            return "no_entry_price_within_window", None
        entry_ts = anchor_ts
        entry_source = "both_tokens_within_window"
    if price_a == price_b:
        return "tie_entry", None

    fav_idx = 0 if price_a > price_b else 1
    fav_price = max(price_a, price_b)
    fav_win = winner_idx == fav_idx
    profit = (1.0 if fav_win else 0.0) - fav_price
    result = {
        "slug": slug,
        "entry_mode": entry_mode,
        "entry_anchor": entry_anchor,
        "entry_ts": entry_ts,
        "entry_source": entry_source,
        "volume": _float_value(raw_market.get("volumeNum", raw_market.get("volume"))),
        "fav_price": fav_price,
        "fav_win": fav_win,
        "profit": profit,
        "roi": profit / fav_price,
    }
    conn.execute(
        """
        INSERT OR REPLACE INTO favorite_hold_results_v3 (
          slug, entry_mode, entry_anchor, max_entry_lag_seconds,
          entry_ts, entry_source, volume, fav_price, fav_win, profit, roi
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            slug,
            entry_mode,
            entry_anchor,
            max_entry_lag_seconds,
            entry_ts,
            entry_source,
            result["volume"],
            fav_price,
            1 if fav_win else 0,
            profit,
            result["roi"],
        ),
    )
    conn.commit()
    return "ok", result


def summarize(results: list[dict[str, Any]]) -> str:
    lines = [
        f"usable_results {len(results)}",
    ]
    buckets = [
        (0.50, 0.55),
        (0.55, 0.60),
        (0.60, 0.65),
        (0.65, 0.70),
        (0.70, 0.75),
        (0.75, 0.80),
        (0.50, 0.60),
        (0.60, 0.70),
        (0.70, 0.80),
        (0.50, 0.80),
        (0.80, 0.90),
        (0.90, 1.00),
    ]
    for low, high in buckets:
        bucket = [r for r in results if low <= float(r["fav_price"]) < high]
        if not bucket:
            continue
        wins = sum(1 for r in bucket if r["fav_win"])
        avg_price = sum(float(r["fav_price"]) for r in bucket) / len(bucket)
        avg_profit = sum(float(r["profit"]) for r in bucket) / len(bucket)
        avg_roi = sum(float(r["roi"]) for r in bucket) / len(bucket)
        lines.append(
            f"BUCKET {low:.2f}-{high:.2f} n={len(bucket)} "
            f"avg_price={avg_price:.4f} win_rate={wins / len(bucket):.4f} "
            f"profit_per_share={avg_profit:.4f} roi_on_cost={avg_roi:.4f}"
        )
    return "\n".join(lines)


def write_csv(path: Path, results: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "slug",
                "entry_mode",
                "entry_anchor",
                "entry_ts",
                "entry_source",
                "volume",
                "fav_price",
                "fav_win",
                "profit",
                "roi",
            ],
        )
        writer.writeheader()
        writer.writerows(results)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cached price-history favorite-hold backtest for tennis markets."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--entry-mode",
        choices=["first_observed_pre_start", "window"],
        default="first_observed_pre_start",
        help="Use earliest observed price before match start or a fixed entry window.",
    )
    parser.add_argument(
        "--entry-anchor",
        choices=["game_start", "created_at"],
        default="created_at",
        help="Anchor entry to scheduled match start or market creation.",
    )
    parser.add_argument("--max-entry-lag-minutes", type=int, default=5)
    parser.add_argument(
        "--days-back",
        type=int,
        default=0,
        help="Only include markets whose match/start date is within this many days.",
    )
    parser.add_argument("--progress-every", type=int, default=100)
    parser.add_argument("--max-markets", type=int, default=0)
    parser.add_argument("--refresh-markets", action="store_true")
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("data/favorite_hold_price_history_cached.csv"),
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=Path("data/favorite_hold_price_history_cached_summary.txt"),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    conn = connect(args.db)
    skip_counts: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    max_entry_lag_seconds = args.max_entry_lag_minutes * 60
    with httpx.Client(timeout=30) as client:
        markets = fetch_markets(conn, client, refresh=args.refresh_markets)
        if args.days_back > 0:
            cutoff_ts = int(time.time()) - args.days_back * 24 * 60 * 60
            before = len(markets)
            markets = [
                market for market in markets if _market_reference_ts(market) >= cutoff_ts
            ]
            print(
                f"days_back_filter days={args.days_back} before={before} after={len(markets)}",
                flush=True,
            )
        if args.max_markets > 0:
            markets = markets[: args.max_markets]
        print(f"markets_loaded {len(markets)}", flush=True)
        for idx, market in enumerate(markets, start=1):
            status, result = analyze_market(
                conn,
                client,
                market,
                entry_mode=args.entry_mode,
                entry_anchor=args.entry_anchor,
                max_entry_lag_seconds=max_entry_lag_seconds,
            )
            skip_counts[status] = skip_counts.get(status, 0) + 1
            if result is not None:
                results.append(result)
            if idx % args.progress_every == 0:
                print(
                    f"progress {idx}/{len(markets)} usable={len(results)} "
                    f"skips={dict(sorted(skip_counts.items()))}",
                    flush=True,
                )

    print(f"done markets={len(markets)} usable={len(results)}", flush=True)
    print(f"skip_counts {dict(sorted(skip_counts.items()))}", flush=True)
    summary = summarize(results)
    print(summary, flush=True)
    write_csv(args.csv, results)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(summary + "\n")


if __name__ == "__main__":
    main()
