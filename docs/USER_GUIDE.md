# Gefion User Guide

## ML overview (conceptual)

Gefion’s ML workflow (high level) is:
1. Ingest daily price data (OHLCV) into TimescaleDB
2. Compute technical indicators/derived features and store them in the feature store
3. Build training datasets (rolling windows) and labels (forward returns for 7/30/90d, plus optional “big move” classification labels)
4. Train a multi-horizon model that predicts return *distributions* (quantiles) rather than a single number
5. Store predictions in dedicated prediction tables and validate with point-in-time backtests before turning them into tradeable signals

For details, start at `docs/archive/ml/README.md` (index), then read `docs/archive/ml/HIGHLEVEL.md` (vision) and `docs/archive/ml/ML_SYSTEM_DESIGN.md` (schemas/pipelines). For backlog and future plans, see `.specify/memory/backlog.md`.

### ML via Docker (GPU if available, CPU otherwise)

Use the `ml` Docker image for training/inference with optional GPU acceleration. The image includes a CUDA-enabled PyTorch build and automatically falls back to CPU when no GPU is available.

**How it works:**
- `docker compose run --rm ml` runs the Gefion CLI inside a container
- Same commands as local Gefion, just prefixed with `docker compose run --rm ml`
- Container has ML dependencies pre-installed (XGBoost, LightGBM, PyTorch)
- `--gpus all` exposes host NVIDIA GPUs to the container (requires nvidia-container-toolkit)

**Examples:**

```bash
# Check device (CPU or GPU)
docker compose run --rm ml Gefion ml device

# Train model (CPU)
docker compose run --rm ml Gefion ml train --dataset-name mvp --dataset-version v1 --model-name test --model-version 20251217

# Train model (GPU accelerated)
docker compose run --rm --gpus all ml Gefion ml train --dataset-name mvp --dataset-version v1 --model-name test --model-version 20251217

# Generate predictions
docker compose run --rm ml Gefion ml predict --model-name test --model-version 20251217 --prediction-date 2024-12-14 --symbols AAPL,MSFT
```

**When to use Docker vs local:**
- **Docker**: Clean environment, GPU support without local CUDA install, reproducible builds
- **Local**: Faster iteration, easier debugging, direct file access

### ML Workflow (End-to-End)

#### 1. Build ML Dataset

`dataset-build` registers a dataset configuration in `ml_datasets` and writes a manifest JSON file. With `--export`, it also exports CSVs (`prices.csv`, `features.csv`, `labels.csv`) into the same output directory.

Example (symbols):
```bash
gefion ml dataset-build \
  --name mvp --version v1 \
  --symbols IBM,MSFT \
  --horizons 7,30,90 \
  --weak-thresholds 0.02,0.05,0.10 \
  --strong-thresholds 0.05,0.10,0.20 \
  --out-dir datasets/mvp \
  --export
```

Example (exchange + optional limit):
```bash
gefion ml dataset-build \
  --name nasdaq_mvp --version v1 \
  --exchange NASDAQ --limit 100 \
  --horizons 7,30,90 \
  --weak-thresholds 0.02,0.05,0.10 \
  --strong-thresholds 0.05,0.10,0.20 \
  --out-dir datasets/nasdaq_mvp \
  --export
```

