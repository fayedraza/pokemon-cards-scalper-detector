# Scalpability Risk agent: architecture

## 1. Goals

1. Fetch every card of a TCGdex set (keyless `https://api.tcgdex.net/v2/en`).
2. Score each card 0–100 with the rubric in `config/scalpability_rubric.toml`.
3. Report per-card scores plus the batch's lowest, highest and average scores.
4. Let the owner refute a score with an override and a reason. The override is logged (append-only) and the stats are recalculated.
5. Expose all of this both as a plain CLI (no LLM) and as a Claude tool-calling agent.

Scoring and stats are pure functions. Claude never invents a number. It only calls tools that return them.

## 2. Package layout

```
pyproject.toml
.gitignore
config/
  scalpability_rubric.toml   # rubric weights + watchlists (owner-editable)
  settings.toml              # model id, base URL, concurrency, paths (env overrides)
docs/
  architecture.md
  tcgdex-scoring-fields.md
src/scalp_agent/
  __init__.py
  config.py                  # load settings.toml + env; load & validate rubric; rubric hash
  models.py                  # pydantic data models (section 3)
  tcgdex/
    __init__.py
    client.py                # async httpx client: list_sets, get_set, get_card, fetch_set_cards
    cache.py                 # on-disk JSON cache keyed by card id (invalidated on `updated`)
  scoring/
    __init__.py
    rubric.py                # Rubric pydantic model mirroring the TOML
    signals.py               # pure extractors: tier, is_secret, special_foil, is_promo, pokemon/illustrator hits
    scorer.py                # score_card(card, set, rubric) -> CardScore ; score_batch(...) -> Batch
  stats.py                   # compute_stats(scores) -> BatchStats
  overrides/
    __init__.py
    log.py                   # append-only JSONL writer/reader
    apply.py                 # replay log onto a Batch -> effective scores
  batches.py                 # save/load batch snapshots (data/batches/)
  agent/
    __init__.py
    tools.py                 # Claude tool schemas + dispatch to the functions above
    loop.py                  # conversation loop (Anthropic Messages API)
    prompts.py               # system prompt
  cli.py                     # Typer app, entry point `scalp`
tests/
  fixtures/                  # recorded TCGdex JSON for the cards in tcgdex-scoring-fields.md §4
  test_signals.py
  test_scorer.py             # asserts the hand-computed scores below
  test_stats.py
  test_overrides.py
data/                        # git-ignored: cache/, batches/, overrides/
```

Dependencies (upper-bounded at the major versions known):
- `httpx>=0.27,<1`
- `pydantic>=2.6,<3`
- `typer>=0.12,<1`
- `anthropic>=0.40,<1`
- `rich>=13,<15` (tables)
- Python `>=3.11` (stdlib `tomllib`)
- Dev: `pytest>=8,<9`, `pytest-asyncio>=0.23,<1`, `respx>=0.21,<1` (httpx mocking)

## 3. Data models (`models.py`, pydantic v2)

All models use `model_config = ConfigDict(extra="ignore")` so new TCGdex fields don't break parsing.

```python
class SetCount(BaseModel):
    total: int | None = None
    official: int | None = None

class SetBrief(BaseModel):          # GET /sets item
    id: str
    name: str
    cardCount: SetCount | None = None

class CardBrief(BaseModel):         # set.cards[] item
    id: str
    localId: str
    name: str
    image: str | None = None

class SetDetail(BaseModel):         # GET /sets/{id}
    id: str
    name: str
    releaseDate: str | None = None
    cardCount: SetCount
    cards: list[CardBrief] = []

class VariantDetail(BaseModel):
    type: str | None = None
    foil: str | None = None
    stamp: list[str] | None = None

class CardSetRef(BaseModel):
    id: str
    name: str
    cardCount: SetCount | None = None

class Card(BaseModel):              # GET /cards/{id}, subset used for scoring
    id: str
    localId: str
    name: str
    category: str | None = None
    rarity: str | None = None
    illustrator: str | None = None
    dexId: list[int] | None = None
    cameoDexIds: list[int] | None = None
    suffix: str | None = None
    trainerType: str | None = None
    variants_detailed: list[VariantDetail] | None = None
    set: CardSetRef
    image: str | None = None
    updated: str | None = None
    pricing: dict | None = None      # kept opaque; only read when market.enabled

class ScoreComponent(BaseModel):
    key: str            # "rarity:T5", "secret_number", "chase_pokemon:197", "promo_cap", ...
    points: int         # signed contribution (promo_cap/clamp recorded as the delta applied)
    detail: str         # human-readable why

class CardScore(BaseModel):
    card_id: str
    name: str
    local_id: str
    rarity: str | None
    tier: str
    rubric_score: int                 # 0-100, deterministic
    components: list[ScoreComponent]
    flags: list[str]                  # e.g. ["restockable?", "unknown_rarity", "no_dexid_name_match"]
    override_score: int | None = None # filled by replaying the override log
    override_reason: str | None = None
    @property
    def effective_score(self) -> int:
        return self.override_score if self.override_score is not None else self.rubric_score

class Extreme(BaseModel):
    score: int
    card_ids: list[str]               # all cards tied at this score

class BatchStats(BaseModel):
    count: int
    lowest: Extreme
    highest: Extreme
    average: float                    # mean of effective scores, rounded to 1 decimal
    overridden_count: int

class Batch(BaseModel):
    batch_id: str                     # f"{set_id}-{utc yyyymmddThhmmss}"
    set_id: str
    set_name: str
    release_date: str | None
    created_at: datetime
    rubric_version: str
    rubric_hash: str                  # sha256 of the rubric file bytes, first 12 hex chars
    scores: list[CardScore]
    failed_card_ids: list[str] = []   # lookups that failed after retries (excluded from stats, reported)
    stats: BatchStats
```

