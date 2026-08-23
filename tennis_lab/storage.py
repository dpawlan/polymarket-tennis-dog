from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .match_state import MatchState
from .polymarket import Market, OrderBook, utc_now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
  slug TEXT PRIMARY KEY,
  market_id TEXT NOT NULL,
  question TEXT NOT NULL,
  outcome_a TEXT NOT NULL,
  outcome_b TEXT NOT NULL,
  token_a TEXT NOT NULL,
  token_b TEXT NOT NULL,
  volume REAL NOT NULL,
  game_start_time TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS book_snapshots (
  id INTEGER PRIMARY KEY,
  captured_at TEXT NOT NULL,
  market_slug TEXT NOT NULL,
  token_label TEXT NOT NULL,
  token_id TEXT NOT NULL,
  best_bid REAL,
  best_ask REAL,
  bids_json TEXT NOT NULL,
  asks_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_book_snapshots_market_time
  ON book_snapshots(market_slug, captured_at);

CREATE TABLE IF NOT EXISTS match_state_snapshots (
  id INTEGER PRIMARY KEY,
  captured_at TEXT NOT NULL,
  market_slug TEXT NOT NULL,
  match_id INTEGER,
  status TEXT,
  event_status TEXT,
  sets_a INTEGER,
  sets_b INTEGER,
  games_a INTEGER,
  games_b INTEGER,
  points_a TEXT,
  points_b TEXT,
  server_label TEXT,
  is_tiebreak INTEGER NOT NULL,
  break_point INTEGER,
  retired INTEGER NOT NULL,
  walkover INTEGER NOT NULL,
  winner_label TEXT,
  confidence REAL,
  method TEXT,
  source_timestamp TEXT
);

CREATE INDEX IF NOT EXISTS idx_match_state_market_time
  ON match_state_snapshots(market_slug, captured_at);

CREATE TABLE IF NOT EXISTS paper_positions (
  id INTEGER PRIMARY KEY,
  market_slug TEXT NOT NULL UNIQUE,
  opened_at TEXT NOT NULL,
  status TEXT NOT NULL,
  paper_shares REAL NOT NULL,
  set_cost_usd REAL NOT NULL,
  favorite_label TEXT NOT NULL,
  favorite_token_id TEXT NOT NULL,
  underdog_label TEXT NOT NULL,
  underdog_token_id TEXT NOT NULL,
  favorite_open_bid REAL NOT NULL,
  favorite_vwap REAL NOT NULL,
  favorite_worst_price REAL NOT NULL,
  favorite_proceeds_usd REAL NOT NULL,
  underdog_target REAL NOT NULL,
  underdog_vwap REAL,
  underdog_worst_price REAL,
  underdog_sold_at TEXT,
  underdog_proceeds_usd REAL,
  simulated_pnl_usd REAL,
  last_checked_at TEXT NOT NULL,
  note TEXT
);

CREATE TABLE IF NOT EXISTS live_positions (
  id INTEGER PRIMARY KEY,
  market_slug TEXT NOT NULL UNIQUE,
  opened_at TEXT NOT NULL,
  status TEXT NOT NULL,
  contracts REAL NOT NULL,
  split_tx_hash TEXT,
  favorite_label TEXT NOT NULL,
  favorite_token_id TEXT NOT NULL,
  favorite_limit_price REAL NOT NULL,
  favorite_order_id TEXT,
  underdog_label TEXT NOT NULL,
  underdog_token_id TEXT NOT NULL,
  underdog_limit_price REAL NOT NULL,
  underdog_order_id TEXT,
  note TEXT
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def session(path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


def upsert_market(conn: sqlite3.Connection, market: Market, *, seen_at: str) -> None:
    conn.execute(
        """
        INSERT INTO markets (
          slug, market_id, question, outcome_a, outcome_b, token_a, token_b,
          volume, game_start_time, first_seen_at, last_seen_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(slug) DO UPDATE SET
          volume=excluded.volume,
          game_start_time=excluded.game_start_time,
          last_seen_at=excluded.last_seen_at
        """,
        (
            market.slug,
            market.id,
            market.question,
            market.outcome_a,
            market.outcome_b,
            market.token_a,
            market.token_b,
            market.volume,
            market.game_start_time,
            seen_at,
            seen_at,
        ),
    )


def insert_book_snapshot(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    token_label: str,
    book: OrderBook,
    captured_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO book_snapshots (
          captured_at, market_slug, token_label, token_id,
          best_bid, best_ask, bids_json, asks_json
        ) VALUES (?,?,?,?,?,?,?,?)
        """,
        (
            captured_at,
            market_slug,
            token_label,
            book.token_id,
            book.best_bid,
            book.best_ask,
            json.dumps([[level.price, level.size] for level in book.bids]),
            json.dumps([[level.price, level.size] for level in book.asks]),
        ),
    )


def _bool_int(value: bool | None) -> int | None:
    return None if value is None else int(bool(value))


def insert_match_state_snapshot(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    state: MatchState,
    captured_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO match_state_snapshots (
          captured_at, market_slug, match_id, status, event_status,
          sets_a, sets_b, games_a, games_b, points_a, points_b,
          server_label, is_tiebreak, break_point, retired, walkover,
          winner_label, confidence, method, source_timestamp
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            captured_at,
            market_slug,
            state.match_id,
            state.status,
            state.event_status,
            state.sets_a,
            state.sets_b,
            state.games_a,
            state.games_b,
            state.points_a,
            state.points_b,
            state.server_label,
            _bool_int(state.is_tiebreak),
            _bool_int(state.break_point),
            _bool_int(state.retired),
            _bool_int(state.walkover),
            state.winner_label,
            state.confidence,
            state.method,
            state.source_timestamp,
        ),
    )


def get_position(conn: sqlite3.Connection, market_slug: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM paper_positions WHERE market_slug=?",
        (market_slug,),
    ).fetchone()


def insert_position(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    paper_shares: float,
    favorite_label: str,
    favorite_token_id: str,
    underdog_label: str,
    underdog_token_id: str,
    favorite_open_bid: float,
    favorite_vwap: float,
    favorite_worst_price: float,
    underdog_target: float,
    note: str,
) -> None:
    now = utc_now_iso()
    favorite_proceeds = paper_shares * favorite_vwap
    conn.execute(
        """
        INSERT INTO paper_positions (
          market_slug, opened_at, status, paper_shares, set_cost_usd,
          favorite_label, favorite_token_id, underdog_label, underdog_token_id,
          favorite_open_bid, favorite_vwap, favorite_worst_price,
          favorite_proceeds_usd, underdog_target, last_checked_at, note
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            market_slug,
            now,
            "open",
            paper_shares,
            paper_shares,
            favorite_label,
            favorite_token_id,
            underdog_label,
            underdog_token_id,
            favorite_open_bid,
            favorite_vwap,
            favorite_worst_price,
            favorite_proceeds,
            underdog_target,
            now,
            note,
        ),
    )


def mark_underdog_sold(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    underdog_vwap: float,
    underdog_worst_price: float,
) -> None:
    row = get_position(conn, market_slug)
    if row is None:
        return
    proceeds = float(row["paper_shares"]) * underdog_vwap
    pnl = float(row["favorite_proceeds_usd"]) + proceeds - float(row["set_cost_usd"])
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE paper_positions
        SET status='underdog_sold',
            underdog_vwap=?,
            underdog_worst_price=?,
            underdog_sold_at=?,
            underdog_proceeds_usd=?,
            simulated_pnl_usd=?,
            last_checked_at=?
        WHERE market_slug=?
        """,
        (underdog_vwap, underdog_worst_price, now, proceeds, pnl, now, market_slug),
    )


def touch_position(conn: sqlite3.Connection, market_slug: str) -> None:
    conn.execute(
        "UPDATE paper_positions SET last_checked_at=? WHERE market_slug=?",
        (utc_now_iso(), market_slug),
    )


def open_live_position_count(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM live_positions WHERE status='open'"
        ).fetchone()[0]
    )


def get_live_position(conn: sqlite3.Connection, market_slug: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM live_positions WHERE market_slug=? AND status='open'",
        (market_slug,),
    ).fetchone()


def close_live_position(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    note_append: str,
) -> bool:
    row = get_live_position(conn, market_slug)
    if row is None:
        return False
    prior = str(row["note"] or "")
    merged = f"{prior}; {note_append}" if prior and note_append else prior or note_append
    conn.execute(
        """
        UPDATE live_positions
        SET status='closed', note=?
        WHERE market_slug=? AND status='open'
        """,
        (merged, market_slug),
    )
    return True


def list_open_dog_positions_missing_sell(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM live_positions
        WHERE status='open' AND COALESCE(underdog_order_id, '') = ''
        """
    ).fetchall()


def list_open_dog_positions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM live_positions WHERE status='open'"
    ).fetchall()


def clear_live_position_sell(conn: sqlite3.Connection, market_slug: str) -> None:
    conn.execute(
        "UPDATE live_positions SET underdog_order_id=NULL WHERE market_slug=?",
        (market_slug,),
    )


def update_live_position_underdog_token(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    underdog_token_id: str,
    contracts: float | None = None,
    note_append: str = "",
) -> None:
    row = get_live_position(conn, market_slug)
    prior = str(row["note"] or "") if row else ""
    merged = f"{prior}; {note_append}" if prior and note_append else prior or note_append
    if contracts is not None:
        conn.execute(
            """
            UPDATE live_positions
            SET underdog_token_id=?, contracts=?, note=?
            WHERE market_slug=?
            """,
            (underdog_token_id, contracts, merged, market_slug),
        )
    else:
        conn.execute(
            """
            UPDATE live_positions
            SET underdog_token_id=?, note=?
            WHERE market_slug=?
            """,
            (underdog_token_id, merged, market_slug),
        )


def update_live_position_sell(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    contracts: float,
    underdog_order_id: str,
    note_append: str,
) -> None:
    row = get_live_position(conn, market_slug)
    prior = str(row["note"] or "") if row else ""
    merged = f"{prior}; {note_append}" if prior else note_append
    conn.execute(
        """
        UPDATE live_positions
        SET contracts=?, underdog_order_id=?, note=?
        WHERE market_slug=?
        """,
        (contracts, underdog_order_id, merged, market_slug),
    )


def insert_live_position(
    conn: sqlite3.Connection,
    *,
    market_slug: str,
    contracts: float,
    split_tx_hash: str | None,
    favorite_label: str,
    favorite_token_id: str,
    favorite_limit_price: float,
    favorite_order_id: str | None,
    underdog_label: str,
    underdog_token_id: str,
    underdog_limit_price: float,
    underdog_order_id: str | None,
    note: str,
) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO live_positions (
          market_slug, opened_at, status, contracts, split_tx_hash,
          favorite_label, favorite_token_id, favorite_limit_price, favorite_order_id,
          underdog_label, underdog_token_id, underdog_limit_price, underdog_order_id,
          note
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(market_slug) DO UPDATE SET
          opened_at=excluded.opened_at,
          status='open',
          contracts=excluded.contracts,
          split_tx_hash=excluded.split_tx_hash,
          favorite_label=excluded.favorite_label,
          favorite_token_id=excluded.favorite_token_id,
          favorite_limit_price=excluded.favorite_limit_price,
          favorite_order_id=excluded.favorite_order_id,
          underdog_label=excluded.underdog_label,
          underdog_token_id=excluded.underdog_token_id,
          underdog_limit_price=excluded.underdog_limit_price,
          underdog_order_id=excluded.underdog_order_id,
          note=excluded.note
        """,
        (
            market_slug,
            now,
            "open",
            contracts,
            split_tx_hash,
            favorite_label,
            favorite_token_id,
            favorite_limit_price,
            favorite_order_id,
            underdog_label,
            underdog_token_id,
            underdog_limit_price,
            underdog_order_id,
            note,
        ),
    )
