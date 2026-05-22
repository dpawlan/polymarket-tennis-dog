from __future__ import annotations

import argparse

import httpx

from .polymarket import condition_id_for_slug
from .relayer import merge_direct_complete_sets_gasless


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recover accidental direct CTF complete-set splits back to pUSD."
    )
    parser.add_argument("--slug", required=True)
    parser.add_argument("--contracts", type=float, default=5.0)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--i-understand-recovery", action="store_true")
    parser.add_argument("--wait-timeout-seconds", type=float, default=120.0)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.contracts <= 0:
        raise ValueError("--contracts must be positive")
    with httpx.Client(timeout=15) as client:
        condition_id = condition_id_for_slug(client, args.slug)
    print(
        f"recover candidate: merge {args.contracts:g} direct CTF complete sets "
        f"for {args.slug} back to pUSD"
    )
    if not args.live:
        print("DRY RUN only. Add --live --i-understand-recovery to submit recovery.")
        return
    if not args.i_understand_recovery:
        raise RuntimeError("recovery requires --i-understand-recovery")
    tx_hash = merge_direct_complete_sets_gasless(
        condition_id=condition_id,
        contracts=args.contracts,
        wait_timeout_seconds=args.wait_timeout_seconds,
    )
    print(f"recovery submitted and confirmed: {tx_hash}")


if __name__ == "__main__":
    main()
