# Reproduce Issue #24

Use Python 3.12 and the locked environment. All commands are from the repository root. The runner uses Linux/macOS process forking and never imports a broker client for simulation. Data and full per-trade exports stay under the ignored `.cache/auto-direction/` directory.

## Data

The default command uses the repository's public Dukascopy EURUSD exporter, cache format, and decoder. The original export endpoint can be rate-limited or unavailable. The alternative command reuses the prior Donchian public snapshot after verifying its registered SHA-256 and reads only the named public EURUSD bid/ask packets from the cache. Supply the paths to copies or read-only archives containing those files.

```bash
uv sync --locked
uv run --locked python research/auto-direction/acquire.py
```

```bash
uv run --locked python research/auto-direction/acquire.py \
  --archive /path/to/donchian/eurusd-30m.json.gz \
  --packet-archive /path/to/public/dukascopy/cache
```

If only the packet cache is available, pass `--packet-archive` alone to build both snapshots. The runner rejects a snapshot whose canonical candle hash differs from the registered one. Exact hashes, calendar coverage, costs, version information and all configurations are in [study.json](results/study.json). Retrieval timestamps are provenance metadata and can differ after preparation from the same canonical candles.

## Evaluation

```bash
uv run --locked python research/auto-direction/run.py development
uv run --locked python research/auto-direction/run.py holdout
uv run --locked python research/auto-direction/regimes.py
uv run --locked python research/auto-direction/publish.py \
  --destination .cache/auto-direction/published
```

The development stage writes the ranking and freezes the selection before the holdout runs. Use a fresh `--output` directory to reproduce both stages without altering the original logs. Use the same `--data` and `--output` arguments for both stages and the regime report. `--jobs` controls local process count.

The committed [results](results/) include development and held-out comparisons, per-side trade metrics, validation rankings, holdout regime attribution, and the daily equity and drawdown series for the nine primary configurations. The publication script normalizes CSV line endings for Git. The freeze fingerprints are for the original run files. The run also generates per-configuration held-out trade records under `details/` with entry and exit prices, position side, signal and execution timestamps, itemized costs, and a flag for the synthetic terminal close.

Read the [registered plan](PLAN.md) and [research report](../../docs/automatic-direction-research.md) for the policy, methodology, and conclusions.

## PR #26 review supplement

The [review supplement](REVIEW.md) describes the matched EMA-HMA and HMA availability controls, the checked trade artifact contract, and the commands to reproduce them. The published [supplementary output](review-results/) is separate from the original [frozen results](results/). The compact supplement CSVs use normalized line endings for Git. The verification manifest hashes the raw runner outputs. The reviewed commit identifies the original runner and its source fingerprints. Running the updated runner in a fresh directory records its current source fingerprints.
