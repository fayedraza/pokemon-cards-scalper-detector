# TCGdex fields available for Scalpability Risk scoring

Source: live lookups against `https://api.tcgdex.net/v2/en` (keyless, no auth).
Sets inspected: `sv08.5` Prismatic Evolutions, `me02` Phantasmal Flames,
`me06` Delta Reign, `mep` MEP Black Star Promos, plus individual cards from
`sv04.5`, `sv10.5b`, `swsh7`.

## 1. Endpoints and what they return

| Endpoint | Returns | Notes |
|---|---|---|
| `GET /en/sets` | `[{id, name, logo?, symbol?, cardCount{total, official}}]` | **No `releaseDate`**. Roughly chronological order, not guaranteed. `logo`/`symbol` often missing. Includes TCG Pocket (digital) sets: ids `A1`, `A1a`, `A2`, …, `B1`, `B2a`, `P-A`. Exclude them for a physical shop (e.g. regex `^[AB]\d|^P-A$`). |
| `GET /en/sets/{setId}` | `id, name, releaseDate (YYYY-MM-DD), serie{id,name}, abbreviation.official, legal{standard,expanded}, cardCount{total, official, normal, holo, reverse, firstEd}, cards[]` | `cards[]` items are **brief only**: `{id, localId, name, image?}`. `image` can be absent (all of `mep`). |
| `GET /en/cards/{cardId}` | Full card (fields below) | Needed for **every** card to get rarity/illustrator/variants → N+1 calls (180 for `sv08.5`). |
| `GET /en/cards?name=…` | Brief cards, name filter | Not useful for batch scoring; no rarity in the result. |

Secret/numbered-over-set signal: `localId` (zero-padded string, e.g. `"161"`; can be non-numeric, e.g. `mep-Museum`) compared to `set.cardCount.official`.
A card with numeric `localId > official` is a "secret" (above set number) card.
Examples: `sv08.5` official 131 / total 180 → `161` Umbreon ex is above set number.
Promo sets report `official: 0` → skip this rule for them.

## 2. Card detail fields relevant to scoring

| Field | Type | Example(s) seen | Scoring use |
|---|---|---|---|
| `rarity` | string | see §3 | Primary tier signal |
| `category` | `"Pokemon"` / `"Trainer"` / (Energy) | `Trainer` for Ortega | Trainer full-arts score lower than Pokémon unless SIR |
| `trainerType` | string | `Item`, `Supporter` | Supporter SIRs ("waifu" cards) can be chase cards |
| `illustrator` | string | `YASHIRO Nanaco`, `AKIRA EGAWA`, `takuyoa` **and** `Takuyoa` | Illustrator watchlist; **normalise case + trim** |
| `name` | string | `Umbreon ex`, `Mega Charizard X ex` | Fallback Pokémon match when `dexId` missing |
| `dexId` | int[] | `[197]` Umbreon, `[6]` Charizard | Pokémon watchlist key (language-independent). **Missing on `me06-138`/`me06-141`** (newest set) → fall back to name |
| `cameoDexIds` | int[] (optional) | `me02-125`: `[4,5,6]`; `sv08.5-161`: `[1024]` | Optional small bonus for popular Pokémon in the artwork |
| `suffix` | string (optional) | `ex`, `EX` (both seen for Mega ex) | Rule-box Pokémon; **compare case-insensitively** |
| `stage` | string | `Basic`, `Stage1`, `Stage2`, `VMAX` | Minor |
| `variants` | `{normal, reverse, holo, firstEdition, wPromo}` booleans | | Coarse print-variant flags |
| `variants_detailed[]` | `{type, size, foil?, stamp?[], thirdParty{cardmarket,tcgplayer,cardtrader?}, variantId, pricing}` | `foil: "gold"` (hyper rares), `"pokeball"`, `"masterball"` (PRE reverse holos); `stamp: ["set-logo"]` | Special variant detection: gold / masterball foil, stamped promo variants |
| `set.id`, `set.name`, `set.cardCount.official/total` | | | Secret-number rule, promo detection |
| `regulationMark`, `legal.standard` | `"H"`, `"I"`, `"J"`; bool | | Optional playability demand signal |
| `updated` | ISO datetime | | Cache invalidation |
| `pricing.cardmarket` (EUR) / `pricing.tcgplayer` (USD) | `avg, low, trend, avg1/7/30`; per-finish `{lowPrice, midPrice, highPrice, marketPrice}` | Umbreon ex SIR market $1003.99; Terapagos gold HR $8.36 | **Market, not catalog**. Optional. May be absent/`null` for unreleased sets; `highPrice` has absurd outliers (5000 on a $6 card), never use it |

