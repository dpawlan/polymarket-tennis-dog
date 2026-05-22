from __future__ import annotations

import argparse
import csv
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Callable


DEFAULT_INPUT = Path("data/anchor_strategy_analysis.csv")
DEFAULT_OUTPUT = Path("data/strategy_optimizer_results.csv")
DEFAULT_REPORT = Path("data/strategy_optimizer_report.txt")


@dataclass(frozen=True)
class EntryRow:
    slug: str
    anchor: str
    volume: float
    fav_price: float
    dog_price: float
    fav_win: bool
    dog_win: bool
    fav_hold_profit: float
    dog_hold_profit: float
    dog_max: float


@dataclass(frozen=True)
class ConfigResult:
    family: str
    anchor: str
    volume_filter: str
    fav_filter: str
    dog_filter: str
    target: str
    n: int
    total_profit: float
    avg_profit: float
    roi: float
    median_profit: float
    win_rate: float
    exit_rate: float | None


def _bool(raw: str) -> bool:
    return raw == "True" or raw == "1" or raw.lower() == "true"


def load_entries(path: Path) -> list[EntryRow]:
    by_key: dict[tuple[str, str], EntryRow] = {}
    with path.open(newline="") as handle:
        for raw in csv.DictReader(handle):
            key = (raw["slug"], raw["anchor"])
            if key in by_key:
                continue
            by_key[key] = EntryRow(
                slug=raw["slug"],
                anchor=raw["anchor"],
                volume=float(raw["volume"]),
                fav_price=float(raw["fav_price"]),
                dog_price=float(raw["dog_price"]),
                fav_win=_bool(raw["fav_win"]),
                dog_win=_bool(raw["dog_win"]),
                fav_hold_profit=float(raw["fav_hold_profit"]),
                dog_hold_profit=float(raw["dog_hold_profit"]),
                dog_max=float(raw["dog_max"]),
            )
    return list(by_key.values())


def in_range(value: float, bounds: tuple[float, float]) -> bool:
    low, high = bounds
    return low <= value < high


VOLUME_FILTERS: dict[str, Callable[[EntryRow], bool]] = {
    "all": lambda row: True,
    "<10k": lambda row: row.volume < 10_000,
    "10k+": lambda row: row.volume >= 10_000,
    "10k-50k": lambda row: 10_000 <= row.volume < 50_000,
    "50k+": lambda row: row.volume >= 50_000,
    "50k-100k": lambda row: 50_000 <= row.volume < 100_000,
    "100k+": lambda row: row.volume >= 100_000,
    "250k+": lambda row: row.volume >= 250_000,
}

FAV_FILTERS = {
    "all": (0.0, 1.0),
    "0.50-0.55": (0.50, 0.55),
    "0.55-0.60": (0.55, 0.60),
    "0.60-0.65": (0.60, 0.65),
    "0.65-0.70": (0.65, 0.70),
    "0.70-0.75": (0.70, 0.75),
    "0.75-0.80": (0.75, 0.80),
    "0.80-0.90": (0.80, 0.90),
    "0.50-0.80": (0.50, 0.80),
    "0.55-0.75": (0.55, 0.75),
    "0.55-0.70": (0.55, 0.70),
    "0.60-0.75": (0.60, 0.75),
    "0.60-0.70": (0.60, 0.70),
    "0.65-0.75": (0.65, 0.75),
}

DOG_FILTERS = {
    "all": (0.0, 1.0),
    "0.00-0.10": (0.0, 0.10),
    "0.10-0.20": (0.10, 0.20),
    "0.20-0.25": (0.20, 0.25),
    "0.25-0.30": (0.25, 0.30),
    "0.30-0.35": (0.30, 0.35),
    "0.35-0.40": (0.35, 0.40),
    "0.40-0.45": (0.40, 0.45),
    "0.45-0.50": (0.45, 0.50),
}

TARGETS = [0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80]


def summarize(
    *,
    family: str,
    anchor: str,
    volume_filter: str,
    fav_filter: str,
    dog_filter: str,
    target: str,
    profits: list[float],
    wins: list[bool],
    exits: list[bool] | None = None,
) -> ConfigResult | None:
    if not profits:
        return None
    return ConfigResult(
        family=family,
        anchor=anchor,
        volume_filter=volume_filter,
        fav_filter=fav_filter,
        dog_filter=dog_filter,
        target=target,
        n=len(profits),
        total_profit=sum(profits),
        avg_profit=sum(profits) / len(profits),
        roi=sum(profits) / (len(profits) * 5.0),
        median_profit=median(profits),
        win_rate=sum(wins) / len(wins),
        exit_rate=(sum(exits) / len(exits)) if exits else None,
    )