Stats rule: computed from `effective_score` over all successfully scored cards. They are recomputed whenever the override log is replayed. Nothing is stored incrementally.

## 4. Scoring algorithm (`scoring/`)

For each card:
1. **Tier:** `rarity.strip().lower()` is looked up in the tier labels. If there's no match, use `default_tier` and add the flag `unknown_rarity`.
2. **Secret number:** apply when `localId.isdigit()`, `set.cardCount.official > 0` and `int(localId) > official`.
3. **Special foil:** apply when any `variants_detailed[].foil.lower()` is in `special_foils`.
4. **Chase Pokémon:** apply when `dexId ∩ watchlist dex` is non-empty. If `dexId` is missing, use a whole-word name match on the lowercase name and add the flag `no_dexid_name_match`.
5. **Cameo:** apply when `cameoDexIds ∩ watchlist dex` is non-empty.
6. **Illustrator:** apply when `illustrator.strip().lower()` is in the watchlist.
7. **Trainer penalty:** apply when `category == "Trainer"` and the tier is not exempt.
8. **Market:** apply only if `market.enabled`, reading only `marketPrice`. Skip it silently when the price is null.
9. **Sum.** If the card is a promo (any of the rarity label, official == 0 or the set-name suffix), apply `min(sum, cap)` and add the flag `restockable?`.
10. **Clamp** to `[min, max]`.

Every step that changes the score appends a `ScoreComponent`, so the CLI can show why a card scored the way it did.

Expected test values, from the researcher's fixtures:

| Card | Score |
|---|---|
| sv08.5-161 | 95 |
| swsh7-215 | 95 |
| me02-125 | 100 |
| me02-130 | 60+5+5+20 = 90 |
| sv08.5-180 | 50 |
| sv08.5-060 | 40 |
| sv08.5-141 | 30 |
| mep-023 | 30, `restockable?` |
| sv08.5-001 | 5 |
| me06-138 | 60+5+20+10 = 95, `no_dexid_name_match` |

## 5. TCGdex client (`tcgdex/`)

- `list_sets(include_pocket=False)` excludes ids matching `^[AB]\d|^P-A$` unless asked.
- `get_set(set_id)` and `get_card(card_id)`.
- `fetch_set_cards(set_id)` runs `get_set`, then all `get_card` calls concurrently under an `asyncio.Semaphore(settings.concurrency)` (default 8).
- Each request uses a 15 s timeout and up to 3 retries with exponential backoff on 5xx, 429 and network errors. A 404 is not retried.
- Cache: `data/cache/cards/{card_id}.json`. `--refresh` bypasses it. Set details are never cached because their card list can change for upcoming sets.
- Failed cards go into `Batch.failed_card_ids` and are never silently dropped.

## 6. Override log (`overrides/`)

- **File:** `data/overrides/{set_id}.jsonl`. It is append-only, one JSON object per line, UTF-8. Overrides are keyed by **set and card**, not by batch, so a re-fetch or re-score of the same set keeps your overrides. Each line records the rubric score at the time the override was made, so you can see later whether the rubric has changed since.
- **Event schema:**

```json
{
  "event_id": "5f0c9e2a-1b7d-4c1e-9a52-0d3f6b1e8a11",
  "timestamp": "2025-01-17T14:03:22Z",
  "action": "override",
  "set_id": "mep",
  "card_id": "mep-023",
  "card_name": "Mega Charizard X ex",
  "batch_id": "mep-20250117T140010",
  "rubric_version": "draft-1",
  "rubric_hash": "3fa9c1d2e4b7",
  "rubric_score": 30,
  "previous_effective_score": 30,
  "override_score": 10,
  "reason_code": "restockable_promo",
  "reason": "Distributor confirmed restock every month",
  "source": "cli",
  "stats_before": {"count": 30, "lowest": 0, "highest": 100, "average": 41.2},
  "stats_after":  {"count": 30, "lowest": 0, "highest": 100, "average": 40.5}
}
```

