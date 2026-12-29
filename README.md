# Scalpability Risk agent

Pull every card of an upcoming or recent Pokémon TCG set from the free, keyless
[TCGdex API](https://api.tcgdex.net/v2/en), score each card's **Scalpability Risk (0–100)**
with your rubric, and see the batch's lowest, highest and average risk. When you know a card
is overprinted or an easily restocked promo, override its score with a reason: the override is
logged and the stats are recalculated.

Scores and stats are computed by deterministic code. The optional Claude agent only
orchestrates the same tools and never invents numbers.

## Install

Requires Python 3.11+. Run these from the project root:

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Quick start (no API key needed)

Run `scalp` from the project root. The default config paths (`config/settings.toml` and
`config/scalpability_rubric.toml`) are relative to it.

```bash
scalp sets --search prismatic                 # find a set id
scalp score sv08.5 --top 20                   # fetch + score every card, show the 20 riskiest
scalp explain sv08.5 161                      # why sv08.5-161 scored what it did
scalp override mep 023 --score 10 \
  --reason-code restockable_promo \
  --reason "Distributor restocks this promo monthly"
scalp stats mep                               # lowest / highest / average with overrides
scalp revert mep 023 --reason "Restock fell through"
scalp log mep                                 # override history
scalp score sv08.5 --json > sv08.5.json       # full batch for spreadsheets/scripts
```

- **Card ids:** you can give the full id (`sv08.5-161`) or just the number within the set (`161`).
- **Reason codes:** `overprinted`, `restockable_promo`, `low_demand`, `high_demand`, `other`.
  The free-text `--reason` is required and logged verbatim.
- **Overrides stick to the set:** they are kept per set and card, so they survive re-running
  `scalp score` (for example after the set's card list grows, or after a rubric change).
- **`--refresh`:** re-downloads cards and ignores the local cache.

## Claude agent (optional)

```bash
cp .env.example .env    # then set ANTHROPIC_API_KEY in .env (or export it in your shell)
scalp agent sv08.5
```

- **What it does:** the agent scores the set, points out the chase-card hotspots and flagged
  cards, and logs your overrides.
- **What it needs from you:** before logging an override, it needs your score and your
  reason. The reason must be your own words, and the score must be one you typed.
- **Confirmation:** you confirm each override with y/N. You can turn this off with
  `agent.confirm_overrides = false` in `config/settings.toml`.

## Configuration

| File / variable | Purpose |
|---|---|
| `config/scalpability_rubric.toml` | Rubric points, rarity tiers and watchlists. Edit it, then re-run `scalp score`. |
| `config/settings.toml` | TCGdex URL, concurrency, data dir and the Claude model id. |
| `.env` | Loaded automatically if present. Variables you have already exported win. Use `--env-file PATH` for another file. |
| `ANTHROPIC_API_KEY` | Needed only for `scalp agent`. Never put it in a config file. |
| `SCALP_MODEL` | Overrides `agent.model` (default `claude-opus-5-5`). |
| `SCALP_DATA_DIR`, `SCALP_RUBRIC`, `SCALP_SETTINGS` | Override the paths. Use absolute paths to run from elsewhere. |
| `TCGDEX_BASE_URL`, `TCGDEX_CONCURRENCY` | TCGdex endpoint, and parallel requests (lower this if you see HTTP 429). |

### Local data

Everything local lives under `data/`, which git ignores:

- `data/cache/` holds the cached card JSON.
- `data/batches/` holds the scored batch snapshots.
- `data/overrides/<set>.jsonl` holds the append-only override logs.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Data or config problem (bad rubric, damaged override log, nothing scorable) |
| 2 | Bad argument, unknown set or card, or invalid override |
| 3 | TCGdex unreachable |

## Tests

```bash
pytest
```

The tests use recorded fixtures and temp directories, so they need no network access and no API key.
