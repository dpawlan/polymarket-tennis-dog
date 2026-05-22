from __future__ import annotations

from dataclasses import dataclass

from .polymarket import BookLevel, Market, OrderBook


@dataclass(frozen=True)
class FillEstimate:
    fillable: bool
    vwap: float | None
    worst_price: float | None
    filled_shares: float


@dataclass(frozen=True)
class EntryDecision:
    should_open: bool
    favorite_label: str | None = None
    favorite_token_id: str | None = None
    underdog_label: str | None = None
    underdog_token_id: str | None = None
    favorite_open_bid: float | None = None
    favorite_fill: FillEstimate | None = None
    note: str = ""


@dataclass(frozen=True)
class BuyFavoriteDecision:
    should_open: bool
    favorite_label: str | None = None
    favorite_token_id: str | None = None
    underdog_label: str | None = None
    underdog_token_id: str | None = None
    favorite_ask: float | None = None
    shares: float | None = None
    spend: float | None = None
    note: str = ""


@dataclass(frozen=True)
class BucketBuyDecision:
    should_open: bool
    target_side: str | None = None
    target_label: str | None = None
    target_token_id: str | None = None
    target_ask: float | None = None
    limit_price: float | None = None
    shares: float | None = None
    spend: float | None = None
    favorite_label: str | None = None
    favorite_token_id: str | None = None
    underdog_label: str | None = None
    underdog_token_id: str | None = None
    rule_name: str | None = None
    note: str = ""


@dataclass(frozen=True)
class DogTakeProfitDecision:
    should_open: bool
    favorite_label: str | None = None
    favorite_token_id: str | None = None
    underdog_label: str | None = None
    underdog_token_id: str | None = None
    underdog_ask: float | None = None
    buy_limit_price: float | None = None
    sell_limit_price: float | None = None
    shares: float | None = None
    spend: float | None = None
    note: str = ""


def estimate_sell_fill(
    bids: list[BookLevel],
    *,
    shares: float,
    min_price: float,
) -> FillEstimate:
    remaining = shares
    proceeds = 0.0
    filled = 0.0
    worst_price: float | None = None

    for level in bids:
        if level.price < min_price:
            break
        take = min(remaining, level.size)
        if take <= 0:
            continue
        proceeds += take * level.price
        filled += take
        remaining -= take
        worst_price = level.price
        if remaining <= 1e-9:
            break

    if filled + 1e-9 < shares:
        return FillEstimate(False, None, worst_price, filled)
    return FillEstimate(True, proceeds / shares, worst_price, filled)


def estimate_buy_shares(
    asks: list[BookLevel],
    *,
    shares: float,
    max_price: float,
) -> tuple[float, float, float | None]:
    remaining = shares
    filled_shares = 0.0
    spent = 0.0
    worst_price: float | None = None

    for level in asks:
        if level.price > max_price:
            break
        take = min(level.size, remaining)
        if take <= 0:
            continue
        filled_shares += take
        level_spend = take * level.price
        spent += level_spend
        remaining -= take
        worst_price = level.price
        if remaining <= 1e-9:
            break

    return filled_shares, spent, worst_price


def choose_entry(
    market: Market,
    *,
    book_a: OrderBook,
    book_b: OrderBook,
    paper_shares: float,
    max_favorite: float,
    max_favorite_slippage: float,
) -> EntryDecision:
    bid_a = book_a.best_bid
    bid_b = book_b.best_bid
    if bid_a is None or bid_b is None:
        return EntryDecision(False, note="missing_bid")

    if bid_a >= bid_b:
        favorite_label = market.outcome_a
        favorite_token_id = market.token_a
        favorite_book = book_a
        favorite_open_bid = bid_a
        underdog_label = market.outcome_b
        underdog_token_id = market.token_b
    else:
        favorite_label = market.outcome_b
        favorite_token_id = market.token_b
        favorite_book = book_b
        favorite_open_bid = bid_b
        underdog_label = market.outcome_a
        underdog_token_id = market.token_a

    if favorite_open_bid >= max_favorite:
        return EntryDecision(False, note=f"favorite_too_high:{favorite_open_bid:.3f}")

    min_favorite_price = max(0.01, favorite_open_bid - max_favorite_slippage)
    favorite_fill = estimate_sell_fill(
        favorite_book.bids,
        shares=paper_shares,
        min_price=min_favorite_price,
    )
    if not favorite_fill.fillable or favorite_fill.vwap is None:
        return EntryDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            favorite_open_bid=favorite_open_bid,
            favorite_fill=favorite_fill,
            note=f"favorite_depth_insufficient:min_price={min_favorite_price:.3f}",
        )

    return EntryDecision(
        True,
        favorite_label=favorite_label,
        favorite_token_id=favorite_token_id,
        underdog_label=underdog_label,
        underdog_token_id=underdog_token_id,
        favorite_open_bid=favorite_open_bid,
        favorite_fill=favorite_fill,
        note=f"paper_open:min_favorite_price={min_favorite_price:.3f}",
    )