- **`action`:**
  - `"override"` sets a new score. A later override on the same card replaces the earlier one.
  - `"revert"` removes the active override. `override_score` is `null` and `reason` is required.
- **`reason_code` enum:** `overprinted`, `restockable_promo`, `low_demand`, `high_demand`, `other`. **`reason` is free text and required**, with a minimum of 3 characters.
- **`source`:** `"cli"` or `"agent"`. When Claude logs an override, the reason must be the owner's words, not Claude's.
- **Validation:** the score is an integer from 0 to 100, and the card must exist in the batch.
- **Replay:** read lines in order. The last event per card wins. A `revert` clears the override.
- `stats_before` and `stats_after` are an audit convenience. Truth is always recomputed by replay.

## 7. CLI (`cli.py`, Typer, entry point `scalp`)

| Command | Purpose |
|---|---|
| `scalp sets [--include-pocket] [--search TEXT]` | List sets (id, name, card count). |
| `scalp score SET_ID [--top N] [--min-score S] [--json] [--refresh]` | Fetch and score every card, save a batch snapshot, replay overrides. Prints a table sorted by score (desc) with columns: id, name, rarity, tier, rubric score, override, effective score and flags. Then prints lowest, highest (with card ids) and average. Warns about failed lookups and unknown rarities. |
| `scalp explain SET_ID CARD_ID` | Show the component breakdown for one card from the latest batch. |
| `scalp override SET_ID CARD_ID --score N --reason-code CODE --reason TEXT` | Append an override event, then print the old vs new lowest, highest and average. |
| `scalp revert SET_ID CARD_ID --reason TEXT` | Append a revert event and print the recalculated stats. |
| `scalp stats SET_ID` | Show stats for the latest batch with overrides applied. |
| `scalp log SET_ID [--card CARD_ID]` | Print override history. |
| `scalp agent [SET_ID]` | Interactive Claude session (section 8). |

The `--json` output is `Batch.model_dump(mode="json")`, which is stable for spreadsheets and scripts. Exit codes: 0 for success, 2 for a bad argument or unknown card, 3 when TCGdex is unreachable.

## 8. Agent loop (`agent/`)

- Uses the Anthropic Messages API with tool use. The model id comes from `settings.toml` and the env var `SCALP_MODEL`, with default `claude-opus-5-5`. Requires `ANTHROPIC_API_KEY`. No `temperature`, `top_p`, `top_k` or forced `tool_choice` is sent, so Claude chooses tools on its own.
- Tools are thin wrappers over the same functions the CLI uses:

| Tool | Input | Returns |
|---|---|---|
| `list_sets` | `{search?: string}` | Up to 50 matching sets. |
| `score_set` | `{set_id, refresh?: bool}` | `batch_id`, stats, the top 10 cards, all flagged cards and failed ids. Not all 180 cards, to save tokens. |
| `get_card_scores` | `{set_id, min_score?, tier?, card_ids?[], limit?<=50}` | Filtered `CardScore`s with components. |
| `apply_override` | `{set_id, card_id, override_score, reason_code, reason}` | The event plus stats before and after. |
| `revert_override` | `{set_id, card_id, reason}` | Same as `apply_override`. |
| `get_override_log` | `{set_id, card_id?}` | Events. |

- **System prompt rules:**
  - Never state a score or stat that didn't come from a tool result.
  - Call `apply_override` only after the owner has given both a score and a reason in this conversation. Pass the reason through verbatim.
  - After every override, restate the new lowest, highest and average.
  - Point out `restockable?` and `unknown_rarity` cards as candidates for review.
- **Loop:** send messages, run every `tool_use` block, append the `tool_result` blocks, and repeat until there are no more tool calls. Stop at 20 tool rounds per user turn as a safety cap. Tool errors return `is_error: true` with the message, so Claude can recover.

## 9. Configuration (`config/settings.toml`, env overrides)

| Key | Env | Default |
|---|---|---|
| `tcgdex.base_url` | `TCGDEX_BASE_URL` | `https://api.tcgdex.net/v2/en` |
| `tcgdex.concurrency` | `TCGDEX_CONCURRENCY` | `8` |
| `tcgdex.timeout_s` | | `15` |
| `paths.data_dir` | `SCALP_DATA_DIR` | `data` |
| `paths.rubric` | `SCALP_RUBRIC` | `config/scalpability_rubric.toml` |
| `agent.model` | `SCALP_MODEL` | `claude-opus-5-5` |
| `agent.max_tokens` | | `4096` |
| `agent.max_tool_rounds` | | `20` |

## 10. .gitignore

The project ignores the following:
- `.env`
- `data/`
- `__pycache__/`
- `*.pyc`
- `.pytest_cache/`
- `.venv/`
- `dist/`
- `build/`
- `*.egg-info/`
- `.mypy_cache/`
- `.ruff_cache/`
