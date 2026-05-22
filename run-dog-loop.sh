#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
while true; do
  ./run-dog.sh --once || true
  sleep 30
done
