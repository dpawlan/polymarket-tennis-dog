#!/usr/bin/env bash
# DOG ONLY — tennis-lab-polymarket-dog
set -euo pipefail
cd "$(dirname "$0")"
export TENNIS_LAB_KEYCHAIN_SERVICE=tennis-lab-polymarket-dog
exec uv run tennis-lab-live \
  --strategy dog-take-profit \
  --db data/tennis_lab_dog_live.sqlite \
  --min-volume 0 \
  --dog-max-entry-price 0.47 \
  --dog-take-profit-target 0.50 \
  --max-spend-per-market 5 \
  --min-buy-spend 4.5 \
  --gamma-pages 4 \
  --poll-seconds 30 \
  --live \
  --i-understand-live-trading \
  --verbose \
  "$@"
