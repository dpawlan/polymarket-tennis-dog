# Polymarket Tennis Lab

Paper-only collector for testing the tennis match split strategy without touching
the production `stocky-bot` repo.

## Strategy Under Test

For live tennis match-winner markets:

1. Filter for volume and opening favorite constraints.
2. Paper split/mint one complete set for `N` shares, costing `$N`.
3. Immediately paper-sell the favorite into the live bid ladder if VWAP/slippage pass.
4. Watch the underdog token and paper-sell when bid depth can fill at the target.
5. Store books, simulated fills, and PnL in SQLite for later review.

Default research settings:

- Minimum market volume: `$100,000`
- Max opening favorite: `0.80`
- Underdog target: `0.70`
- Favorite sale max slippage: `0.03`
- Paper size: `10` complete sets

## Live Test Guardrails

Live trading is isolated behind a separate command and separate wallet
credentials. By default, the tennis lab reads credentials from the macOS
Keychain service `tennis-lab-polymarket`, not from `stocky-bot`.

Install live dependencies:

```bash
uv pip install -e ".[realtrade]"
```

Set up the test wallet credentials without printing the private key:

```bash
uv run tennis-lab-setup-creds
```

For the direct dog take-profit strategy, use a separate Keychain service and skip
relayer prompts because the strategy only places CLOB buy/sell orders:

```bash
TENNIS_LAB_KEYCHAIN_SERVICE=tennis-lab-polymarket-dog \
  uv run tennis-lab-setup-creds --skip-relayer
```

If you already created a Polymarket CLOB API key/secret/passphrase for this
wallet, store those existing credentials instead of deriving a new key:

```bash
TENNIS_LAB_KEYCHAIN_SERVICE=tennis-lab-polymarket-dog \
  uv run tennis-lab-setup-creds --skip-relayer --use-existing-clob-creds
```

The setup stores CLOB credentials and Relayer API credentials in the separate
`tennis-lab-polymarket` Keychain service. Relayer credentials let Polymarket
pay gas for the approval/split transaction; the test wallet still needs pUSD
collateral for the complete sets.

Dry-run the live strategy candidate:

```bash
uv run tennis-lab-live
```

Submitting real orders requires explicit flags:

```bash
uv run tennis-lab-live --live --i-understand-live-trading
```

The live runner has a hard guardrail of at most `5` complete-set contracts per
market. By default it uses Polymarket's gasless relayer to approve/split pUSD
complete sets, places a favorite sell limit at the paper-estimated immediate
exit price, and places the underdog sell limit at `0.70`.

The backtest-driven favorite-hold live test is separate from the split strategy.
It buys the favorite directly, caps worst-case collateral at `$5` per market,
and is dry-run by default:

```bash
uv run tennis-lab-live \
  --strategy buy-favorite-hold \
  --min-volume 10000 \
  --max-volume 50000 \
  --buy-favorite-min-price 0.70 \
  --buy-favorite-max-price 0.75 \
  --max-spend-per-market 5 \
  --duration-minutes 60
```

The dog take-profit live strategy buys the underdog before match start and places
a take-profit sell limit. It uses fill-or-kill for the entry buy, caps worst-case
spend at `$5`, and is dry-run by default:

```bash
TENNIS_LAB_KEYCHAIN_SERVICE=tennis-lab-polymarket-dog \
  uv run tennis-lab-live \
  --strategy dog-take-profit \
  --db data/tennis_lab_dog_live.sqlite \
  --min-volume 0 \
  --dog-max-entry-price 0.47 \
  --dog-take-profit-target 0.50 \
  --max-spend-per-market 5 \
  --max-open-markets 50 \
  --duration-minutes 180
```

Submitting real orders requires explicit flags:

```bash
TENNIS_LAB_KEYCHAIN_SERVICE=tennis-lab-polymarket-dog \
  uv run tennis-lab-live \
  --strategy dog-take-profit \
  --db data/tennis_lab_dog_live.sqlite \
  --min-volume 0 \
  --dog-max-entry-price 0.47 \
  --dog-take-profit-target 0.50 \
  --max-spend-per-market 5 \
  --max-open-markets 50 \
  --duration-minutes 180 \
  --live \
  --i-understand-live-trading
```

If a direct CTF split needs to be recovered back to pUSD:

```bash
uv run tennis-lab-recover-direct-split --slug <market-slug> --contracts 5
uv run tennis-lab-recover-direct-split --slug <market-slug> --contracts 5 --live --i-understand-recovery
```

## Usage

Install/run with `uv`:

```bash
uv run tennis-lab-collect --once
```

Run a short collector loop:

```bash
uv run tennis-lab-collect --poll-seconds 30 --duration-minutes 60
```

Data is written to:

```text
data/tennis_lab.sqlite
```

This project does not place real orders. It only reads public Gamma/CLOB data and
simulates fills from the current bid ladder unless you explicitly use
`tennis-lab-live --live --i-understand-live-trading`.
