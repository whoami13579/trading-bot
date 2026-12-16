# Completed-candle publication latency (issue #17)

How long after a candle completes does Capital.com serve its final values, does the delay change
trading signals, and which way of reading would avoid it? Measured read-only on **DEMO**.

This is research. It changes no production code, strategy, default or risk control.

| Read | For |
|---|---|
| [RESULTS.md](RESULTS.md) | What was found |
| [RECOMMENDATION.md](RECOMMENDATION.md) | The one recommended design, for review before any implementation |
| [METHODOLOGY.md](METHODOLOGY.md) | Definitions, statistics, replay and limits |
| [HYPOTHESES.md](HYPOTHESES.md) | Statements written down before the data that tests them was analyzed |
| [REVIEW_CORRECTIONS.md](REVIEW_CORRECTIONS.md) | What a code review found in version 1, and what changed |

## Files

- `candle_latency/guard.py`: transport guard. DEMO host, login and six listed reads only.
- `candle_latency/plan.py`, `collector.py`: sampling schedule and bounded, resumable collection.
- `candle_latency/candles.py`, `observations.py`: candle identity, references, stabilization.
- `candle_latency/policies.py`: the compared reading policies.
- `candle_latency/replay.py`: signals and sequential positions from the production functions.
- `candle_latency/study.py`, `analyze.py`, `charts.py`: aggregate tables and charts.
- `manifest.py`: describes the unpublished raw data, configurations and code by checksum.
- `results/`: the published tables and charts of the `expanded` run.
- Tests: `tests/test_candle_latency_collection.py`, `..._analysis.py` and `..._review.py`.

## Result tables

| File in `results/` | One row per |
|---|---|
| `availability_summary.csv` | series and offset: is the completed, and the next, candle listed? |
| `revision_summary.csv` | timeframe or series, and offset: how many reads were wrong, why, and by how much |
| `stabilization_latency.csv` | timeframe or series, and cause: time to the final values |
| `candle_summary.csv` | series: candles ever read wrongly, and late revisions |
| `reference_consistency.csv` | series: longer candles rebuilt from MINUTE_5 |
| `response_associations.csv` | timeframe: direction of the ask shift against listing of the next candle |
| `late_anomalies.csv` | candle still wrong at +30 s or later, and whether its recovery was seen |
| `integrity_checks.csv` | timeframe and kind of response: what each check flags, as recorded |
| `integrity_classification.csv` | check, window and evidence: true and false positives and negatives |
| `causal_reconstruction.csv` | timeframe: reconstructions repeated from earlier responses only |
| `primary_comparison.csv` | **strategy and main policy, on the same paired decisions** |
| `mitigation_comparison.csv` | strategy, policy, split and sample |
| `mitigation_by_evidence.csv` | the same for fully observed and reconstructed decisions separately |
| `multiple_hma_decisions.csv` | two-input decisions: kind of boundary, timing and evidence |
| `signal_disagreements.csv` | strategy, instrument and fixed delay |
| `timeframe_policies.csv` | timeframe, policy, split and evidence, on the response alone |
| `delay_budget.csv` | strategy: time left before the existing deadline |
| `market_conditions.csv`, `quote_moves.csv` | session or activity group; price movement after +5 s |

`summary.json` holds run totals, clock bounds, decision coverage, the adaptive delays and every recovery event.
`manifest.json` identifies the raw files, configurations, code and results by SHA-256.

## Reproduce

Run from the repository root.

```bash
# Offline: the tests.
uv run --locked python -m unittest \
  tests.test_candle_latency_collection tests.test_candle_latency_analysis tests.test_candle_latency_review

# Offline: how many requests a configuration would make.
uv run --locked python research/candle-publication-latency/collect.py budget \
  research/candle-publication-latency/config/expanded.json --hours 25.5

# Online, DEMO only, read-only: collect. Needs the usual DEMO credentials in .env.
uv run --locked python research/candle-publication-latency/collect.py start \
  research/candle-publication-latency/config/expanded.json --hours 25.5 --run-id my-run

# Offline: tables, then charts (matplotlib is not a project dependency).
uv run --locked python research/candle-publication-latency/analyze.py --run my-run --out /tmp/my-results
uv run --locked --with matplotlib==3.10.8 python \
  research/candle-publication-latency/charts.py --results /tmp/my-results
```

`collect.py status`, `stop` and `resume` take the same `--run-id`. There is no LIVE option.

The raw responses (about 230 MB) are broker data. They stay in the git-ignored
`.cache/candle-latency/` and are not published, so the committed tables cannot be regenerated from the
repository alone. Whoever holds the files can check them against `results/manifest.json` and repeat the analysis
(about 7 minutes) with the commands listed there. A new run measures a different day and will give different numbers.

**Rate limit:** the collector caps itself at 7.5 requests/s because the broker allows 10/s per user.
A bot running on the same account shares that allowance.
