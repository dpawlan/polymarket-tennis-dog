"""Live tennis match-state source for the paper collector.

Enriches each Polymarket tennis match-winner market with the live on-court
state of the corresponding match: set/game score, who is serving, a
three-valued break-point flag, and retirement/walkover/completed status. The
collector stores these snapshots next to the order-book snapshots so a later
review can line up book moves against what was happening in the match.

This is observe-only. It never influences an entry/exit decision; it only
records context. The source is the Live Tennis API's free keyed tier
(``/matches?status=live``: 30 requests/minute, 100 requests/day), which is
disjoint from the Polymarket Gamma/CLOB feeds the rest of the lab reads.

Disclosure: the Live Tennis API is a third-party data vendor
(https://livetennisapi.com). Free keys: https://livetennisapi.com/subscribe/free
Reference toolkit (MIT, observe-only): https://github.com/livetennisapi/polymarket-tennis
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx

from .polymarket import Market

LIVETENNIS_API_BASE = "https://api.livetennisapi.com/api/public/v1"
API_KEY_ENV = "LIVETENNIS_API_KEY"
_USER_AGENT = "polymarket-tennis-lab/0.1 paper-collector"

# A market side maps to a live match only above this name-agreement score, and
# only when the runner-up candidate is clearly behind. Below it, we record no
# match rather than guess (a wrong pairing is worse than a null).
MATCH_THRESHOLD = 0.70
AMBIGUITY_MARGIN = 0.10

# Point tokens that are strictly below game point for the *server* (i.e. the
# receiver holding one of these against them is one point from a break).
_SERVER_BEHIND_POINTS = {"0", "15", "30"}

_RETIREMENT_RE = re.compile(
    r"\s*[\(\[]?\b(retired|walk[\s-]?over|walkover|ret\.?|w/o|withdrew)\b\.?[\)\]]?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MatchState:
    """Live on-court state, oriented to a market's outcome_a / outcome_b.

    ``*_a`` fields describe ``market.outcome_a`` and ``*_b`` describe
    ``market.outcome_b`` regardless of the feed's own p1/p2 ordering.
    """

    match_id: int | None
    status: str
    event_status: str | None
    sets_a: int | None
    sets_b: int | None
    games_a: int | None
    games_b: int | None
    points_a: str | None
    points_b: str | None
    server_label: str | None
    is_tiebreak: bool
    break_point: bool | None
    retired: bool
    walkover: bool
    winner_label: str | None
    confidence: float
    method: str
    source_timestamp: str | None


def fold_name(name: str) -> str:
    """Lowercase, strip diacritics, collapse punctuation to single spaces."""
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_only = "".join(c for c in decomposed if not unicodedata.combining(c))
    ascii_only = re.sub(r"[-'.]", " ", ascii_only.lower())
    return " ".join(ascii_only.split())


def _strip_status_wording(name: str) -> str:
    """Drop retirement/walkover suffixes ("Paul (Retired)", "Vallejo w/o")."""
    previous = None
    while previous != name:
        previous = name
        name = _RETIREMENT_RE.sub("", name).strip()
    return name


def _name_similarity(market_name: str, api_name: str) -> float:
    a = fold_name(_strip_status_wording(market_name))
    b = fold_name(_strip_status_wording(api_name))
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = a.split(), b.split()
    if set(ta) <= set(tb) or set(tb) <= set(ta):
        return 0.9
    if ta[-1] == tb[-1]:
        return 0.75
    return 0.0


def _candidate_names(match: dict[str, Any]) -> tuple[str, str] | None:
    players = match.get("players")
    if not isinstance(players, dict):
        return None
    p1 = (players.get("p1") or {}).get("name")
    p2 = (players.get("p2") or {}).get("name")
    if p1 and p2:
        return str(p1), str(p2)
    return None


@dataclass(frozen=True)
class _MatchLink:
    match: dict[str, Any]
    reversed_order: bool
    confidence: float
    method: str


def match_live_match(
    market: Market,
    live_matches: list[dict[str, Any]],
    *,
    threshold: float = MATCH_THRESHOLD,
    ambiguity_margin: float = AMBIGUITY_MARGIN,
) -> _MatchLink | None:
    """Pick the live match whose players are this market's two sides, or None.

    Conservative: returns None when no candidate clears ``threshold`` or when
    the top two candidates are within ``ambiguity_margin`` of each other. Also
    records whether the feed lists the players in the opposite order from the
    market so scores can be re-oriented to outcome_a / outcome_b.
    """
    scored: list[tuple[float, bool, dict[str, Any]]] = []
    for match in live_matches:
        names = _candidate_names(match)
        if names is None:
            continue
        direct = min(
            _name_similarity(market.outcome_a, names[0]),
            _name_similarity(market.outcome_b, names[1]),
        )
        reverse = min(
            _name_similarity(market.outcome_a, names[1]),
            _name_similarity(market.outcome_b, names[0]),
        )
        if direct >= reverse:
            score, is_reversed = direct, False
        else:
            score, is_reversed = reverse, True
        if score > 0.0:
            scored.append((score, is_reversed, match))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_reversed, best_match = scored[0]
    if best_score < threshold:
        return None
    if len(scored) > 1 and (best_score - scored[1][0]) < ambiguity_margin:
        return None
    method = "names_reversed" if best_reversed else "names"
    return _MatchLink(
        match=best_match,
        reversed_order=best_reversed,
        confidence=round(best_score, 3),
        method=method,
    )


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _point_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _pair(value: Any) -> tuple[Any, Any]:
    """A two-element list -> (first, second); anything else -> (None, None)."""
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return value[0], value[1]
    return None, None


def _current_games(games: Any) -> tuple[int | None, int | None]:
    """Game count of the set in progress (the last entry of ``score.games``)."""
    if not isinstance(games, list) or not games:
        return None, None
    current = games[-1]
    g1, g2 = _pair(current)
    return _int_or_none(g1), _int_or_none(g2)


def derive_break_point(
    *,
    server: int | None,
    points: tuple[Any, Any],
    is_tiebreak: bool,
) -> bool | None:
    """Three-valued break-point flag from server + point tokens.

    True  -> the receiver is one point from breaking (receiver holds ``AD``, or
             ``40`` while the server is at ``0``/``15``/``30``).
    False -> a well-defined game state that is not a break point.
    None  -> undefined: server or a point token is missing. Tiebreaks are never
             break points (game points there are ``0..N``, not ``15/30/40``), so
             they resolve to False, matching the API's own semantics.
    """
    if server not in (1, 2):
        return None
    p1, p2 = points
    p1 = _point_or_none(p1)
    p2 = _point_or_none(p2)
    if p1 is None or p2 is None:
        return None
    if is_tiebreak:
        return False
    # server==1 -> p1 serves, p2 receives; server==2 -> p2 serves, p1 receives.
    server_point, receiver_point = (p1, p2) if server == 1 else (p2, p1)
    if receiver_point == "AD":
        return True
    if receiver_point == "40" and server_point in _SERVER_BEHIND_POINTS:
        return True
    return False


def build_match_state(market: Market, link: _MatchLink) -> MatchState:
    """Turn a matched live-match payload into an outcome-oriented MatchState."""
    match = link.match
    score = match.get("score") if isinstance(match.get("score"), dict) else {}

    sets1, sets2 = _pair(score.get("sets"))
    games1, games2 = _current_games(score.get("games"))
    points1, points2 = _pair(score.get("points"))
    server = _int_or_none(score.get("server"))
    is_tiebreak = bool(score.get("is_tiebreak"))

    break_point = derive_break_point(
        server=server,
        points=(points1, points2),
        is_tiebreak=is_tiebreak,
    )

    # Feed orientation -> market orientation. server/winner are 1-based indexes
    # into the feed's (p1, p2); re-map them to outcome_a / outcome_b labels.
    def side_label(feed_index: int | None) -> str | None:
        if feed_index not in (1, 2):
            return None
        # feed p1 is market outcome_a unless the pairing was reversed
        if link.reversed_order:
            return market.outcome_b if feed_index == 1 else market.outcome_a
        return market.outcome_a if feed_index == 1 else market.outcome_b

    if link.reversed_order:
        sets_a, sets_b = _int_or_none(sets2), _int_or_none(sets1)
        games_a, games_b = games2, games1
        points_a, points_b = _point_or_none(points2), _point_or_none(points1)
    else:
        sets_a, sets_b = _int_or_none(sets1), _int_or_none(sets2)
        games_a, games_b = games1, games2
        points_a, points_b = _point_or_none(points1), _point_or_none(points2)

    event_status = match.get("event_status")
    event_status_text = str(event_status) if event_status else None
    lowered = (event_status_text or "").lower()
    # event_status is the feed's controlled label (e.g. "Retired", "Walkover").
    # Keep detection to explicit wording rather than inferring from `withdrew`,
    # whose index alone does not say which of the two outcomes it was.
    retired = "retire" in lowered
    walkover = "walk" in lowered or "w/o" in lowered

    return MatchState(
        match_id=_int_or_none(match.get("id")),
        status=str(match.get("status") or ""),
        event_status=event_status_text,
        sets_a=sets_a,
        sets_b=sets_b,
        games_a=games_a,
        games_b=games_b,
        points_a=points_a,
        points_b=points_b,
        server_label=side_label(server),
        is_tiebreak=is_tiebreak,
        break_point=break_point,
        retired=retired,
        walkover=walkover,
        winner_label=side_label(_int_or_none(match.get("winner"))),
        confidence=link.confidence,
        method=link.method,
        source_timestamp=_point_or_none(score.get("timestamp")),
    )


def fetch_live_matches(
    client: httpx.Client,
    *,
    api_key: str,
    base_url: str = LIVETENNIS_API_BASE,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Fetch the current live singles/doubles matches from the Live Tennis API.

    Raises ``httpx.HTTPError`` on transport/status failure and ``RuntimeError``
    on a 429 rate-limit so the caller can distinguish "slow down" from "broken".
    """
    resp = client.get(
        f"{base_url.rstrip('/')}/matches",
        params={"status": "live", "limit": limit, "offset": 0},
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": _USER_AGENT,
        },
    )
    if resp.status_code == 429:
        raise RuntimeError(
            "Live Tennis API rate limit hit (free tier: 30 req/min, 100 req/day). "
            "Slow the collector's poll cadence or disable --with-match-state."
        )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        rows = data.get("data")
        return rows if isinstance(rows, list) else []
    return []


def resolve_api_key(explicit: str | None = None) -> str:
    """Explicit key, else the LIVETENNIS_API_KEY env var, else empty string."""
    return explicit or os.environ.get(API_KEY_ENV) or ""
