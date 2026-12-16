# Hypotheses fixed before the expanded run was analyzed

Written 2026-12-15 at 08:44 UTC. The expanded run started at 08:42:16 UTC and ends at
2026-12-16 10:12 UTC; none of its candle observations had been analyzed when this was written.
The pilot (07:11-08:41 UTC, 147 candles) and a trial run suggested these statements, so the
pilot cannot confirm them. The expanded run can.

| | Statement | Refuted by |
|---|---|---|
| H1 | A response that lists the candle *after* the completed one is never missing final ticks of the completed one. | Any correctly joined response that lists the next candle and still differs from the settled candle |
| H2 | A response whose ask prices are one candle off has at least two candles with ask below bid in a window of 21 or more candles, and a correct response has fewer than two. | A missed shift, or a correct response that is flagged |
| H3 | HOUR and HOUR_4 candles still lack final ticks at +30 s, later than shorter timeframes. | Settled HOUR and HOUR_4 reads at +30 s at most boundaries |
| H4 | Two matching reads are not proof of a final candle. | No accepted wrong candle under `match2` policies without an integrity check |
| H5 | The policy `complete` (accept the first read that satisfies both H1 and H2 conditions, otherwise retry until a deadline, then skip) accepts no wrong candle. | Any wrong accepted candle |

Known risk of H1 as a policy: in a quiet or closing market the next candle may not appear before
the deadline, and the decision is skipped although the completed candle is right. The skip rate,
in particular around market closes, is therefore part of the evaluation.

`adaptive` delays are chosen on the chronologically first half of the expanded run and reported on
the second half. All other policies have no fitted parameter.

## Addendum: two checks proposed after the interim analysis

Written 2026-12-16 at 10:13 UTC, after the collection ended. An interim analysis had used the
observations up to 2026-12-16 02:32:30 UTC. It refuted H2 and H5 for windows of 21-22 candles
(sma, moving-average). The observations after that moment had not been analyzed in any way when this
was written. They are reported as the split `fresh` and are the only fair test of H6 and H7.

| | Statement | Refuted by |
|---|---|---|
| H6 | `complete_wide` (next candle listed, and fewer than two candles with ask below bid among the newest 201) accepts no wrong candle, for every strategy. | Any wrong accepted candle |
| H7 | `complete_history` (next candle listed, and the older candles equal those of a read made before the boundary) accepts no wrong candle, for every strategy. | Any wrong accepted candle |

H6 is a reconstruction where the recorded response was shorter than 201 candles: the older candles
come from the reference history, shifted as the response was.

## Note after the review of 2026-12-16

The statements above, their dates and their order are unchanged. The review narrowed what the recording can say
about them, see [REVIEW_CORRECTIONS.md](REVIEW_CORRECTIONS.md):

- H2 was written for "a window of 21 or more candles". It stays refuted. Responses recorded with 48 or more
  candles did not contradict it, but none of those is a MINUTE response.
- H5 was judged on the newest candle. Judged on everything a strategy uses, it fails in the same places.
- H6 is fully observed only for ema-hma on EURUSD and GOLD. Elsewhere it remains a reconstruction.
- H7 is fully observed for sma and moving-average, and for part of the others.