def choose_buy_favorite_hold(
    market: Market,
    *,
    book_a: OrderBook,
    book_b: OrderBook,
    max_spend: float,
    min_favorite_price: float,
    max_favorite_price: float,
    min_order_spend: float,
) -> BuyFavoriteDecision:
    bid_a = book_a.best_bid
    bid_b = book_b.best_bid
    ask_a = book_a.best_ask
    ask_b = book_b.best_ask
    if bid_a is None or bid_b is None or ask_a is None or ask_b is None:
        return BuyFavoriteDecision(False, note="missing_bid_or_ask")

    if bid_a >= bid_b:
        favorite_label = market.outcome_a
        favorite_token_id = market.token_a
        favorite_book = book_a
        favorite_ask = ask_a
        underdog_label = market.outcome_b
        underdog_token_id = market.token_b
    else:
        favorite_label = market.outcome_b
        favorite_token_id = market.token_b
        favorite_book = book_b
        favorite_ask = ask_b
        underdog_label = market.outcome_a
        underdog_token_id = market.token_a

    if not (min_favorite_price <= favorite_ask <= max_favorite_price):
        return BuyFavoriteDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            favorite_ask=favorite_ask,
            note=f"favorite_ask_out_of_bucket:{favorite_ask:.3f}",
        )

    target_shares = max_spend / max_favorite_price
    shares, spend, worst_price = estimate_buy_shares(
        favorite_book.asks,
        shares=target_shares,
        max_price=max_favorite_price,
    )
    if shares + 1e-9 < target_shares or spend + 1e-9 < min_order_spend or worst_price is None:
        return BuyFavoriteDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            favorite_ask=favorite_ask,
            note=(
                f"favorite_ask_depth_insufficient:"
                f"spend={spend:.2f},min={min_order_spend:.2f}"
            ),
        )

    return BuyFavoriteDecision(
        True,
        favorite_label=favorite_label,
        favorite_token_id=favorite_token_id,
        underdog_label=underdog_label,
        underdog_token_id=underdog_token_id,
        favorite_ask=favorite_ask,
        shares=shares,
        spend=spend,
        note=f"buy_favorite_hold:worst_price={worst_price:.3f}",
    )


def choose_dog_take_profit(
    market: Market,
    *,
    book_a: OrderBook,
    book_b: OrderBook,
    max_spend: float,
    max_entry_price: float,
    sell_target_price: float,
    min_order_spend: float,
) -> DogTakeProfitDecision:
    bid_a = book_a.best_bid
    bid_b = book_b.best_bid
    ask_a = book_a.best_ask
    ask_b = book_b.best_ask
    if bid_a is None or bid_b is None or ask_a is None or ask_b is None:
        return DogTakeProfitDecision(False, note="missing_bid_or_ask")

    if bid_a >= bid_b:
        favorite_label = market.outcome_a
        favorite_token_id = market.token_a
        underdog_label = market.outcome_b
        underdog_token_id = market.token_b
        underdog_book = book_b
        underdog_ask = ask_b
    else:
        favorite_label = market.outcome_b
        favorite_token_id = market.token_b
        underdog_label = market.outcome_a
        underdog_token_id = market.token_a
        underdog_book = book_a
        underdog_ask = ask_a

    if underdog_ask >= sell_target_price:
        return DogTakeProfitDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            underdog_ask=underdog_ask,
            note=f"underdog_ask_not_below_target:{underdog_ask:.3f}",
        )
    if underdog_ask > max_entry_price:
        return DogTakeProfitDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            underdog_ask=underdog_ask,
            note=f"underdog_ask_too_high:{underdog_ask:.3f}",
        )

    buy_limit_price = min(max_entry_price, sell_target_price - 0.001)
    target_shares = max_spend / buy_limit_price
    # When the dog is well below the limit (e.g. 42¢ vs 47¢ cap), full size only
    # costs ~$4.47 — scale the min spend check so deep books still qualify.
    effective_min_spend = min(min_order_spend, max_spend * underdog_ask / buy_limit_price)
    shares, spend, worst_price = estimate_buy_shares(
        underdog_book.asks,
        shares=target_shares,
        max_price=buy_limit_price,
    )
    if (
        worst_price is None
        or spend + 1e-9 < effective_min_spend
        or shares + 1e-9 < target_shares
    ):
        return DogTakeProfitDecision(
            False,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            underdog_ask=underdog_ask,
            buy_limit_price=buy_limit_price,
            sell_limit_price=sell_target_price,
            note=f"underdog_depth_insufficient:spend={spend:.2f},min={min_order_spend:.2f}",
        )

    return DogTakeProfitDecision(
        True,
        favorite_label=favorite_label,
        favorite_token_id=favorite_token_id,
        underdog_label=underdog_label,
        underdog_token_id=underdog_token_id,
        underdog_ask=underdog_ask,
        buy_limit_price=buy_limit_price,
        sell_limit_price=sell_target_price,
        shares=shares,
        spend=spend,
        note=f"dog_take_profit:worst_price={worst_price:.3f}",
    )


