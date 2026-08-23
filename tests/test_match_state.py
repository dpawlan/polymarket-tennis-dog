from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tennis_lab.match_state import (
    LIVETENNIS_API_BASE,
    build_match_state,
    derive_break_point,
    fetch_live_matches,
    match_live_match,
    resolve_api_key,
)
from tennis_lab.polymarket import Market
from tennis_lab.storage import insert_match_state_snapshot, session


def make_market(outcome_a: str, outcome_b: str, slug: str = "a-vs-b-2026-08-18") -> Market:
    return Market(
        id="1",
        condition_id="0xcond",
        slug=slug,
        question=f"{outcome_a} vs. {outcome_b}",
        outcome_a=outcome_a,
        outcome_b=outcome_b,
        token_a="tokA",
        token_b="tokB",
        volume=250_000.0,
        game_start_time=None,
    )


def live_match(
    *,
    match_id: int,
    p1: str,
    p2: str,
    sets=(0, 1),
    games=((4, 3), (6, 4)),
    points=("15", "40"),
    server=1,
    is_tiebreak=False,
    status="live",
    event_status=None,
    winner=None,
    withdrew=None,
) -> dict:
    return {
        "id": match_id,
        "status": status,
        "event_status": event_status,
        "players": {"p1": {"name": p1}, "p2": {"name": p2}},
        "score": {
            "sets": list(sets),
            "games": [list(g) for g in games],
            "points": list(points),
            "server": server,
            "is_tiebreak": is_tiebreak,
            "timestamp": "2026-08-18T02:31:04Z",
        },
        "winner": winner,
        "withdrew": withdrew,
    }


# -- break-point derivation -------------------------------------------------

def test_break_point_receiver_advantage():
    # server p1, receiver p2 holds AD -> break point
    assert derive_break_point(server=1, points=("40", "AD"), is_tiebreak=False) is True


def test_break_point_receiver_40_vs_server_behind():
    # server p2, receiver p1 at 40, server p2 at 30 -> break point
    assert derive_break_point(server=2, points=("40", "30"), is_tiebreak=False) is True


def test_break_point_deuce_is_not_a_break_point():
    assert derive_break_point(server=1, points=("40", "40"), is_tiebreak=False) is False


def test_break_point_server_ahead_is_not_a_break_point():
    # server p1 at AD is a game point FOR the server, not a break point
    assert derive_break_point(server=1, points=("AD", "40"), is_tiebreak=False) is False


def test_break_point_tiebreak_is_never_a_break_point():
    assert derive_break_point(server=1, points=("6", "6"), is_tiebreak=True) is False


def test_break_point_undefined_on_null_server():
    assert derive_break_point(server=None, points=("40", "AD"), is_tiebreak=False) is None


def test_break_point_undefined_on_null_points():
    assert derive_break_point(server=1, points=(None, None), is_tiebreak=False) is None


# -- name matching ----------------------------------------------------------

def test_match_live_match_direct_order():
    market = make_market("Jiri Lehecka", "Arthur Fils")
    matches = [
        live_match(match_id=90211, p1="Jiri Lehecka", p2="Arthur Fils"),
        live_match(match_id=90212, p1="Elmer Moeller", p2="Ivan Ivanov"),
    ]
    link = match_live_match(market, matches)
    assert link is not None
    assert link.match["id"] == 90211
    assert link.reversed_order is False


def test_match_live_match_reversed_order_detected():
    market = make_market("Arthur Fils", "Jiri Lehecka")
    matches = [live_match(match_id=90211, p1="Jiri Lehecka", p2="Arthur Fils")]
    link = match_live_match(market, matches)
    assert link is not None
    assert link.reversed_order is True


def test_match_live_match_surname_only_still_pairs():
    market = make_market("J. Lehecka", "A. Fils")
    matches = [live_match(match_id=90211, p1="Jiri Lehecka", p2="Arthur Fils")]
    link = match_live_match(market, matches)
    assert link is not None
    assert link.match["id"] == 90211


def test_match_live_match_no_candidate_returns_none():
    market = make_market("Carlos Alcaraz", "Jannik Sinner")
    matches = [live_match(match_id=90211, p1="Jiri Lehecka", p2="Arthur Fils")]
    assert match_live_match(market, matches) is None


def test_match_live_match_ambiguous_returns_none():
    # Two live matches share the same surnames -> too close to call.
    market = make_market("M. Moeller", "E. Moeller")
    matches = [
        live_match(match_id=1, p1="Marvin Moeller", p2="Elmer Moeller"),
        live_match(match_id=2, p1="Elmer Moeller", p2="Marvin Moeller"),
    ]
    assert match_live_match(market, matches) is None


