from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
TENNIS_TAG_ID = 864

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
class Market:
    id: str
    condition_id: str
    slug: str
    question: str
    outcome_a: str
    outcome_b: str
    token_a: str
    token_b: str
    volume: float
    game_start_time: str | None


@dataclass(frozen=True)
class BookLevel:
    price: float
    size: float


@dataclass(frozen=True)
class OrderBook:
    token_id: str
    bids: list[BookLevel]
    asks: list[BookLevel]

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _loads_list(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return value if isinstance(value, list) else []
    return []


def _float_value(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def is_match_winner_market(raw: dict[str, Any]) -> bool:
    question = str(raw.get("question") or "")
    slug = str(raw.get("slug") or "")
    outcomes = _loads_list(raw.get("outcomes"))
    tokens = _loads_list(raw.get("clobTokenIds"))

    if len(outcomes) != 2 or len(tokens) != 2:
        return False
    if set(map(str, outcomes)) & _BAD_OUTCOMES:
        return False
    if not _VS_RE.search(question):
        return False
    if _BAD_QUESTION_RE.search(question) or _BAD_SLUG_RE.search(slug):
        return False
    return True


def parse_market(raw: dict[str, Any]) -> Market:
    outcomes = [str(x) for x in _loads_list(raw.get("outcomes"))]
    tokens = [str(x) for x in _loads_list(raw.get("clobTokenIds"))]
    condition_id = str(raw.get("conditionId") or raw.get("condition_id") or "")
    return Market(
        id=str(raw.get("id") or condition_id),
        condition_id=condition_id,
        slug=str(raw.get("slug") or ""),
        question=str(raw.get("question") or ""),
        outcome_a=outcomes[0],
        outcome_b=outcomes[1],
        token_a=tokens[0],
        token_b=tokens[1],
        volume=_float_value(raw.get("volumeNum", raw.get("volume"))),
        game_start_time=raw.get("gameStartTime"),
    )


def list_live_tennis_match_markets(
    client: httpx.Client,
    *,
    min_volume: float,
    limit_pages: int = 4,
) -> list[Market]:
    """Return active tennis match-winner markets from Gamma.

    Gamma's tennis tag includes props and outrights, so this applies a strict
    match-winner filter before returning candidates.
    """
    markets: dict[str, Market] = {}
    for offset in range(0, limit_pages * 500, 500):
        resp = client.get(
            f"{GAMMA_API_BASE}/events",
            params={
                "limit": 500,
                "offset": offset,
                "tag_id": TENNIS_TAG_ID,
                "closed": "false",
            },
        )
        resp.raise_for_status()
        events = resp.json()
        if not isinstance(events, list) or not events:
            break
        for event in events:
            for raw_market in event.get("markets") or []:
                if not isinstance(raw_market, dict):
                    continue
                if raw_market.get("closed") or not raw_market.get("active", True):
                    continue
                if not is_match_winner_market(raw_market):
                    continue
                market = parse_market(raw_market)
                if market.volume >= min_volume:
                    markets[market.slug] = market
        if len(events) < 500:
            break
    return sorted(markets.values(), key=lambda m: (-m.volume, m.slug))


def _gamma_market_raw_for_slug(client: httpx.Client, slug: str) -> dict[str, Any]:
    resp = client.get(f"{GAMMA_API_BASE}/markets", params={"slug": slug})
    resp.raise_for_status()
    data = resp.json()
    if not data:
        raise ValueError(f"No market found for slug {slug!r}")
    market = data[0] if isinstance(data, list) else data
    if not isinstance(market, dict):
        raise ValueError(f"Unexpected Gamma payload for slug {slug!r}")
    return market


def market_for_slug(client: httpx.Client, slug: str) -> Market | None:
    """Latest Gamma metadata for a slug; None if missing or not active."""
    try:
        raw = _gamma_market_raw_for_slug(client, slug)
    except ValueError:
        return None
    if raw.get("closed") or not raw.get("active", True):
        return None
    if not is_match_winner_market(raw):
        return None
    return parse_market(raw)


def condition_id_for_slug(client: httpx.Client, slug: str) -> str:
    raw = _gamma_market_raw_for_slug(client, slug)
    condition_id = str(raw.get("conditionId") or raw.get("condition_id") or "")
    if not condition_id:
        raise ValueError(f"Market {slug!r} has no conditionId")
    return condition_id


def _parse_levels(raw_levels: Any, *, reverse: bool) -> list[BookLevel]:
    levels: list[BookLevel] = []
    if not isinstance(raw_levels, list):
        return levels
    for raw in raw_levels:
        if isinstance(raw, dict):
            price = _float_value(raw.get("price"), -1.0)
            size = _float_value(raw.get("size"), 0.0)
        elif isinstance(raw, list | tuple) and len(raw) >= 2:
            price = _float_value(raw[0], -1.0)
            size = _float_value(raw[1], 0.0)
        else:
            continue
        if 0 < price < 1 and size > 0:
            levels.append(BookLevel(price=price, size=size))
    return sorted(levels, key=lambda level: level.price, reverse=reverse)


def fetch_order_book(client: httpx.Client, token_id: str) -> OrderBook:
    resp = client.get(f"{CLOB_API_BASE}/book", params={"token_id": token_id})
    resp.raise_for_status()
    data = resp.json()
    return OrderBook(
        token_id=token_id,
        bids=_parse_levels(data.get("bids"), reverse=True),
        asks=_parse_levels(data.get("asks"), reverse=False),
    )