**Bounded memory (#209).** `--export` writes prices and labels in batches of
symbols (default 200; tune with `--symbol-batch-size`), so peak memory stays
roughly flat regardless of universe size — a multi-year, multi-thousand-symbol
build no longer needs to hold the whole universe's price/label history in
memory at once. Batches are chosen by SYMBOL, never by date, since a symbol's
forward-return labels need its whole history in one place. If even a single
symbol's own history would overflow the row guardrail, the build refuses up
front with a message naming the limit — narrow `--start-date`/`--end-date` or
lower `--symbol-batch-size` and retry.

**Coverage-bias audit (#191).** During `--export`, once the feature matrix and
labels are assembled, every feature's coverage is audited automatically —
overall, and by **exchange** and **sector** cohort. The dataset build is where
features meet the universe and bias enters the model: a data-gated feature with
uneven coverage (the canonical case — fundamentals ~99% covered on NASDAQ but
0% on NYSE) lets a model learn a **data artifact** ("missing PE ratio" becomes a
proxy for "is-NYSE") as if it were signal. The audit flags two shapes:

- **Cohort disparity** — for a partial-coverage feature, a max-vs-min cohort
  coverage gap `>= 0.30` (default) among cohorts with `>= 30` members.
- **Missing-not-at-random (MNAR)** — the feature's missingness indicator
  correlates with the label (`|point-biserial| >= 0.10`, default).

Market-scope / macro features (not per-stock) carry no exchange/sector cohort
and are skipped for cohort analysis. Thresholds are tunable module constants in
`gefion.ml.coverage` (`MIN_COHORT_SIZE`, `COVERAGE_DISPARITY_THRESHOLD`,
`MNAR_LABEL_THRESHOLD`). The audit is **advisory and non-blocking**: the build
always proceeds. Per-feature coverage (overall + by cohort) is recorded in the
dataset provenance (`ml_datasets.universe.coverage` — every model carries its
coverage profile), and each flagged feature emits one reviewable **system
observation** (observer `coverage_audit`; see *System observations* below). A
human reviews the flags before training — observations never act (#144).

#### 2. Train Models

Train quantile regression models for each horizon:

```bash
gefion ml train \
  --dataset-name mvp \
  --dataset-version v1 \
  --model-name mvp_model \
  --model-version 20251214 \
  --algorithm quantile_regression \
  --out-dir models
```

**Supported Algorithms:**

- `quantile_regression` - sklearn QuantileRegressor (default, fast, linear)
- `xgboost` - XGBoost quantile regression (requires `pip install gefion[ml_extended]'`)
- `lightgbm` - LightGBM quantile regression (requires `pip install gefion[ml_extended]'`)

The command trains 3 quantile models (q10, q50, q90) per horizon and saves artifacts to `models/mvp_model_20251214_hN/`.

#### 3. Generate Predictions

Generate predictions for symbols on a specific date:

```bash
# Predict for specific symbols
gefion ml predict \
  --model-name mvp_model \
  --model-version 20251214 \
  --prediction-date 2024-12-14 \
  --symbols IBM,MSFT,AAPL

# Predict for exchange
gefion ml predict \
  --model-name mvp_model \
  --model-version 20251214 \
  --prediction-date 2024-12-14 \
  --exchange NASDAQ \
  --limit 500
```

Fetches features from `computed_features`, generates q10/q50/q90 predictions, stores in `quantile_predictions`.

#### 3b. Vintage models and the point-in-time backfill (spec 012)

A **vintage model** is trained strictly on data up to a declared cutoff:
build the dataset with `--end-date YYYY-MM-DD` (prices/features are bounded
at the cutoff; labels are bounded so no outcome window peeks past it) and
the trained model records the cutoff durably in its provenance. Everything
after the cutoff is then genuinely out-of-sample.

```bash
# 1. Vintage dataset: nothing after 2022-12-31 reaches training.
#    --start-date is a plain window bound (recency/size, no causality
#    weight); --end-date is the cutoff and carries all the causality.
gefion ml dataset-build --name prod --version v2022   --exchange NASDAQ --horizons 30   --start-date 2020-01-01 --end-date 2022-12-31 --export

# 2. Train (the cutoff lands in the model's provenance automatically)
gefion ml train --dataset-name prod --dataset-version v2022   --model-name prod_model --model-version v2022 --algorithm quantile_regression

# 3. Point-in-time backfill: one prediction per post-cutoff trading day
gefion ml predict-backfill --model-name prod_model --model-version v2022
```

`ml predict-backfill` fills every post-cutoff trading day the model has not
predicted yet, over the model's own dataset universe. It is resumable
(starts after the last stored prediction — the nightly top-up is the same
command), idempotent (the predictions primary key dedups), and
lookahead-proof: a model without a recorded cutoff refuses, and `--end` at
or before the cutoff refuses (in-sample predictions are not signals).

#### 3c. Predictions as discovery signals

`ml materialize-signals` exposes a vintage model's stored predictions
through existing molds only — no new storage surfaces:

```bash
gefion ml materialize-signals --model-name prod_model --model-version v2022
gefion macro derive --series model_outlook_q50,model_confidence_width
```

- Per-stock features named with the FULL model identity
  (`pred_q10_h30__prod_model_v2022`, `pred_q50_…`, `pred_q90_…`) so two
  vintages can never silently mix in a hunt.
- Two market-level series seeded into the spec-011 DB-resident dispatcher
  and computed by `macro derive` like breadth or dispersion:
  `macro_model_outlook_q50` (cross-sectional median q50 forecast) and
  `macro_model_confidence_width` (median q90−q10 spread — how unsure the
  model is today). Gaps stay gaps; nothing is fabricated.

These series are hunted with `regime discover start --signal-source
model_predictions` — see the discovery section. The model predictions are
signals **under test**, not validated forecasts; the meta-hunt is what
judges when (if ever) to trust them.

#### 4. Evaluate Performance

Evaluate model calibration on historical predictions:

```bash
gefion ml eval \
  --model-name mvp_model \
  --model-version 20251214 \
  --start-date 2024-01-01 \
  --end-date 2024-12-01
```

Computes calibration metrics (q10/q50/q90 coverage, pinball loss, IQR), stores in `model_performance`, prints evaluation report.

#### 5. Calibrate

Apply conformal calibration to correct quantile coverage on a holdout period:

```bash
gefion ml calibrate \
  --model-name mvp_model \
  --model-version 20251214 \
  --start-date 2024-06-01 \
  --end-date 2024-12-01
```

Computes additive shift corrections so predicted quantiles achieve nominal coverage (10%, 50%, 90%). Saves `calibration.json` alongside model artifacts. Future predictions automatically apply the shifts.

## Setup
1. Copy `.env.example` to `.env` and set:
   - `DATABASE_URL` (e.g., `postgresql://gefion:gefionpass@localhost:5432/gefion`)
   - `ALPHAVANTAGE_API_KEY`
2. Start TimescaleDB: `docker compose up -d postgres`
3. Install: `python -m venv .venv && . .venv/bin/activate && pip install -e .`

## CLI Commands
`gefion --help` for all commands. Add `--json` for machine-readable output.

### Prices
```bash
gefion universe-ingest --exchange NASDAQ --timeframe auto --refresh-existing --max-workers 4 --writer-workers 1
```
- `--timeframe auto|compact|full`: auto skips symbols up-to-date (latest date = today) and chooses compact/full otherwise.
- `--refresh-existing`: upserts existing dates.
- `--writer-workers`: DB writers (default 1 to reduce lock contention).

Single symbol from file:
```bash
gefion prices-ingest --symbol IBM --input tests/fixtures/demo_time_series_daily_adjusted.json
```

### Indicators / features (tall store)
Run indicator features (local compute by default):
```bash
# Resume from last date (only compute new dates)
gefion feat-compute --features indicator_rsi_14,indicator_macd --exchange NASDAQ

# Recompute all dates (useful after fixing a feature function bug)
gefion feat-compute --features indicator_rsi_14,indicator_macd --exchange NASDAQ --refresh-existing
```
- Writes tall rows into `computed_features` (no wide table).
- `--max-workers` / `--writer-workers`: control fetch/write concurrency.
- Progress shows mode, queue depth, fetched count.

### Listings / Offline

Use `--listings-file <csv|json>` to bypass the API for universe selection and work with a pre-defined list of stocks.

**When and why to use offline listings:**

1. **Testing**: Work with a small subset of symbols without hitting the API
   ```bash
   echo "AAPL,MSFT,GOOGL" > test_symbols.csv
   gefion data-update --listings-file test_symbols.csv --timeframe auto
   ```

2. **Reproducibility**: Lock to a specific universe for consistent backtesting
   ```bash
   # Save current NASDAQ 100 to file
   gefion universe-ingest --exchange NASDAQ --limit 100   # then export via query_database / psql
   # Use same universe months later
   gefion data-update --listings-file nasdaq100_2024.csv
   ```

3. **Custom watchlist/portfolio**: Work with your own curated list of stocks
   ```bash
   # personal_portfolio.csv: AAPL,TSLA,NVDA,AMD...
   gefion feat-compute --listings-file personal_portfolio.csv
   ```

4. **Offline development**: Develop and test without internet or API access
   ```bash
   # Use saved listings file when API unavailable
   gefion data-update --listings-file cached_listings.json --timeframe compact
   ```

### Feature definitions
- Seed indicator feature metadata: `gefion feat-fx-import --dir feature-functions` (creates `stocks`, `feature_definitions`, `computed_features`, and seeds indicator definitions).
- Register a single feature definition from JSON:
```bash
gefion feat-def-import --definition '{
  "name": "my_feature",
  "function_name": "my_fx",
  "params": {"window": 30},
  "source_table": "stock_ohlcv",
  "source_column": "close",
  "store_table": "computed_features",
  "store_column": "value",
  "store_type": "double precision",
  "active": true
}'
```
Required keys: `name`, `function_name`, `store_table`, `store_column`. Optional: `params`, `source_table`, `source_column`, `store_type`, `active`.
- Ingestion commands look up `feature_definitions` to map columns -> feature IDs before writing to `computed_features`.
- **Registering a feature automatically creates the target table/column if it doesn't exist:**
  - For `computed_features` table: Ensures the hypertable exists (standard schema)
  - For custom tables: Creates table with columns `(data_id, date, <store_column>, source)` and indexes
  - This means you can register features without manually creating database schema first
- Trim feature data (left/right):
```bash
# Trim features only (doesn't touch prices by default)
gefion feat-trim --feature indicator_rsi_14,indicator_macd --before 2024-01-01

# Trim features AND underlying prices
gefion feat-trim --feature indicator_rsi_14 --before 2024-01-01 --trim-prices
```
Deletes rows in `computed_features` for the named features before/after the given dates. Use `--trim-prices` to also trim `stock_ohlcv` in the same window.

**Note:** Default behavior inverted from older versions - now features are trimmed independently unless you explicitly use `--trim-prices`.

Trim prices (also trims features by default):
```bash
# Trim prices AND all derived features
gefion prices-trim --before 2023-01-01 --symbols IBM,MSFT

# Trim prices only (keep computed features)
gefion prices-trim --before 2023-01-01 --symbols IBM,MSFT --no-trim-features
```
Removes price rows before/after the given dates. By default also trims all `computed_features` derived from those prices; use `--no-trim-features` to keep features.

Drop features and data (destructive):
```bash
gefion feat-drop --feature indicator_rsi_14 --drop-storage
```
Deletes rows from `computed_features` for the named features; with `--drop-storage` also drops non-`computed_features` store tables.
Data-only delete (keep definitions/schema):
```bash
gefion feat-drop --feature indicator_rsi_14 --data-only
```

### Update everything (prices + computed_features)
```bash
gefion data-update --exchange NASDAQ --timeframe auto --refresh-existing
```
- Fetches listings once, ingests prices, then ingests indicators into `computed_features`.
- Honors `--refresh-existing` to upsert.
- Processes symbols in small chunks to reduce DB pressure; keep writer workers low (default 1).

### Features management
- List: `gefion feat-def-list --json` — includes each definition's `function_status` (`active`/`disabled`/`missing`).
- Toggle: `gefion feat-fx-enable|feat-fx-disable <function>`, `gefion feat-def-enable|feat-def-disable <definition>` — no more JSON edit + reimport for lifecycle flips.
- Validate: `gefion feat-def-validate` reports orphaned definitions (their function is missing or disabled); `gefion feat-def-fix [--confirm]` deactivates them (dry-run by default; definitions are kept, never deleted — reactivate with `feat-def-enable`).
- Show one: `gefion feat-def-show --feature indicator_rsi_14 --json`
- Run features (indicators): `gefion feat-compute --features indicator_rsi_14,indicator_macd --exchange NASDAQ --refresh-existing`

### Fundamentals (sector, industry, company name)
Update company fundamentals from AlphaVantage OVERVIEW endpoint:
```bash
# Update stale fundamentals (skips stocks updated within 30 days)
gefion fundamentals-update

# Force update all stocks
gefion fundamentals-update --force

# Update specific number of stocks
gefion fundamentals-update --limit 50
```
- Stores `sector`, `industry`, `name` in the `stocks` table
- Tracks staleness with `updated_at` timestamp
- Required for cross-sectional sector/industry rankings

### Macro series (VIX, CPI, rates — non-stock data)
Market-level series live in their own home (`macro_series`), never shoehorned
into the stocks table. Adding one is configuration, not schema:
```bash
# Ingest VIX from FRED (keyless, back to 1990) and materialize macro_vix
gefion macro ingest --name vix --provider fred:VIXCLS --full

# The standing macro vocabulary (all FRED, keyless, decades of history):
gefion macro ingest --name t10y2y --provider fred:T10Y2Y --kind rate --full        # 10y-2y term spread
gefion macro ingest --name hy_oas --provider fred:BAMLH0A0HYM2 --kind rate --full  # high-yield credit spread
gefion macro ingest --name dollar_index --provider fred:DTWEXBGS --kind index --full    # trade-weighted broad dollar (017; envelope #160)
gefion macro ingest --name fed_funds --provider fred:DFF --kind rate --full
gefion macro ingest --name oil_wti --provider fred:DCOILWTICO --kind price --full  # WTI crude, 1986- (#160; the 2020-04-20 -36.98 print is real)

# Refresh EVERY registered external series incrementally (the nightly-chain
# form — 017; derived series have their own pipeline and are untouched):
gefion macro ingest --all

# derived market-shape series (no provider — computed from our own cross-section):
gefion macro derive                      # ALL derived series (repo seeds + every DB market function), incremental
gefion macro derive --series dispersion_20 --min-stocks 100

# Sector-state series (spec 013): per-sector relative strength + breadth,
# sectors discovered from stocks.sector (no hardcoded taxonomy)
gefion macro seed-sectors                # census-driven; sectors under --min-members (100) skipped
gefion macro derive --series all         # sector series compute like any derived series

# Industry-state series (016): the same pattern one level finer (151
# industries vs 11 sectors — biotech, regional banks, software, ...).
# The census counts MODELING-UNIVERSE members only (spec 015): "SHELL
# COMPANIES" is itself an industry and never earns a series, and penny
# members never pad a thin industry over the floor.
gefion macro seed-industries             # gated census; industries under --min-members (100) skipped
gefion macro derive --series all         # industry series compute like any derived series

# Catalog + coverage
gefion macro list
```

#### Generated market series — the owner gate (spec 014)

The experiment system can propose NEW market-level series itself, but
machine-generated code never computes a stored value until a human approves
it. Candidates land in a waiting room (`market_function_candidates`), never
in the executable roster, so the gate holds by construction — the machine
proposes, a human owns the gate:

```bash
gefion macro propose --principle breadth-confirms-trend   # or a cycle does this
gefion macro candidate list                               # the pending queue
gefion macro candidate show --id 7                        # the review packet:
                                                          # body + inputs + provenance
                                                          # + seeded sandbox dry-run
gefion macro candidate approve --id 7 --approver simon    # promote; nightly derive
                                                          # adopts it automatically
gefion macro candidate reject --id 7 --reason "duplicates breadth_sma200"
```

- The dry-run executes the body in the sandbox over deterministic seeded
  SYNTHETIC data — never stored history (evaluation against real data IS
  execution, which the gate forbids). A failed dry-run blocks approval.
- Rejection is terminal and audited (reason required, record retained).
- Regenerating from the same principle creates a new candidate version —
  never a silent overwrite.
- Pre-approval, every execution door refuses by name:
  `'x' is a pending candidate — review with gefion macro candidate show`.

##### Rung 1: auto-approve template-origin candidates (#142)

The gate can be relaxed one graduated rung at a time. **Rung 1** trusts the
lowest-risk class only: candidates whose body came from a **repo-reviewed
template** (`origin='template'`) — the code was effectively reviewed when the
template was written. When rung 1 is on, a template candidate that passes its
dry-run is auto-promoted through the *same* door (`approve_candidate`), recorded
as `reviewed_by='policy:template-auto'` so the audit ledger distinguishes a
policy approval from a human one. LLM-generated bodies (`origin='claude'`) stay
gated and always wait for a human.

- **The switch:** a single environment flag, `GEFION_TEMPLATE_AUTO_APPROVE`.
  Fail-closed **default OFF** — the gate stays mandatory as shipped until the
  owner turns it on. Enable it by setting the variable to a truthy value
  (`1`/`true`/`yes`), e.g. in the production `.env` or the nightly cron
  environment.
- **Revocation is cheap:** unset the variable (or set it falsy) and every
  candidate is gated again on the next run — no schema change, no migration,
  nothing to undo in the ledger.
- **The refusal invariant is absolute:** a candidate with a failed or missing
  dry-run can never promote, under any policy. Rung 1 rides the existing door,
  which enforces the dry-run gate — the flag only decides whether template
  candidates *knock*.

##### Rung 2: earned per-generator autonomy (#142)

Rung 2 lets trust accrue to the specific **generator** that produced a
candidate (the `generator` column on the ledger, e.g. `cycle_runner`). A
generator earns autonomy once it has accumulated **N human approvals** with
**zero demotions or disables** of any series it has already had promoted. Once
earned, that generator's dry-run-passing candidates auto-promote — regardless of
origin — recorded as `reviewed_by='policy:earned:<generator>'`.

- **Trust is derived, not stored.** The condition is a pure function of the
  audit history: human approvals are counted from the candidate ledger, and a
  demotion is any of the generator's promoted `feature_functions` rows going
  `status='demoted'` or `enabled=FALSE`. There is no new state and no schema
  change.
- **Revocation is automatic.** Auto-approved series ride the existing
  experiments auto-demotion machinery as their probation window: the moment one
  of a generator's series degrades and is disabled, the derived condition flips
  and that generator is gated again on the next run. Only human approvals count
  toward earning, so a generator can never bootstrap its own trust from prior
  policy approvals.
- **The switches:** `GEFION_EARNED_AUTONOMY` (fail-closed **default OFF**) turns
  the rung on; `GEFION_EARNED_AUTONOMY_N` sets the threshold N (positive
  integer, **default 3**; a malformed or non-positive value falls back to the
  default rather than widening the gate).

##### Rung 3: full autonomy with review-after (#142)

Rung 3 is the top of the ladder: **every** dry-run-passing candidate
auto-promotes regardless of origin or generator, recorded as
`reviewed_by='policy:full-auto'`. The candidate ledger becomes a *retrospective*
control — review-after rather than review-before — so each full-auto promotion
also emits one **system observation** (`gefion observations list`, observer
`full_auto_gate`) as a standing digest of what the open gate admitted. The
digest is idempotent (one observation per candidate) and, like all observations
(#144), never acts — it is a heads-up for a human to review.

- **The switch:** `GEFION_FULL_AUTONOMY` (fail-closed **default OFF**).
- **Precedence:** full-auto (rung 3) ⊃ earned (rung 2) ⊃ template-auto (rung 1)
  ⊃ everything-gated. All three switches are independent and OFF by default;
  unsetting any one reverts that rung with no schema change.
- **The refusal invariant still holds:** a failed or missing dry-run can never
  promote under *any* rung — the same one door enforces it.

#### Composite market series — macro-of-macro (spec 014)

A composite is a market function whose inputs are **named macro series**
instead of the stock cross-section: each date its `compute(row)` receives
that date's stored values (e.g. `{"vix": 18.2, "breadth_sma200": 61.0}`)
and returns one value or an honest gap. Owner-authored composites register
directly (the gate is for *generated* code):

```bash
cat > risk_state.py <<'PY'
def compute(row):
    return row["vix"] / 20.0 - row["breadth_sma200"] / 100.0 + row["dispersion_20"]
PY
gefion macro register-composite --name risk_state \
    --series vix,breadth_sma200,dispersion_20 --body-file risk_state.py
gefion macro derive --series risk_state --full   # full history; nightly = incremental
```

- A date missing ANY declared input gets **no value** — gap, never imputed.
- Unknown/empty inputs and dependency cycles (direct or transitive) refuse
  at registration, naming the offender.
- `macro derive` (all) runs composites **after** their inputs each night
  (topological order); a composite whose input's producing function is
  disabled is a reported skip, never silent staleness.
- Same sandbox and failure isolation as every market function: a failing
  body writes nothing.
- **Generated composites** go through the gate like everything generated:
  `gefion macro propose --principle vol-breadth-interaction --kind composite
  --series vix,breadth_sma200` — the candidate declares only existing series
  (unknown inputs refuse at generation), its dry-run executes over seeded
  synthetic series values, and promotion re-validates inputs including cycle
  refusal. Same queue, same human decision.
- The `macro_<name>` feature declares `entity_table='macro_series'` and lands
  in `computed_features` — usable by discovery atoms, regime expressions
  (`regime interaction --by macro_vix`), and interaction tests with zero
  changes to equity pipelines
- Providers: `fred:<SERIES>` (default, keyless) or `alphavantage:INDEX_DATA`
  (premium; refused with the fallback named if the key isn't entitled)
- A second series of a different shape (monthly CPI, value-only) is just
  another catalog row — no DDL

### Data quality — provider-garbage detection (spec 008)
Providers occasionally emit trash: definitionally impossible values (a beta of
−503,341) or self-contradictory ones (a dividend yield of 1,000,000). Gefion
stores what the provider says verbatim, but **detects** the trash and keeps it
out of research:
- **Two populations, told apart.** A shell company's real ROE of −615% (from
  near-zero revenue) is internally consistent and stays usable; only
  definitionally impossible or self-contradictory values are convicted as
  trash. The rules live in a declarative catalog (`data-quality/catalog.yaml`),
  each bound carrying its definitional justification.
- **Series-level detectors.** Some faults belong to a whole series, not one
  row: serial reverse-splitters carry restated `adjusted_close` values
  spanning magnitude cliffs (5e11 down to single digits — internally
  consistent, so never convicted). A catalog `series_range` stanza flags any
  symbol whose positive values span more than the configured ratio (1e6) with
  ONE suspect finding per symbol, dated at the most-restated point; the weekly
  `quality backfill` computes it as a SQL aggregate.
- **Validation rides the write paths.** `fundamentals-update` and
  Derived series (`macro derive`): `macro_breadth_sma200` (% of the Stock
  universe above its own 200-day SMA — participation) and `macro_dispersion_20`
  (cross-sectional std of 20-day returns — when stocks move together, selection
  can't matter). Computed from our own data, idempotent and incremental; days
  with a cross-section thinner than `--min-stocks` get NO value (honest gap).
  Like `macro_vix`, they are immediately usable as discovery atoms — zero DDL.
  Sector series (spec 013): `macro_sector_rs_<slug>` (sector median 20-day
  return minus market median) and `macro_sector_breadth_<slug>` (% of members
  above their own 200-day SMA), one pair per sector meeting the census floor;
  slugs normalize deterministically ("FINANCIAL SERVICES" → financial_services)
  and collisions between distinct sectors refuse. Each generated body carries
  its own MIN_MEMBERS floor (default 30) — a (sector, date) thinner than that
  is a gap, and NULL-sector stocks belong to no sector while staying in the
  market baseline. `--series all` covers repo seeds plus every enabled DB
  market function, so newly seeded series join the nightly refresh with no
  cron edits. Honesty caveat: current sector metadata labels the past — a
  stock reclassified in 2024 counts as its 2024 sector in 2015 aggregates
  (membership-vintage approximation, same class as adjusted-price restatement).
  `macro ingest` validate as they store — the raw value lands verbatim and a
  finding is recorded; the write is never blocked.
- **Convicted values are excluded at the feature-computation chokepoint.** A
  value convicted as trash never enters the feature store, so every downstream
  consumer (cross-sectional rankings, ML datasets, backtests) is clean without
  per-query vigilance. `macro ingest --include-flagged` opts a series back in.
```bash
gefion macro ingest --name vix                    # a VIX <= 0 is excluded from macro_vix
gefion macro ingest --name vix --include-flagged  # carry convicted values in anyway
```
- **Taxonomy normalization.** Sector/industry strings are normalized at
  ingest: provider sentinels (`NONE`, `OTHER`, `N/A`) become NULL — an
  unclassifiable instrument (SPAC unit, senior note, warrant) belongs to no
  sector rather than to a fake `NONE` group — and known vendor-taxonomy
  strays map to the canonical sector (`FINANCIALS`, `CAPITAL MARKETS` →
  `FINANCIAL SERVICES`). Everything else is trimmed and uppercased so case
  variance can never split a sector group. For rows stored before this
  existed, `quality normalize-taxonomy` reports (dry-run default) and fixes:
```bash
gefion quality normalize-taxonomy          # dry-run: every mapping + row count
gefion quality normalize-taxonomy --apply  # rewrite stocks.sector/industry
```

### Entity deletion (first-class, registry-driven)
Anything created must be cleanly deletable with its associated data. `data
entity-delete` works uniformly across entity kinds (stocks, macro series):
```bash
# Dry-run (default): report the full blast radius, change nothing
gefion data entity-delete stocks OLDTICKER

# Execute: delete feature values (per the registry), then the entity row
gefion data entity-delete stocks OLDTICKER --confirm
```

Every created artifact has a deletion door (#76 audit, all dry-run by
default with `--confirm`, audit ledgers never touched):

```bash
gefion ml delete-model --name m --version v    # + predictions/outcomes/perf/
                                               #   materialized signals; active
                                               #   models need --force
gefion experiment delete --id N                # + trials + experimental
                                               #   features; PROMOTED refuses
                                               #   always (no --force exists)
gefion feat-def-delete NAME                    # values then definition;
                                               #   regime references refuse
gefion feat-fx-delete NAME                     # refuses while routed
gefion charts-clean --keep-days 30             # reap old chart HTML
```

### System observations (#144)

The operating plane's notebook: runtime observers (the cycle runner, quality
scans, the export watcher) and agent sessions record what they notice about
the SYSTEM — power limitations, tuning opportunities, anomalies, hypotheses —
the moment they notice it. The ledger holds observations, never actions:
nothing acts on it automatically; adoption is always a human act.

Runtime observers today:
- **cycle runner** — a completed experiment cycle with zero FDR survivors
  (a geometry/power fact worth recording, not throwing away).
- **export watcher (#162)** — a machine-generated feature function that is
  `active`, survived probation, and has either been active ≥ 30 days or feeds
  a production model, yet is not captured in version control. It suggests
  `feat-fx-export --functions <name>` + commit so proven alpha-generating
  code gets code review and survives a restore/migration. It only records;
  the export and commit are a human act. Runs nightly with
  `gefion experiment probation-check` (also part of `gefion data-update`).
- **coverage audit (#191)** — at ML dataset build (`ml dataset-build
  --export`), a feature whose coverage is biased by exchange/sector cohort, or
  whose missingness correlates with the label. Flags the exact low/high cohorts
  (e.g. NYSE 0% vs NASDAQ 99%) so a model does not learn "missing data == this
  cohort" as signal. Non-blocking; one open observation per (dataset+version,
  feature, bias-kind), idempotent across rebuilds. Coverage also rides the
  dataset provenance (`ml_datasets.universe.coverage`).

```bash
gefion observe "h=20 buckets hover at the effective-N floor" \
    --category tuning --evidence '{"refused": 8, "total": 10}' \
    --suggested-action "consider longer holdout geometry"
gefion observations list            # the open queue (also in db-health)
gefion observations show --id 3
gefion observations adopt --id 3 --reason "filed as issue #145"
gefion observations reject --id 3 --reason "known, tracked elsewhere"


```
- Dry-run reports feature-value counts per feature, hard-FK dependents with
  their ON DELETE rules, and any blockers
- Deletion refuses (with the list) if a RESTRICT/NO-ACTION dependent still
  has rows — remove those first via their own lifecycle commands
- Audit ledgers (discovery runs, candidates, trust grades) are never in
  scope: deleting an artifact never deletes accounting
- `gefion db-health` includes an entity-integrity orphan scan (feature
  values whose `data_id` has no home in their declared entity table)

### Modeling universe (spec 015)

Which stocks count. A **universe** is a named, rule-defined subset of the
stock population — the entity-space sibling of a regime definition. Every
modeling cross-section (dataset builds, breadth/dispersion series, rankings,
backtests, experiment populations, discovery base lists) draws from one
universe through a single gate; data ingestion and quality scanning are
deliberately never filtered (observe everything, model a subset).

`gefion db-init` seeds the default universe `modeling_default`, which
excludes shell companies (SPACs — cash boxes, not businesses), ETFs
(funds — they double-count constituents in breadth), and penny stocks
(sub-dollar closes, excluded only for the date ranges they traded below
$1 — the rule is time-varying). Rules are generic
attribute/operator/value predicates: matching an exclude rule excludes, any
match excludes, per-symbol pins beat rules, and a NULL attribute never
matches (absence of data is not evidence of exclusion).

```bash
gefion universe list                       # all universes + excluded counts
gefion universe show modeling_default      # rules with reasons, flap counts
gefion universe refresh                    # re-evaluate rules → intervals
gefion universe members --limit 20         # members (add --as-of for history)
gefion universe explain AACT               # names the rule that excluded it
```

Add a rule without touching code — edit a YAML rules file and re-define:

```yaml
# rules.yaml
- name: no-penny-stocks
  attribute: close          # time-varying: membership becomes date-aware
  op: lt                    # ops: eq ne in lt lte gt gte between is_missing
  value: 1.00
  reason: "Sub-dollar prices distort return statistics"
```

```bash
gefion universe define modeling_default --rules-file rules.yaml
gefion universe refresh        # prints the delta; refuses outsized shrinks
```

- Membership is stored as date **intervals** (complement form: exclusions),
  so `--as-of 2015-06-30` answers with 2015 membership — threshold rules
  never apply today's snapshot to history
- A refresh that would empty the universe refuses always; one that shrinks
  membership by more than 25 percentage points refuses unless `--force`
- `gefion universe enable NAME` / `gefion universe disable NAME` toggle
  resolution (the default universe cannot be disabled); unknown or disabled
  universes REFUSE loudly — there is no silent fallback to "everything"
- `gefion universe export -o universes/universes.yaml` /
  `gefion universe import FILE [--dry-run]` round-trip definitions as YAML
  (git backup; the database is the source of truth)
- `gefion universe delete NAME [--confirm]` is a standard deletion door:
  dry-run by default, refuses while result provenance references the
  universe or while it is the default
- Consumers accept `--universe NAME` (`ml dataset-build`, `backtest run`);
  omitted = the default universe, `all` = the unfiltered population for
  control runs
- Provenance: datasets, experiments, and model artifacts record the
  universe name + definition fingerprint they were built under; results
  from different universes are visibly different results
- `gefion db-health` reports the universe headline (members, excluded, by
  rule) and warns when the refresh is stale (>7 days) — the nightly chain
  refreshes automatically

### Cross-sectional features (market-relative rankings)
Cross-sectional features compare stocks to their peers at the same point in time, as opposed to time-series features which compare a stock to its own history.

Compute rankings for a feature:
```bash
# Compute RSI rankings (market + sector rankings)
gefion cross-sectional-compute --feature indicator_rsi_14

# Include industry rankings
gefion cross-sectional-compute --feature indicator_rsi_14 --industries

# Market-only rankings (no sector/industry)
gefion cross-sectional-compute --feature indicator_rsi_14 --no-sectors

# Rank within an explicit modeling universe ('all' = unfiltered)
gefion cross-sectional-compute --feature indicator_rsi_14 --universe all

# JSON output
gefion cross-sectional-compute --feature indicator_rsi_14 --json
```

**Comparison groups:**
- `market` - Rank vs all stocks in the universe
- `sector:X` - Rank vs stocks in the same sector (e.g., `sector:TECHNOLOGY`)
- `industry:X` - Rank vs stocks in the same industry

**Universe provenance:** the ranking population routes through the modeling
universe gate (`--universe`; default = the default universe). Each stored
row records which universe it was ranked within (`universe_name` +
`universe_fingerprint`) — a rank is only meaningful relative to its
population. Rows computed before this change carry NULL there: population
unknown, never to be read as `modeling_default`.

**Output stored in `cross_sectional_features` table:**
| Column | Description |
|--------|-------------|
| `data_id` | Foreign key to stocks.id |
| `date` | Date the ranking was computed |
| `feature_name` | Underlying feature (e.g., `indicator_rsi_14`) |
| `comparison_group` | Peer group (`market`, `sector:X`, `industry:X`) |
| `value` | Original feature value |
| `rank` | Position among peers (1 = highest) |
| `percentile` | Position as 0-1 (1.0 = top, 0.0 = bottom) |
| `universe_name` | Universe the population was drawn from (NULL = legacy, unknown) |
| `universe_fingerprint` | Universe definition fingerprint at compute time |

**Example interpretation:**
- AAPL with RSI 72, rank 3, percentile 0.85 in `sector:TECHNOLOGY`
- Means: AAPL's RSI is 3rd highest among tech stocks, in the top 15%

### AI Experimentation Framework

The experiments module enables autonomous experimentation across the full
pipeline: feature engineering (AI-generated code), hyperparameters, model
comparison, label engineering, feature selection, and strategy parameters.
Cycle experiments are judged by a statistical gate — trials train on
pre-holdout data only, each experiment earns a one-sided holdout p-value,
and Benjamini-Hochberg FDR decides survival (fail-closed: no p-value, no
promotion). Survivors get a 7-day probation window and can be taken to
production with one command.

**Propose an experiment:**
```bash
# Basic: explore parameter space
gefion experiment propose \
  --name "momentum_optimization" \
  --strategy momentum \
  --search-space '{"lookback_days": {"type": "int", "low": 5, "high": 30}}' \
  --symbols AAPL,MSFT,GOOGL \
  --start-date 2023-01-01 --end-date 2024-01-01 \
  --objective sharpe_ratio \
  --search-method bayesian \
  --max-trials 50

# With goal: early-stop when target achieved
gefion experiment propose \
  --name "target_sharpe_2" \
  --strategy momentum \
  --search-space '{"lookback_days": {"type": "int", "low": 5, "high": 30}}' \
  --symbols AAPL,MSFT \
  --start-date 2023-01-01 --end-date 2024-01-01 \
  --goal-type achieve --goal-target 2.0 \
  --early-stop
```

**Search space format:**
```json
{
  "lookback_days": {"type": "int", "low": 5, "high": 30},
  "entry_threshold": {"type": "float", "low": 0.01, "high": 0.10},
  "exit_type": {"type": "categorical", "choices": ["trailing", "fixed"]}
}
```

**Manage experiments:**
```bash
# List pending approvals
gefion experiment pending
gefion experiment list --status proposed

# Approve or reject
gefion experiment approve --id 1
gefion experiment reject --id 1

# Run experiment (executes all trials)
gefion experiment run --id 1

# View results
gefion experiment results --id 1 --trials

# Get detailed status
gefion experiment status --id 1
```

**Autonomous cycles and the production flow:**
```bash
# Start a cycle (reserves the most recent weeks as holdout)
gefion experiment cycle-start --name exploration-1 --max-experiments 5

# Run it end to end: discover → propose → run → holdout-evaluate → FDR → promote
gefion experiment cycle-run 1

# Inspect cycles
gefion experiment cycle-list
gefion experiment cycle-status 1

# Take a promoted winner to production:
# dataset rebuild → retrain → predict → ml_signal backtest → probation window
gefion experiment apply --id 42

# Probation: re-measures applied winners against realized outcomes.
# Runs automatically at the end of every `gefion data-update`.
gefion experiment probation-check

# Manual demotion (reason is recorded on the experiment)
gefion experiment demote --id 42 --reason "degraded after regime change"

# Charts
gefion chart experiment-trials 42     # trial scatter (+ heatmap when 2 params vary)
gefion chart experiment-fdr 1         # cycle p-values vs FDR threshold
```

In the UI (Experiments page): lifecycle badges (🟡 on probation / 🟢 promoted /
🔴 demoted), holdout p-values in cycle details, inline charts, an Apply to
Production button on loaded results, and demote/probation-check actions.

**Chaining experiments:**
```bash
# Create child experiment that uses parent's best params
gefion experiment chain \
  --parent-id 1 \
  --name "fine_tune_thresholds" \
  --search-space '{"entry_threshold": {"type": "float", "low": 0.01, "high": 0.10}}' \
  --depends-on best_params

# List children of an experiment
gefion experiment children --parent-id 1

# Get parent info
gefion experiment parent --id 2
```

**Search methods:**
- `grid` - Exhaustive search (default)
- `random` - Random sampling
- `bayesian` - Adaptive optimization (Optuna TPE sampler)

See [specs/004-autonomous-experiments/](../specs/004-autonomous-experiments/) for the full specification and [specs/004-autonomous-experiments/quickstart.md](../specs/004-autonomous-experiments/quickstart.md) for a hands-on walkthrough.

## Tips and Behaviors
- Prices/indicators skip symbols already current (latest date = today).
- Price ingest is weekend-aware: running on Sat/Sun treats the previous weekday as “current”.
- API calls retry on transient errors/timeouts; local compute avoids rate limits.
- Batch inserts are used to reduce lock contention; if you see `max_locks_per_transaction`, lower `--writer-workers` or process smaller batches.
- Performance knobs:
  - Timescale tuning: `gefion db-tune --chunk-days 30 --compress-after-days 60` sets chunk interval and compression policies.
  - Concurrency: keep writer workers low (1–2). Heavy commands process symbols in chunks (~50) to avoid overwhelming the DB. `feat-compute` always starts with 1 fetch/1 writer, then ramps fetchers up batch-by-batch on success, and backs off on errors (even when `--max-workers` is set; it’s a ceiling).
  - Use `--max-workers` and `--limit` to reduce load while testing. Larger batch sizes are better than many writers.
  - If performance drops after large ingests, run `VACUUM ANALYZE stock_ohlcv computed_features`.
- Indicators: if local prices are missing for a symbol, feature runs will attempt to fetch daily adjusted prices from Alpha Vantage, store them, and then compute locally.

## Web UI

Launch the Streamlit UI for interactive exploration:

```bash
gefion ui              # default port 8501
gefion ui --port 8502  # custom port
```

### AI Actions

The **AI Actions** page (second item in the sidebar) is the primary interaction point. It supports:

- **Natural language prompts**: Type a question like "Which stocks had the biggest moves?" — routed to `claude -p` with Gefion MCP tools.
- **CLI commands**: Type `gefion health` or any Gefion command — executes directly and streams output.
- **MCP tool shortcuts**: Type a tool name like `data_update` — mapped to the corresponding CLI command.

**Conversation history** persists across page refreshes and server restarts. Previous exchanges are displayed as a chat thread. Click "Clear History" to start fresh. History is stored in `~/.gefion/ai_history.jsonl` (capped at 100 exchanges).

**Error indicator**: If errors occur during the session, an expandable "Errors (N)" badge appears at the top of the page showing all session errors with timestamps. Errors are also logged to `~/.gefion/ui_errors.jsonl` for diagnosis from Claude Code.

### Other Views

- **Dashboard**: System overview and quick stats
- **Data Management**: Price data ingestion and updates
- **Features**: Feature definitions, functions, coverage, and computation
- **ML Pipeline**: Dataset building, training, prediction, evaluation
- **Backtesting**: Strategy backtests and comparisons
- **Experiments**: Propose, approve, and run experiments
- **Charts**: Price, prediction, and feature charts

### Tips

- The UI is best launched from a regular terminal (not from within Claude Code) — AI prompts via `claude -p` work correctly this way.
- If launched from Claude Code, CLI commands still work but AI prompts may fail due to session nesting.
- Errors from the UI session can be read anytime via `cat ~/.gefion/ui_errors.jsonl`.

## Verification
- Run tests: `make test` (DB tests skipped) or `ENABLE_DB_TESTS=1 make test-db` with the DB running.

## Regimes (spec 005)

Define, compute, and inspect market/sector/asset regimes for conditional evaluation. See
[REGIMES.md](REGIMES.md) for concepts.

- `gefion regime define --name <slug> --scope market|sector|industry|asset --expression <ast.json> --bucketing <buckets.json> [--min-dwell N]` — define and store a regime. Expressions compose comparison leaves AND stored regimes by name via reference leaves (`{"leaf": "reference", "regime": "vol-high", "bucket": "high"}` — bucket required for multi-bucket references; the referenced regime must be computed first; market-scope composites in this increment). Composite dates are the intersection of the children's — an unknown state is not evidence either way.
- `gefion regime list [--scope S] [--status active|archived]` — list definitions.
- `gefion regime show <name>` — show a definition (AST, bucketing, persistence, metadata).
- `gefion regime compute <name> [--dataset V] [--window N]` — compute causal labels from referenced features. Market scope stores one label per date; `sector`/`industry`/`asset` scopes store per-entity labels (each stock carries its own series' label for asset scope, or its group's cross-sectional-median label for sector/industry — two stocks in different sectors on the same date can carry different labels).
- `gefion regime labels <name>` — summarize computed labels (bucket coverage).
- `gefion regime archive <name>` — archive a definition (the recommended lifecycle exit: stored experiment verdicts stay resolvable by name).
- `gefion regime delete <name> [--confirm] [--force]` — delete a definition and its labels. Dry-run by default: reports label rows, discovery provenance, and stored experiment results referencing the name (soft references are reported, never mutated). Machine-origin (discovery-admitted) regimes require `--force`; the candidate ledger is never touched either way — removing the artifact must not remove the search accounting.
- `gefion regime export <dir>` / `gefion regime import <dir>` — JSON backup/restore of definitions.

### Are the scheduled jobs working?

```bash
gefion ops-check --backup-dir ~/backups/gefion --model-name prod_model
```

Exits 1 if any check fails, so cron can alert on it. It looks at what the jobs
produced, not whether they started: a hung job looks just like a running one.

| Check | Fails when |
|-------|------------|
| prices | the newest bar is two or more weekdays behind (one could be a holiday), or the newest date covers under 80% of the usual number of stocks |
| features | any active stock feature trails the newest price bar |
| predictions | the named model's predictions trail the newest price bar |
| stuck_sessions | a database session has waited on a lock, or sat idle in a transaction, for 30 minutes |
| backups | the newest backup is over 8 days old, unreadable, or was followed by one that never completed |

- A check that cannot get an answer reports `unknown`, which also fails.
- Predictions and backups are `skipped`, and say so, unless you pass
  `--model-name` and `--backup-dir`.
- Run it after the nightly chain. Part-way through, features trail prices.
- `--exit-zero` reports problems without a failing exit code.

### Backups
- Market-level function bodies (spec 011) live IN THE DATABASE (`feature_functions`, scope `market`) and run through the same sandbox as per-stock functions. Change a formula without a deploy: edit the row's `function_body`, then `gefion macro derive --series <name> --full` (deliberate recompute — replaces stored values). Repo code only *seeds* missing bodies; `gefion macro derive --reseed <name>` is the single explicit path that overwrites a DB body from the seed. Disabled functions are skipped-and-reported; a failing body writes nothing (exit code 2 on partial failure).
- `gefion backup -o <root> --timestamped --whole-db` — the safety backbone: ONE `pg_dump` of the entire database (compressed custom format; restore with `pg_restore`). Drift-proof by construction — tables added by future specs are included automatically. Refuses filtering flags honestly.
- `gefion backup -o <dir> [--data-types …] [--incremental] [--dry-run]` — selective parquet export with manifest; `gefion restore -i <dir>` restores. Types include `irreplaceable` (declarations, verdicts, audit ledgers) and `regimes`; a drift test enforces every real table is covered or consciously exempted.
- `gefion backup -o <root> --timestamped [--keep-recent-days 14] [--keep-monthly 3] [--no-prune]` — cron-friendly mode: writes `<root>/<UTC stamp>/` and applies tiered retention to the root after success (keep everything for 14 days; newest-per-month for 3 months; newest-per-year forever; the two newest backups are always immune; unreadable directories are never pruned, only reported). A failed backup never triggers deletion. Defaults are sparse because the bulky types are reproducible — use `--data-types irreplaceable` (declarations, verdicts, and audit ledgers, including the regime/discovery/SPA tables) for the data that can never be recreated; it is tiny and worth a denser cadence.
- `gefion regime interaction --signal <feat> --by <feat> [--horizon-days N]` — continuous-interaction test (does a signal's edge scale with a conditioning variable?).
- `gefion experiment run --id N --by-regime <name>` — conditional holdout verdicts: a p-value per regime bucket, all entered into one flat Benjamini-Hochberg family (fail-closed on low-power buckets). Supported by the holdout-capable experiment types (`feature_engineering`, `hyperparameter`, `model_comparison`, `label_engineering` — one observation per holdout trading day); the cross-validation-only types (`feature_selection`, `pipeline`) and `strategy_params` report "conditional evaluation unavailable" honestly (for strategies, use `backtest run --by-regime`).
- `gefion chart regime <name> --symbol <SYM> [--start-date D] [--end-date D]` — chart a symbol's price with regime-episode bands overlaid.

All commands accept `--json` and `--db-url`.

### Agentic regime discovery (spec 006)

The agent proposes and tests candidate regimes under structural guardrails: nested
segregation (discovery never sees the outer holdout), a pre-registered bounded search
space, one flat FDR family that counts every test including the losers, and auditable
ledgers. See [REGIMES.md](REGIMES.md) § Agentic discovery for the threat model.

- `gefion regime discover start --name <slug> --atoms <atoms.json> [--depth K] [--budget N] [--tier interaction|grammar|expressive]... [--signal-source features|model_predictions|strategy_backtests] [--coverage-floor 0.95] [--grading-scheme walk_forward] [--universe-filter <chain>|passthrough] [--fresh-holdout START:END] [--freeform <asts.json>] [--principles <id,id>] [--reserve-justification TEXT] [--signal <feat>]... [--horizon-days N] [--holdout-weeks N] [--min-effective-n N] [--max-date YYYY-MM-DD] [--seed N] [--dataset V]` — pre-register and run a bounded discovery. Expect mostly rejections; that is correct behavior. The expressive tier (free-form ASTs via `--freeform`, principle-seeded detectors via `--principles`) requires a declared single-use `--fresh-holdout` reserve; re-declaring a consumed reserve requires `--reserve-justification`.
- `gefion regime discover list [--status S]` — list runs (status, family size, dataset).
- `gefion regime discover show <run>` — pre-registration, segregation boundaries, family size, status.
- `gefion regime discover ledger <run> [--verdict V]` — the candidate ledger: every candidate evaluated, losers included (they are the FDR denominator).
- `gefion regime discover verdicts <run>` — FDR survivors, always shown with the family size and the run's horizon beside them (an edge claim is horizon-specific: "edge at 1 day out" and "edge at 20 days out" are different findings).
- `gefion regime discover spa <run> [--iterations 1000] [--seed N] [--level P] [--block-length X]` — selection-aware Superior Predictive Ability (SPA) re-verdict over the run's counted family: reconstructs each candidate's outer-window records via the run's own code paths, verifies the recomputed p-values reproduce the ledger's stored ones (refuses honestly on drift — a backfilled price series means a different world), then runs Hansen's SPA test with a joint stationary bootstrap. Completed runs carry an automatic in-run verdict already (computed at completion against the run's live data); this command is for retroactive checks and re-verdicts after data changes. The result is recorded append-only beside the run; it never rewrites the BH verdicts or the ledger. Seed defaults to the run's own seed, level to the run's FDR rate. Read it correctly (R9): a SMALL consistent p (≤ level) SUPPORTS the family — the best candidate survives the search-aware test; a large p is only alarming beside admissions.
- `gefion regime discover diagnostics <run> [--sample-dependent|--structural]` — the diagnostics ledger: every limit hit, with quantitative reasons.
- `gefion regime discover delete <run> [--confirm]` — delete an invalid/test run and its ledger rows (candidates, grades, diagnostics, SPA re-verdicts — via the run cascade). Dry-run by default. A run with admitted candidates refuses always: the ledger behind an admitted artifact is the multiple-testing audit trail, and there is deliberately no `--force` for it.
- `gefion regime discover grades [<candidate>]` — trust grades (forward folds; fold 1 = probation; descriptive backward slices flagged, never counted).
- `gefion regime discover accrue-folds [--dry-run]` — grade every DUE forward fold across all admitted edges: a fold is due when its window (anchored at the run's recorded holdout end) has fully elapsed with no recorded outcome. Trust-bearing folds (window ends after the run EXECUTED) are graded via the standard path; vintage-span folds (a `--max-date` run's post-vintage window — data the operator had already seen) are reported only and never auto-graded: grade them deliberately as descriptive procedure evidence. Idempotent; runs weekly on prod cron.
- `gefion regime discover grade-fold <candidate> --fold N` — re-test an admitted edge on a forward fold window and record the outcome (confirmed, failed, or no-evidence — a power-refused fold is recorded but never counted toward the grade).
- `gefion regime discover register <candidate> --fold-length-days N` — re-declare an admitted edge's grading grid; allowed only until real evidence exists (the grid locks after the first confirmed/failed fold).
- `gefion regime discover power-baseline --name <slug> --atoms <battery.json> [--signal <feat>]... [--fractions 0.25,0.5,0.75,1.0] [--draws 3] [--depth K] [--budget N] [--tier interaction|grammar]... [--horizon-days N] [--holdout-weeks N] [--min-effective-n N] [--universe <name>|all] [--correlation-window-days 504] [--max-date YYYY-MM-DD] [--seed N] [--dataset V] [--output report.json]` — measure how discovery **admission power** scales with universe size (phase 1 of the multi-exchange expansion, #179). Sector-stratified subsamples of the modeling universe at each fraction, several seeded draws each; the SAME fixed candidate battery is evaluated by the real discovery + SPA gate on every subsample, so power changes attribute to **effective-N** — the correlation-discounted cross-section (Kish effective sample size over per-symbol return correlations), NOT the raw symbol count — alone. Emits a power(effective-N) curve with the across-draw dispersion and the **marginal admission-power per added effective-N at the frontier** (the predictor for what another exchange would buy), plus the SPA p-value distribution per fraction. No new tables: each (fraction, draw) is a real discovery run in the ledger, auditable and deletable. Heavy — one discovery run per (fraction, draw); scope with `--fractions`/`--draws`/a small `--universe` before a full-universe sweep. Direction pinned to literature: on a planted edge admission power rises with N; on pure noise the admitted count stays at the false-positive floor regardless of N.

Honest refusals at start: expressive tier without a declared `--fresh-holdout` reserve;
an unfiltered universe without explicit `passthrough`; a run whose segregation cannot be
proven is recorded with status `invalid` and produces no verdicts; a declared `--max-date`
vintage that disagrees with the loaded data; `--budget > 200` or `--depth > 2` (the v1
caps) unless the 2 most recent completed non-empty-family runs of the same dataset
version are BH/SPA-coherent (no admissions the selection-aware test cannot support) —
scale must be earned via `gefion regime discover spa <run>`, and satisfaction is
recorded in the new run's pre-registration.

Deep validation (see REGIMES.md): `--max-date` runs discovery as of a past vintage;
`half:a`/`half:b` in the universe chain give a declared split-half robustness check
(robustness, not independence, at market scope).

#### The model_predictions rung (spec 012 — the ML meta-question)

`--signal-source model_predictions` hunts on the model's own predictions:
"in which market states is the ML model actually predictive?" ML generates;
statistics judges — the same pre-registration, one-family FDR, and in-run
SPA machinery as every indicator hunt. Declare the model-derived series
explicitly:

```bash
gefion regime discover start --name model-meta-hunt --atoms atoms.json   --signal-source model_predictions   --signal macro_model_outlook_q50 --signal macro_model_confidence_width   --horizon-days 20 --holdout-weeks 80
```

The rung's own refusals, all at pre-registration:

- **Explicit signals only** — defaulting to all active features would
  silently change the rung; indicator signals under this rung refuse.
- **One vintage per hunt** — every declared signal must trace (through the
  derived-series provenance chain) to the same model+version; the run row
  records the model identity and training cutoff.
- **Lookahead by construction** — any signal value at or before the
  training cutoff refuses (it can only mean corrupted materialization).
- **Coverage floor** (`--coverage-floor`, default 95%) — each signal must
  cover that fraction of post-cutoff trading days; a thin series refuses
  naming `gefion ml predict-backfill` as the fix.
- **Conservative entanglement** — a model signal derives from ALL the
  model's declared input features, so an atom conditioning on any of them
  is refused as self-conditioning.

#### The strategy_backtests rung (issue #105 — interrogating a strategy)

`--signal-source strategy_backtests` points the same machinery at a trading
strategy: "in which market states does this strategy actually earn?" The
signal is a strategy's **equity curve**, materialized market-side as
`macro_strategy_<config>_equity`. At discovery time the equity curve is
mapped to per-observation strategy returns (`r_t = equity_t / equity_{t-1} −
1`) and each return is used directly as the per-observation score — bucketed
by candidate regime, the conditional test asks whether the strategy earns in
that regime. The mapping is causal by construction: `r_t` uses only equity at
or before `t`, so no future point can enter an earlier return.

```bash
gefion regime discover start --name strat-meta-hunt --atoms atoms.json   --signal-source strategy_backtests   --signal macro_strategy_myconfig_equity   --tier grammar --horizon-days 5 --holdout-weeks 8
```

The rung's own refusals, all at pre-registration:

- **Explicit signals only** — defaulting to all active features would
  silently change the rung; indicator signals under this rung refuse.
- **One fit vintage per hunt** — declared signals carrying different fit
  cutoffs refuse (mixed in-sample windows are how lookahead hides); the run
  row records each strategy's identity (config + implementation) and cutoff.
- **In-sample lookahead** — if a strategy declares a fit cutoff, any equity
  value at or before it refuses (it is in-sample by construction).
- **Coverage floor** (`--coverage-floor`, default 95%) — each equity series
  must cover that fraction of the evaluable trading days, else the run
  refuses.
- **Conservative entanglement** — a feature the strategy trades on is refused
  as a conditioning atom (conditioning the strategy on its own input).

The equity curve is materialized with
`gefion.regimes.discovery.signals.materialize_strategy_equity` (a strategy's
backtest `equity_curve` payload → a market series, zero DDL). Until the
meta-hunt admits something, a strategy's returns are signals under test —
nothing may treat them as a validated edge.