def optimize(entries: list[EntryRow], *, min_n: int) -> list[ConfigResult]:
    configs: list[ConfigResult] = []
    anchors = sorted({row.anchor for row in entries})
    for anchor in anchors:
        anchor_rows = [row for row in entries if row.anchor == anchor]
        for volume_name, volume_fn in VOLUME_FILTERS.items():
            volume_rows = [row for row in anchor_rows if volume_fn(row)]
            if len(volume_rows) < min_n:
                continue
            for fav_name, fav_bounds in FAV_FILTERS.items():
                fav_rows = [row for row in volume_rows if in_range(row.fav_price, fav_bounds)]
                if len(fav_rows) >= min_n:
                    configs.append(
                        summarize(
                            family="favorite_hold",
                            anchor=anchor,
                            volume_filter=volume_name,
                            fav_filter=fav_name,
                            dog_filter="all",
                            target="resolution",
                            profits=[row.fav_hold_profit for row in fav_rows],
                            wins=[row.fav_win for row in fav_rows],
                        )
                    )
                    for target in TARGETS:
                        profits: list[float] = []
                        exits: list[bool] = []
                        wins: list[bool] = []
                        for row in fav_rows:
                            did_exit = row.fav_win and (1.0 >= target)
                            # For the favorite, dense path max is not in the anchor CSV.
                            # Resolution-only remains the defensible direct favorite model here.
                            profits.append(row.fav_hold_profit)
                            exits.append(did_exit)
                            wins.append(row.fav_win)
                        # This intentionally duplicates hold behavior and is omitted.

                    for target in TARGETS:
                        profits = []
                        exits = []
                        wins = []
                        for row in fav_rows:
                            did_exit = row.dog_max >= target
                            dog_exit = target if did_exit else (1.0 if row.dog_win else 0.0)
                            profits.append((row.fav_price + dog_exit - 1.0) * 5.0)
                            exits.append(did_exit)
                            wins.append(profits[-1] > 0)
                        configs.append(
                            summarize(
                                family="split_sell_fav_now_dog_target",
                                anchor=anchor,
                                volume_filter=volume_name,
                                fav_filter=fav_name,
                                dog_filter="all",
                                target=f"{target:.2f}",
                                profits=profits,
                                wins=wins,
                                exits=exits,
                            )
                        )
            for dog_name, dog_bounds in DOG_FILTERS.items():
                dog_rows = [row for row in volume_rows if in_range(row.dog_price, dog_bounds)]
                if len(dog_rows) >= min_n:
                    configs.append(
                        summarize(
                            family="dog_hold",
                            anchor=anchor,
                            volume_filter=volume_name,
                            fav_filter="all",
                            dog_filter=dog_name,
                            target="resolution",
                            profits=[row.dog_hold_profit for row in dog_rows],
                            wins=[row.dog_win for row in dog_rows],
                        )
                    )
                    for target in TARGETS:
                        profits = []
                        exits = []
                        wins = []
                        for row in dog_rows:
                            did_exit = row.dog_max >= target
                            # Model the live rule conservatively: place a take-profit
                            # limit and treat any miss as a full loss.
                            dog_exit = target if did_exit else 0.0
                            shares = 5.0 / row.dog_price
                            profits.append((dog_exit - row.dog_price) * shares)
                            exits.append(did_exit)
                            wins.append(profits[-1] > 0)
                        configs.append(
                            summarize(
                                family="dog_take_profit",
                                anchor=anchor,
                                volume_filter=volume_name,
                                fav_filter="all",
                                dog_filter=dog_name,
                                target=f"{target:.2f}",
                                profits=profits,
                                wins=wins,
                                exits=exits,
                            )
                        )
    return [config for config in configs if config is not None and config.n >= min_n]


def write_results(path: Path, configs: list[ConfigResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "family",
        "anchor",
        "volume_filter",
        "fav_filter",
        "dog_filter",
        "target",
        "n",
        "total_profit",
        "avg_profit",
        "roi",
        "median_profit",
        "win_rate",
        "exit_rate",
    ]
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for config in configs:
            writer.writerow(config.__dict__)


def _line(config: ConfigResult) -> str:
    exit_rate = "" if config.exit_rate is None else f" exit={config.exit_rate:.2%}"
    return (
        f"{config.family} anchor={config.anchor} vol={config.volume_filter} "
        f"fav={config.fav_filter} dog={config.dog_filter} target={config.target} "
        f"n={config.n} total=${config.total_profit:,.2f} avg=${config.avg_profit:.3f} "
        f"roi={config.roi:.2%} win={config.win_rate:.2%} median=${config.median_profit:.3f}"
        f"{exit_rate}"
    )


def write_report(path: Path, configs: list[ConfigResult], *, min_n: int) -> None:
    sections = [
        (
            "Top total profit, all families",
            sorted(configs, key=lambda c: c.total_profit, reverse=True)[:50],
        ),
        (
            "Top ROI, n>=200",
            sorted(
                [config for config in configs if config.n >= max(min_n, 200)],
                key=lambda c: c.roi,
                reverse=True,
            )[:50],
        ),
        (
            "Top split configs by total profit",
            sorted(
                [config for config in configs if config.family.startswith("split")],
                key=lambda c: c.total_profit,
                reverse=True,
            )[:50],
        ),
        (
            "Top dog hold/take-profit configs",
            sorted(
                [config for config in configs if config.family.startswith("dog")],
                key=lambda c: c.total_profit,
                reverse=True,
            )[:50],
        ),
        (
            "Top favorite hold configs",
            sorted(
                [config for config in configs if config.family == "favorite_hold"],
                key=lambda c: c.total_profit,
                reverse=True,
            )[:50],
        ),
    ]
    lines = [f"Strategy optimizer results; min_n={min_n}", f"configs={len(configs)}"]
    for title, rows in sections:
        lines.append("")
        lines.append(title)
        lines.extend(_line(row) for row in rows)
    path.write_text("\n".join(lines) + "\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Optimize tennis strategies over anchor data.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--min-n", type=int, default=100)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    entries = load_entries(args.input)
    configs = optimize(entries, min_n=args.min_n)
    write_results(args.output, configs)
    write_report(args.report, configs, min_n=args.min_n)
    print(f"entries={len(entries)} configs={len(configs)}")
    print(f"wrote {args.output}")
    print(f"wrote {args.report}")


if __name__ == "__main__":
    main()
