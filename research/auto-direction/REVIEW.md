# PR #26 review supplement

Reviewed source: `3fff9bfb647356ab47adaa1ec4b50ddc07756224`. The original [plan](PLAN.md), [results](results/), data hashes, selection criteria, ranking, and frozen selection of `G-strict` are retained. This supplement reuses the same known samples. It is post-hoc diagnostic work and provides no new independent validation.

## Comparisons

- **EMA-HMA:** retain the native baseline and the published HOUR gate. Add `ema-hma-matched` using the original native target and the gate's latest-primary-completeness check. Both strict arms receive the same trailing 200 observed five-minute candles, with the same EMA(20/200), HMA(16), observed history, warm-up resets, and execution stream. Older sparse bars remain in both histories. The external HOUR trend is the only additional signal and availability condition. Compare the three arms in the original training, validation, and held-out windows.
- **Primary HMA:** replay all nine original configurations and both registered delays for `G-strict`. Add availability-matched fixed BUY and direct BUY/SELL using the original `G-strict` valid-primary and valid-HOUR/HOUR_4 decision mask. Each control uses its original directional rule when the mask admits a decision, regardless of whether the higher-timeframe values agree, disagree, or are neutral. The controls hold the current side on a skipped decision. Hashes of the ordered skipped timestamps must match G-strict in both controls. All arms use the original next-open fills, gap handling, costs, size, and balances. Compare held-out results descriptively. No exposure target or parameter is calibrated on the holdout.
- **Skip attribution:** use mutually exclusive categories in order: incomplete primary candle, primary indicator warm-up, publication delay (a blocked delayed decision would have been eligible at zero delay), higher-timeframe warm-up with otherwise complete eligible buckets, and missing HOUR only, HOUR_4 only, or both. A missing higher-timeframe signal covers an absent or incomplete expected bucket. Timelines use only the newest expected completion at or before the modeled availability cutoff.
- **Other exploratory pairs:** compare the existing manifests and input paths. Moving-average and SMA already share the same observed execution stream, complete-primary input map, and parameters for their respective baselines and gates. EMA-HMA and Multiple-HMA original versus reverse share their respective primary policy and data. The EMA-HMA external-gate comparison is the unmatched pair.

The corrected CSV reader requires valid completed summaries and trade ledgers. A zero-trade run writes a schema-bearing header and reconciles to zero trades, P&L, and costs. A missing file, invalid schema, corrupt row, or summary mismatch aborts the regime report. The supplement will verify original metrics before publishing outputs.

## Reproduce

Use the same seed data as the [original study](README.md) and choose a new output path under the ignored cache directory. The supplement never writes to the frozen result directory.

```bash
uv sync --locked
uv run --locked python research/auto-direction/supplement.py \
  --output .cache/auto-direction/review-reproduction
uv run --locked python research/auto-direction/regimes.py \
  --output .cache/auto-direction/review-reproduction
```

The first command that runs research creates the new output directory. It writes comparison tables, skip attribution, a verification manifest, and compressed per-case trade ledgers. Regime generation validates the nine replayed summaries and ledgers. The [published supplement](review-results/) includes the compact comparison and verification artifacts. See the [research report](../../docs/automatic-direction-research.md) for interpretation.
