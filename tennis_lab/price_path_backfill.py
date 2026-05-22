from __future__ import annotations

import argparse
import asyncio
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
DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "price_path_cache.sqlite"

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
CREATE TABLE IF NOT EXISTS market_universe_cache (
  cache_key TEXT PRIMARY KEY,
  markets_json TEXT NOT NULL,
  fetched_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS full_token_price_path_cache (
  token_id TEXT NOT NULL,
  start_ts INTEGER NOT NULL,
  end_ts INTEGER NOT NULL,
  history_json TEXT NOT NULL,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (token_id, start_ts, end_ts)
);

CREATE TABLE IF NOT EXISTS match_price_path_results (
  slug TEXT PRIMARY KEY,
  question TEXT NOT NULL,
  volume REAL NOT NULL,
  start_ts INTEGER NOT NULL,
  end_ts INTEGER NOT NULL,
  outcome_a TEXT NOT NULL,
  outcome_b TEXT NOT NULL,
  final_a REAL NOT NULL,
  final_b REAL NOT NULL,
  initial_a REAL,
  initial_b REAL,
  initial_favorite_label TEXT,
  initial_favorite_price REAL,
  initial_underdog_label TEXT,
  initial_underdog_price REAL,
  min_a REAL,
  max_a REAL,
  min_b REAL,
  max_b REAL,
  both_hit_threshold INTEGER NOT NULL,
  threshold REAL NOT NULL,
  points_a INTEGER NOT NULL,
  points_b INTEGER NOT NULL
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
    value = str(raw).replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    try:
        return int(dt.datetime.fromisoformat(value).timestamp())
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


async def fetch_markets(
    conn: sqlite3.Connection,
    client: httpx.AsyncClient,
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
    page_limit = 100
    for offset in range(0, 12_000, page_limit):
        print(f"fetch_events offset={offset}", flush=True)
        resp = await client.get(
            "https://gamma-api.polymarket.com/events",
            params={
                "limit": page_limit,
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
        if len(events) < page_limit:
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


async def cached_full_history(
    conn: sqlite3.Connection,
    lock: asyncio.Lock,
    client: httpx.AsyncClient,
    *,
    token_id: str,
    start_ts: int,
    end_ts: int,
) -> list[tuple[int, float]]:
    async with lock:
        row = conn.execute(
            """
            SELECT history_json FROM full_token_price_path_cache
            WHERE token_id=? AND start_ts=? AND end_ts=?
            """,
            (token_id, start_ts, end_ts),
        ).fetchone()
        if row is not None:
            return [(int(t), float(p)) for t, p in json.loads(row["history_json"])]

    history: list[tuple[int, float]] = []
    try:
        resp = await client.get(
            "https://clob.polymarket.com/prices-history",
            params={
                "market": token_id,
                "startTs": start_ts,
                "endTs": end_ts,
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

    async with lock:
        conn.execute(
            """
            INSERT OR REPLACE INTO full_token_price_path_cache (
              token_id, start_ts, end_ts, history_json, fetched_at
            ) VALUES (?,?,?,?,?)
            """,
            (token_id, start_ts, end_ts, json.dumps(history), int(time.time())),
        )
        conn.commit()
    return history


def _first(history: list[tuple[int, float]], start_ts: int) -> float | None:
    for observed_ts, price in history:
        if observed_ts >= start_ts:
            return price
    return None


def _stats(history: list[tuple[int, float]], start_ts: int) -> tuple[float | None, float | None]:
    prices = [price for observed_ts, price in history if observed_ts >= start_ts]
    if not prices:
        return None, None
    return min(prices), max(prices)


async def analyze_market(
    conn: sqlite3.Connection,
    lock: asyncio.Lock,
    client: httpx.AsyncClient,
    raw_market: dict[str, Any],
    *,
    threshold: float,
) -> tuple[str, dict[str, Any] | None]:
    slug = str(raw_market.get("slug") or "")
    outcomes = [str(x) for x in _loads_list(raw_market.get("outcomes"))]
    tokens = [str(x) for x in _loads_list(raw_market.get("clobTokenIds"))]
    if len(outcomes) != 2 or len(tokens) != 2:
        return "bad_market", None

    created_ts = _timestamp(raw_market.get("createdAt"))
    game_start_ts = _timestamp(raw_market.get("gameStartTime"))
    end_ts = _timestamp(raw_market.get("endDate")) or _timestamp(raw_market.get("updatedAt"))
    if created_ts is None or end_ts is None:
        return "missing_time", None
    if end_ts <= created_ts:
        end_ts = int(time.time())

    prices = _loads_list(raw_market.get("outcomePrices"))
    if len(prices) != 2:
        return "missing_final_prices", None
    final_a = _float_value(prices[0])
    final_b = _float_value(prices[1])
    start_ts = game_start_ts or created_ts
    query_start = max(0, created_ts - 60)
    query_end = max(end_ts, start_ts + 1)

    hist_a, hist_b = await asyncio.gather(
        cached_full_history(
            conn,
            lock,
            client,
            token_id=tokens[0],
            start_ts=query_start,
            end_ts=query_end,
        ),
        cached_full_history(
            conn,
            lock,
            client,
            token_id=tokens[1],
            start_ts=query_start,
            end_ts=query_end,
        ),
    )
    if not hist_a or not hist_b:
        return "missing_history", None

    initial_a = _first(hist_a, created_ts)
    initial_b = _first(hist_b, created_ts)
    min_a, max_a = _stats(hist_a, created_ts)
    min_b, max_b = _stats(hist_b, created_ts)
    if initial_a is None or initial_b is None or max_a is None or max_b is None:
        return "incomplete_history", None

    if initial_a >= initial_b:
        initial_favorite_label = outcomes[0]
        initial_favorite_price = initial_a
        initial_underdog_label = outcomes[1]
        initial_underdog_price = initial_b
    else:
        initial_favorite_label = outcomes[1]
        initial_favorite_price = initial_b
        initial_underdog_label = outcomes[0]
        initial_underdog_price = initial_a

    result = {
        "slug": slug,
        "question": str(raw_market.get("question") or ""),
        "volume": _float_value(raw_market.get("volumeNum", raw_market.get("volume"))),
        "start_ts": start_ts,
        "end_ts": query_end,
        "outcome_a": outcomes[0],
        "outcome_b": outcomes[1],
        "final_a": final_a,
        "final_b": final_b,
        "initial_a": initial_a,
        "initial_b": initial_b,
        "initial_favorite_label": initial_favorite_label,
        "initial_favorite_price": initial_favorite_price,
        "initial_underdog_label": initial_underdog_label,
        "initial_underdog_price": initial_underdog_price,
        "min_a": min_a,
        "max_a": max_a,
        "min_b": min_b,
        "max_b": max_b,
        "both_hit_threshold": bool(max_a >= threshold and max_b >= threshold),
        "threshold": threshold,
        "points_a": len(hist_a),
        "points_b": len(hist_b),
    }
    async with lock:
        conn.execute(
            """
            INSERT OR REPLACE INTO match_price_path_results (
              slug, question, volume, start_ts, end_ts, outcome_a, outcome_b,
              final_a, final_b, initial_a, initial_b,
              initial_favorite_label, initial_favorite_price,
              initial_underdog_label, initial_underdog_price,
              min_a, max_a, min_b, max_b, both_hit_threshold, threshold,
              points_a, points_b
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                result["slug"],
                result["question"],
                result["volume"],
                result["start_ts"],
                result["end_ts"],
                result["outcome_a"],
                result["outcome_b"],
                result["final_a"],
                result["final_b"],
                result["initial_a"],
                result["initial_b"],
                result["initial_favorite_label"],
                result["initial_favorite_price"],
                result["initial_underdog_label"],
                result["initial_underdog_price"],
                result["min_a"],
                result["max_a"],
                result["min_b"],
                result["max_b"],
                1 if result["both_hit_threshold"] else 0,
                result["threshold"],
                result["points_a"],
                result["points_b"],
            ),
        )
        conn.commit()
    return "ok", result


def summarize(results: list[dict[str, Any]], threshold: float) -> str:
    lines = [f"usable_results {len(results)}", f"threshold {threshold:.2f}"]
    if results:
        both = sum(1 for row in results if row["both_hit_threshold"])
        lines.append(f"both_sides_hit_threshold {both}/{len(results)} {both / len(results):.4f}")

    for low, high in [
        (0.50, 0.55),
        (0.55, 0.60),
        (0.60, 0.65),
        (0.65, 0.70),
        (0.70, 0.75),
        (0.75, 0.80),
        (0.80, 0.90),
        (0.90, 1.00),
    ]:
        bucket = [
            row
            for row in results
            if low <= float(row["initial_favorite_price"]) < high
        ]
        if not bucket:
            continue
        both = sum(1 for row in bucket if row["both_hit_threshold"])
        avg_max_dog = sum(
            max(float(row["max_a"]), float(row["max_b"]))
            if row["initial_underdog_label"] == row["outcome_a"]
            else max(float(row["max_b"]), float(row["max_a"]))
            for row in bucket
        ) / len(bucket)
        lines.append(
            f"FAV_BUCKET {low:.2f}-{high:.2f} n={len(bucket)} "
            f"both_hit={both / len(bucket):.4f} avg_fav_price="
            f"{sum(float(row['initial_favorite_price']) for row in bucket) / len(bucket):.4f} "
            f"avg_max_token={avg_max_dog:.4f}"
        )

    for label, low, high in [
        ("lt10k", 0, 10_000),
        ("10k_50k", 10_000, 50_000),
        ("50k_100k", 50_000, 100_000),
        ("100k_plus", 100_000, float("inf")),
    ]:
        bucket = [row for row in results if low <= float(row["volume"]) < high]
        if not bucket:
            continue
        both = sum(1 for row in bucket if row["both_hit_threshold"])
        lines.append(
            f"VOLUME_BUCKET {label} n={len(bucket)} both_hit={both / len(bucket):.4f}"
        )
    return "\n".join(lines)


def write_csv(path: Path, results: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "slug",
        "question",
        "volume",
        "start_ts",
        "end_ts",
        "outcome_a",
        "outcome_b",
        "final_a",
        "final_b",
        "initial_a",
        "initial_b",
        "initial_favorite_label",
        "initial_favorite_price",
        "initial_underdog_label",
        "initial_underdog_price",
        "min_a",
        "max_a",
        "min_b",
        "max_b",
        "both_hit_threshold",
        "threshold",
        "points_a",
        "points_b",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)


async def run(args: argparse.Namespace) -> None:
    conn = connect(args.db)
    lock = asyncio.Lock()
    skip_counts: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=args.timeout_seconds) as client:
        markets = await fetch_markets(conn, client, refresh=args.refresh_markets)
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

        sem = asyncio.Semaphore(args.concurrency)

        async def worker(raw_market: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
            async with sem:
                return await analyze_market(
                    conn,
                    lock,
                    client,
                    raw_market,
                    threshold=args.threshold,
                )

        tasks = [worker(market) for market in markets]
        for idx, task in enumerate(asyncio.as_completed(tasks), start=1):
            status, result = await task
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
    summary = summarize(results, args.threshold)
    print(summary, flush=True)
    write_csv(args.csv, results)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(summary + "\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill dense Polymarket price paths and max/min for tennis markets."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--days-back", type=int, default=365)
    parser.add_argument("--threshold", type=float, default=0.55)
    parser.add_argument("--max-markets", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--progress-every", type=int, default=100)
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    parser.add_argument("--refresh-markets", action="store_true")
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("data/tennis_price_paths_365d.csv"),
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=Path("data/tennis_price_paths_365d_summary.txt"),
    )
    return parser.parse_args()


def main() -> None:
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