def _volume_bucket(volume: float) -> str:
    if volume < 10_000:
        return "lt10k"
    if volume < 50_000:
        return "10k_50k"
    if volume < 100_000:
        return "50k_100k"
    return "100k_plus"


BEST_BUCKET_RULES: dict[str, dict[str, tuple[float, float]]] = {
    "lt10k": {
        "favorite": (0.70, 0.75),
        "underdog": (0.40, 0.45),
    },
    "10k_50k": {
        "favorite": (0.70, 0.75),
        "underdog": (0.00, 0.10),
    },
    "50k_100k": {
        "favorite": (0.55, 0.60),
        "underdog": (0.00, 0.10),
    },
    "100k_plus": {
        "favorite": (0.50, 0.55),
        "underdog": (0.00, 0.10),
    },
}


def choose_best_bucket_hold(
    market: Market,
    *,
    book_a: OrderBook,
    book_b: OrderBook,
    max_spend: float,
    min_order_spend: float,
) -> BucketBuyDecision:
    bid_a = book_a.best_bid
    bid_b = book_b.best_bid
    ask_a = book_a.best_ask
    ask_b = book_b.best_ask
    if bid_a is None or bid_b is None or ask_a is None or ask_b is None:
        return BucketBuyDecision(False, note="missing_bid_or_ask")

    if bid_a >= bid_b:
        favorite_label = market.outcome_a
        favorite_token_id = market.token_a
        favorite_book = book_a
        favorite_ask = ask_a
        underdog_label = market.outcome_b
        underdog_token_id = market.token_b
        underdog_book = book_b
        underdog_ask = ask_b
    else:
        favorite_label = market.outcome_b
        favorite_token_id = market.token_b
        favorite_book = book_b
        favorite_ask = ask_b
        underdog_label = market.outcome_a
        underdog_token_id = market.token_a
        underdog_book = book_a
        underdog_ask = ask_a

    volume_bucket = _volume_bucket(market.volume)
    rules = BEST_BUCKET_RULES[volume_bucket]
    candidates = [
        ("favorite", favorite_label, favorite_token_id, favorite_book, favorite_ask),
        ("underdog", underdog_label, underdog_token_id, underdog_book, underdog_ask),
    ]
    for side, label, token_id, book, ask in candidates:
        min_price, max_price = rules[side]
        if not (min_price <= ask <= max_price):
            continue

        target_shares = max_spend / max_price
        shares, spend, worst_price = estimate_buy_shares(
            book.asks,
            shares=target_shares,
            max_price=max_price,
        )
        if (
            shares + 1e-9 < target_shares
            or spend + 1e-9 < min_order_spend
            or worst_price is None
        ):
            return BucketBuyDecision(
                False,
                target_side=side,
                target_label=label,
                target_token_id=token_id,
                target_ask=ask,
                limit_price=max_price,
                favorite_label=favorite_label,
                favorite_token_id=favorite_token_id,
                underdog_label=underdog_label,
                underdog_token_id=underdog_token_id,
                rule_name=f"{volume_bucket}:{side}:{min_price:.2f}-{max_price:.2f}",
                note=(
                    f"target_depth_insufficient:"
                    f"side={side},spend={spend:.2f},min={min_order_spend:.2f}"
                ),
            )

        return BucketBuyDecision(
            True,
            target_side=side,
            target_label=label,
            target_token_id=token_id,
            target_ask=ask,
            limit_price=max_price,
            shares=shares,
            spend=spend,
            favorite_label=favorite_label,
            favorite_token_id=favorite_token_id,
            underdog_label=underdog_label,
            underdog_token_id=underdog_token_id,
            rule_name=f"{volume_bucket}:{side}:{min_price:.2f}-{max_price:.2f}",
            note=f"best_bucket_hold:worst_price={worst_price:.3f}",
        )

    return BucketBuyDecision(
        False,
        favorite_label=favorite_label,
        favorite_token_id=favorite_token_id,
        underdog_label=underdog_label,
        underdog_token_id=underdog_token_id,
        note=(
            f"no_bucket_match:volume_bucket={volume_bucket},"
            f"favorite_ask={favorite_ask:.3f},underdog_ask={underdog_ask:.3f}"
        ),
    )