Data quirks to handle in code:
- Rarity casing inconsistent (`"Ultra Rare"` vs `"Double rare"`); match lowercase.
- Illustrator casing inconsistent (`takuyoa`/`Takuyoa`).
- Weakness value `"×2"` vs `"x2"` (irrelevant for scoring, but don't parse strictly).
- Attack text can contain HTML (`<span class="energy-symbol …">`), irrelevant here.
- `image` may be missing; build `${image}/high.webp` only when present.
- Pricing timestamps are in the future-dated snapshot format the API returns; treat as opaque.

## 3. Rarity strings observed and suggested tiers

Values actually returned by the API (verbatim), grouped into suggested tiers.
Weights are a starting point for the rubric owner, not a decision.

| Tier | Rarity strings (lowercase match) | Seen on | Typical chase level |
|---|---|---|---|
| T0 base | `common`, `uncommon` | sv08.5-001 | none |
| T1 | `rare`, `holo rare` (older eras) | n/a | low |
| T2 | `double rare`, `ace spec rare`, `shiny rare` | sv08.5-060, sv08.5-131, sv04.5-120 | low–medium |
| T3 | `ultra rare`, `illustration rare` | sv08.5-141 (trainer FA), me02-109, me02-095 | medium (Pokémon UR/IR higher than trainer UR) |
| T4 | `hyper rare` (gold) | sv08.5-180 | medium (gold Terapagos was cheap; don't over-weight) |
| T5 | `special illustration rare`, `secret rare` (SWSH alt arts), `black white rare`, `mega hyper rare` | sv08.5-161, me02-125, sv04.5-234, swsh7-215, sv10.5b-172, me02-130, me06-141 | high (all observed > $150) |
| Promo (override candidate) | `promo` | mep-023 | depends; flag as "restockable?" for the human-override step |

Unlisted strings (e.g. `shiny ultra rare`, `amazing rare`, `radiant rare`, `classic collection`, `none`, TCG Pocket diamond/star rarities) should go to a default tier and be logged, not crash.

## 4. Live examples (for tests / fixtures)

| Card id | Name | Rarity | Illustrator | localId/official | Special variant | TCGplayer market (USD) |
|---|---|---|---|---|---|---|
| sv08.5-001 | Exeggcute | Common | Iori Suzuki | 001/131 | pokeball, masterball reverse | 0.06 |
| sv08.5-060 | Umbreon ex | Double rare | takuyoa | 060/131 | set-logo stamp variant | 6.32 |
| sv08.5-131 | Treasure Tracker | ACE SPEC Rare | inose yukie | 131/131 | — | 0.27 |
| sv08.5-141 | Ortega (Supporter) | Ultra Rare | Teeziro | 141/131 | — | 0.60 |
| sv08.5-161 | Umbreon ex | Special illustration rare | YASHIRO Nanaco | 161/131 | — | 1003.99 |
| sv08.5-180 | Terapagos ex | Hyper rare | 5ban Graphics | 180/131 | gold | 8.36 |
| me02-095 | Ludicolo | Illustration rare | Jerky | 095/94 | — | 1.88 |
| me02-109 | Mega Charizard X ex | Ultra Rare | takuyoa | 109/94 | — | 20.25 |
| me02-125 | Mega Charizard X ex | Special illustration rare | danciao | 125/94 | cameo 4,5,6 | 505.10 |
| me02-130 | Mega Charizard X ex | Mega Hyper Rare | Takuyoa | 130/94 | gold | 176.99 |
| me06-138 | Mega Rayquaza ex | Special illustration rare | Kazuki Minami | 138/103 | no dexId | 244.79 |
| mep-023 | Mega Charizard X ex | Promo | Saboteri | 023/0 | no image | 22.56 |
| swsh7-215 | Umbreon VMAX | Secret Rare | KEIICHIRO ITO | 215/203 | — | 2051.14 |
| sv10.5b-172 | Zekrom ex | Black White Rare | takuyoa | 172/86 | — | 464.40 |
| sv04.5-234 | Charizard ex | Special illustration rare | AKIRA EGAWA | 234/91 | — | 228.16 |

Prices are a snapshot and will drift; assert on rarity/illustrator/ids in tests, not on prices.

## 5. Observations relevant to the rubric (not decisions)

- Rarity tier alone separates the hot spots well: every T5 sample was ≥ $150; T2–T3 samples were mostly < $25.
- Same Pokémon across tiers (Mega Charizard X ex: UR $20 → MHR $177 → SIR $505 → promo $23) shows the Pokémon bonus should add to the rarity tier, not replace it.
- Eeveelutions (dexId 133-136, 196, 197, 470, 471, 700), Charizard (6), Pikachu (25), Rayquaza (384) and Umbreon (197) appear as top chase cards in the samples. These are candidates for a configurable watchlist.
- Illustrators on top-priced cards in the sample: YASHIRO Nanaco, AKIRA EGAWA, danciao, Kazuki Minami, KEIICHIRO ITO. `takuyoa` appears on both cheap and expensive cards, so they're a weak signal alone. Keep the list in config.
- Prismatic Evolutions' masterball reverse holos (~$1 on commons) show that the special-foil signal should be small unless combined with a popular Pokémon.