# -- state building / orientation -------------------------------------------

def test_build_match_state_direct_orientation():
    market = make_market("Jiri Lehecka", "Arthur Fils")
    matches = [
        live_match(
            match_id=90211,
            p1="Jiri Lehecka",
            p2="Arthur Fils",
            sets=(0, 1),
            games=((4, 3), (6, 4)),
            points=("40", "AD"),
            server=1,
        )
    ]
    link = match_live_match(market, matches)
    state = build_match_state(market, link)
    assert state.match_id == 90211
    assert (state.sets_a, state.sets_b) == (0, 1)
    assert (state.games_a, state.games_b) == (6, 4)  # current (last) set
    assert (state.points_a, state.points_b) == ("40", "AD")
    assert state.server_label == "Jiri Lehecka"  # feed p1 == outcome_a
    assert state.break_point is True  # receiver (outcome_b) holds AD
    assert state.is_tiebreak is False
    assert state.retired is False


def test_build_match_state_reversed_orientation_flips_sides():
    market = make_market("Arthur Fils", "Jiri Lehecka")
    matches = [
        live_match(
            match_id=90211,
            p1="Jiri Lehecka",
            p2="Arthur Fils",
            sets=(0, 1),
            games=((4, 3), (6, 4)),
            points=("15", "40"),
            server=1,
        )
    ]
    link = match_live_match(market, matches)
    assert link.reversed_order is True
    state = build_match_state(market, link)
    # outcome_a is "Arthur Fils" == feed p2, so a-fields carry p2's values
    assert (state.sets_a, state.sets_b) == (1, 0)
    assert (state.games_a, state.games_b) == (4, 6)
    assert (state.points_a, state.points_b) == ("40", "15")
    assert state.server_label == "Jiri Lehecka"  # feed p1 == outcome_b here


def test_build_match_state_retirement():
    market = make_market("Tommy Paul", "Adolfo Vallejo")
    matches = [
        live_match(
            match_id=90209,
            p1="Tommy Paul",
            p2="Adolfo Vallejo",
            sets=(1, 0),
            games=(),
            points=(None, None),
            server=None,
            status="completed",
            event_status="Retired",
            winner=1,
            withdrew=2,
        )
    ]
    link = match_live_match(market, matches)
    state = build_match_state(market, link)
    assert state.status == "completed"
    assert state.retired is True
    assert state.walkover is False
    assert state.winner_label == "Tommy Paul"
    assert state.break_point is None  # null server/points -> undefined
    assert (state.games_a, state.games_b) == (None, None)


# -- transport --------------------------------------------------------------

def test_fetch_live_matches_parses_data_and_sends_bearer():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200, json={"data": [live_match(match_id=1, p1="A B", p2="C D")]}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    rows = fetch_live_matches(client, api_key="secret-key")
    assert len(rows) == 1
    assert seen["auth"] == "Bearer secret-key"
    assert seen["url"].startswith(f"{LIVETENNIS_API_BASE}/matches")
    assert "status=live" in seen["url"]


def test_fetch_live_matches_raises_runtime_error_on_429():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError):
        fetch_live_matches(client, api_key="k")


def test_resolve_api_key_prefers_explicit(monkeypatch):
    monkeypatch.setenv("LIVETENNIS_API_KEY", "from-env")
    assert resolve_api_key("explicit") == "explicit"
    assert resolve_api_key(None) == "from-env"
    monkeypatch.delenv("LIVETENNIS_API_KEY", raising=False)
    assert resolve_api_key(None) == ""


# -- storage round-trip -----------------------------------------------------

def test_insert_match_state_snapshot_round_trip(tmp_path: Path):
    market = make_market("Jiri Lehecka", "Arthur Fils")
    matches = [live_match(match_id=90211, p1="Jiri Lehecka", p2="Arthur Fils")]
    link = match_live_match(market, matches)
    state = build_match_state(market, link)

    db = tmp_path / "t.sqlite"
    with session(db) as conn:
        insert_match_state_snapshot(
            conn, market_slug=market.slug, state=state, captured_at="2026-08-18T02:31:04Z"
        )
        row = conn.execute(
            "SELECT * FROM match_state_snapshots WHERE market_slug=?", (market.slug,)
        ).fetchone()
    assert row is not None
    assert row["match_id"] == 90211
    assert row["server_label"] == "Jiri Lehecka"
    assert row["is_tiebreak"] == 0
    assert row["break_point"] == 1  # receiver holds 40 vs server 15 -> BP
    assert row["retired"] == 0
