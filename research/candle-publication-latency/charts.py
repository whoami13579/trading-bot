"""Static charts of ``results/`` (PNG). matplotlib is not a project dependency:

  uv run --locked --with matplotlib==3.10.8 python research/candle-publication-latency/charts.py
"""

import argparse
import csv
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

HERE = Path(__file__).resolve().parent
TIMEFRAMES = ("MINUTE", "MINUTE_5", "MINUTE_15", "MINUTE_30", "HOUR", "HOUR_4")
INK, MUTED, GRID, SURFACE = "#191919", "#666666", "#e4e4e4", "#ffffff"
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
METHODS = {"baseline": (INK, "o", "Baseline (+5 s)"), "A_fixed": (BLUE, "s", "A: fixed delay"),
           "B_adaptive": (AQUA, "^", "B: adaptive delay"),
           "C_verification": (ORANGE, "D", "C: verification from +5 s"),
           "D_hybrid": (ORANGE, "P", "D: delay, then verification")}
plt.rcParams.update({
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "font.size": 10, "text.color": INK,
    "axes.edgecolor": GRID, "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 1, "axes.axisbelow": True,
    "axes.spines.top": False, "axes.spines.right": False, "lines.linewidth": 2,
    "lines.solid_capstyle": "round", "axes.titlesize": 11, "axes.titlelocation": "left",
    "legend.frameon": False, "savefig.dpi": 130,
})


def read(folder, name):
    with open(folder / name, encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def num(row, key):
    return float(row[key]) if row[key] not in ("", None) else float("nan")


def save(fig, folder, name, title, note, top=0.97):
    fig.suptitle(title, x=0.01, ha="left", fontsize=13, fontweight="bold")
    fig.text(0.01, 0.005, note, ha="left", va="bottom", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.04, 1, top))
    fig.savefig(folder / name)
    plt.close(fig)


def facets(items, columns=3, height=2.9):
    rows = -(-len(items) // columns)
    fig, axes = plt.subplots(rows, columns, figsize=(11, height * rows + 0.6), squeeze=False)
    for axis in axes.flat[len(items):]:
        axis.set_visible(False)
    return fig, list(axes.flat[:len(items)])


def revision_chart(results, out):
    rows = read(results, "revision_summary.csv")
    used = [t for t in TIMEFRAMES if any(r["group"] == t for r in rows)]
    fig, axes = facets(used)
    for axis, timeframe in zip(axes, used):
        mine = [r for r in rows if r["group"] == timeframe and num(r, "offset") <= 60]
        x = [num(r, "offset") for r in mine]
        share = lambda key: [100 * num(r, key) / num(r, "candles") for r in mine]  # noqa: E731
        axis.fill_between(x, [100 * num(r, "wrong_ci95_low") for r in mine],
                          [100 * num(r, "wrong_ci95_high") for r in mine], color=INK, alpha=.08, lw=0)
        axis.plot(x, [100 * num(r, "wrong_rate") for r in mine], color=INK, label="any difference")
        axis.plot(x, share("stale"), color=BLUE, label="final ticks missing")
        axis.plot(x, share("shifted"), color=ORANGE, label="ask prices one candle off")
        axis.set_title(f"{timeframe}  ({mine[0]['candles']} candles)")
        axis.set_ylim(0, 100)
        axis.set_xlim(0, 62)
        axis.set_xlabel("seconds after completion")
        axis.set_ylabel("% of reads")
    axes[0].legend(loc="upper right", fontsize=9)
    save(fig, out, "revision_vs_elapsed.png", "Just-completed candles read differently from their settled values",
         "Intended sampling offsets; shaded: 95% Wilson interval of 'any difference'. Reference: the latest settled reading.")


def availability_chart(results, out):
    rows = read(results, "availability_summary.csv")
    used = [t for t in TIMEFRAMES if any(r["timeframe"] == t for r in rows)]
    fig, axes = facets(used)
    for axis, timeframe in zip(axes, used):
        totals = {}
        for row in (r for r in rows if r["timeframe"] == timeframe and num(r, "offset") <= 60):
            n, offset = num(row, "reads"), num(row, "offset")
            total = totals.setdefault(offset, [0, 0, 0])
            total[0] += n
            total[1] += n * num(row, "completed_candle_absent_rate")
            total[2] += n * num(row, "forming_candle_absent_rate")
        x = sorted(totals)
        for index, color, label in ((1, BLUE, "completed candle"), (2, ORANGE, "new forming candle")):
            axis.plot(x, [100 * (1 - totals[o][index] / totals[o][0]) for o in x], color=color, label=label)
        axis.set_title(timeframe)
        axis.set_ylim(0, 104)
        axis.set_xlim(0, 62)
        axis.set_xlabel("seconds after the boundary")
        axis.set_ylabel("% of reads listing it")
    axes[0].legend(loc="lower right", fontsize=9)
    save(fig, out, "availability_vs_elapsed.png", "The completed candle is listed at once; the next one appears later",
         "All instruments pooled; boundaries without any candle (closed market) excluded.")


def stabilization_chart(results, out):
    rows = read(results, "stabilization_latency.csv")
    used = [t for t in TIMEFRAMES if any(r["group"] == t for r in rows)]
    fig, axis = plt.subplots(figsize=(9, 0.75 * len(used) + 2))
    marks = (("median", BLUE, -.2), ("p95", ORANGE, 0), ("p99", INK, .2))
    top = 5
    for y, timeframe in enumerate(used):
        row = next(r for r in rows if r["group"] == timeframe and r["cause"] == "any")
        for name, color, shift in marks:
            low, high = num(row, name + "_after_s"), num(row, name + "_by_s")
            finite = high if high != float("inf") else 330
            top = max(top, finite)
            axis.plot([low, finite], [y + shift] * 2, color=color, lw=7, solid_capstyle="butt",
                      label=name if y == 0 else None)
    axis.set_yticks(range(len(used)), [f"{t}" for t in used])
    axis.invert_yaxis()
    axis.set_xlim(0, top * 1.05)
    axis.set_xlabel("seconds after completion")
    axis.legend(loc="lower left", bbox_to_anchor=(0, 1), ncols=3, fontsize=9)
    save(fig, out, "stabilization_latency.png", "When a completed candle stops reading differently",
         "Each bar is the interval that contains the quantile: after the last wrong read was requested, by the first right response.")


def instrument_chart(results, out):
    rows = read(results, "revision_summary.csv")
    groups = [r for r in rows if "/" in r["group"]]
    epics = sorted({r["group"].split("/")[0] for r in groups})
    used = [t for t in TIMEFRAMES if any(r["group"].endswith("/" + t) for r in groups)]
    offsets = (5, 10, 15, 20)
    fig, axes = plt.subplots(1, len(offsets), figsize=(12, 0.45 * len(epics) + 2.2), sharey=True)
    for axis, offset in zip(axes, offsets):
        cells = {tuple(r["group"].split("/")): 100 * num(r, "wrong_rate") for r in groups
                 if num(r, "offset") == offset}
        grid = [[cells.get((e, t), float("nan")) for t in used] for e in epics]
        axis.imshow(grid, cmap="Blues", vmin=0, vmax=100, aspect="auto")
        for i, line in enumerate(grid):
            for j, value in enumerate(line):
                if value == value:
                    axis.text(j, i, f"{value:.0f}", ha="center", va="center", fontsize=9,
                              color=SURFACE if value > 55 else INK)
        axis.set_xticks(range(len(used)), [t.replace("MINUTE_", "M").replace("MINUTE", "M1")
                                           .replace("HOUR_", "H").replace("HOUR", "H1") for t in used])
        axis.set_yticks(range(len(epics)), epics)
        axis.set_title(f"read at +{offset} s")
        axis.grid(False)
        axis.tick_params(length=0)
    save(fig, out, "instrument_timeframe.png", "Share of reads (%) that differ from the settled candle",
         "Blank: not sampled. Small samples for HOUR and HOUR_4; see candle_summary.csv.")


def signal_chart(results, out):
    rows = [r for r in read(results, "mitigation_comparison.csv")
            if r["split"] == "all" and r["sample"] == "own" and r["policy"][6:-1].isdigit()]  # fixed_<N>s
    names = list(dict.fromkeys(r["strategy"] for r in rows))
    fig, axes = facets(names)
    for axis, name in zip(axes, names):
        mine = [r for r in rows if r["strategy"] == name]
        x = [int(r["policy"].split("_")[1][:-1]) for r in mine]
        axis.fill_between(x, [100 * num(r, "signal_ci95_low") for r in mine],
                          [100 * num(r, "signal_ci95_high") for r in mine], color=BLUE, alpha=.12, lw=0)
        axis.plot(x, [100 * num(r, "signal_disagreement_rate") for r in mine], color=BLUE, marker="o",
                  markersize=6, markeredgecolor=SURFACE)
        axis.set_title(f"{name}  (n={mine[0]['decisions']})")
        axis.set_ylim(0, max(5, axis.get_ylim()[1]))
        axis.set_xlabel("fixed read delay (s)")
        axis.set_ylabel("signal differs (%)")
    save(fig, out, "signal_disagreement.png", "Signals that differ from those on settled candles",
         "n: decisions. Shaded: 95% bootstrap interval over boundaries. '@' marks non-default timeframes, added for sample size only.")


def policy_charts(results, out):
    rows = [r for r in read(results, "mitigation_comparison.csv")
            if r["split"] == "evaluation" and r["sample"] == "common" and r["online_default"] == "True"]
    names = list(dict.fromkeys(r["strategy"] for r in rows))
    for filename, x, y, scale, title, xlabel, ylabel in (
            ("reliability_vs_latency.png", "latency_mean_s", "candle_wrong_rate", 100,
             "Wrong input candles accepted, against decision latency", "mean decision latency (s)",
             "accepted candles that are wrong (%)"),
            ("signals_vs_latency.png", "latency_mean_s", "signal_disagreement_rate", 100,
             "Signal reliability against decision latency", "mean decision latency (s)", "signal differs (%)"),
            ("requests_vs_latency.png", "latency_mean_s", "requests_per_decision", 1,
             "API requests against decision latency", "mean decision latency (s)", "requests per decision")):
        fig, axes = facets(names, height=3.2)
        for axis, name in zip(axes, names):
            for method, (color, marker, label) in METHODS.items():
                mine = [r for r in rows if r["strategy"] == name and r["method"] == method]
                for checked in (False, True):
                    part = [r for r in mine if ("_complete" in r["policy"] or r["policy"].endswith("_sides_wide")) == checked]
                    if part:
                        axis.scatter([num(r, x) for r in part], [scale * num(r, y) for r in part], s=64,
                                     marker=marker, facecolor=color if not checked else SURFACE,
                                     edgecolor=color, linewidth=1.8, zorder=3, clip_on=False,
                                     label=label + (" + checks" if checked else ""))
            axis.set_title(name)
            axis.set_xlim(left=0)
            axis.set_ylim(0, max(5, axis.get_ylim()[1]))
            axis.set_xlabel(xlabel)
            axis.set_ylabel(ylabel)
        handles = {}
        for axis in axes:
            handles.update(zip(*axis.get_legend_handles_labels()[::-1]))
        fig.legend(handles.values(), handles.keys(), loc="lower right", bbox_to_anchor=(0.99, 0.08), fontsize=9)
        save(fig, out, filename, title, "Evaluation half only (chronologically later), boundaries at which every policy can be evaluated. "
             "Open markers: the response must pass an integrity check.")


def timeframe_chart(results, out):
    """Three designs per timeframe: wrong candles accepted, skips and waiting time."""
    rows = [r for r in read(results, "timeframe_policies.csv") if r["split"] == "all"]
    used = [t for t in TIMEFRAMES if any(r["timeframe"] == t for r in rows)]

    def pick(timeframe, kind):
        mine = [r for r in rows if r["timeframe"] == timeframe]
        if kind != "checked":
            delay = "fixed_75s" if kind == "recommended" and timeframe.startswith("HOUR") else (
                "fixed_30s" if kind == "recommended" else kind)
            return next(r for r in mine if r["policy"] == delay)
        # The longest re-reading range that starts at +15 s.
        found = [r for r in mine if r["policy"].startswith("match1_15_") and r["policy"].endswith("_complete_wide")]
        return max(found, key=lambda r: len(r["policy"]))
    designs = (("fixed_5s", INK, "read once at +5 s (today)"), ("recommended", BLUE, "read once at +30 s (HOUR, HOUR_4: +75 s)"),
               ("checked", ORANGE, "from +15 s, re-read until the checks pass"))
    fig, axes = plt.subplots(1, 3, figsize=(12, 0.6 * len(used) + 2.2), sharey=True)
    measures = (("wrong_rate", 100, "wrong candles accepted (%)"), ("skipped_rate", 100, "decisions skipped (%)"),
                ("latency_mean_s", 1, "mean wait (s)"))
    for axis, (key, scale, label) in zip(axes, measures):
        for shift, (kind, color, name) in zip((-.26, 0, .26), designs):
            values = [scale * num(pick(t, kind), key) for t in used]
            axis.barh([y + shift for y in range(len(used))], values, height=.22, color=color, label=name)
            for y, value in enumerate(values):
                axis.text(value, y + shift, f" {value:.1f}", va="center", fontsize=8, color=INK)
        axis.set_xlabel(label)
        axis.set_xlim(0, max(1, axis.get_xlim()[1] * 1.15))
        axis.grid(axis="y", visible=False)
        axis.set_yticks(range(len(used)), used)
    axes[0].invert_yaxis()
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper left", bbox_to_anchor=(0.005, 0.94),
               ncols=3, fontsize=9)
    save(fig, out, "timeframe_designs.png", "Three ways of reading the completed candle, by timeframe",
         "All boundaries whose reads were recorded. MINUTE re-reads end at +30 s, HOUR and HOUR_4 at +90 s, others at +60 s.",
         top=0.91)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=HERE / "results")
    args = parser.parse_args(argv)
    out = args.results / "charts"
    out.mkdir(parents=True, exist_ok=True)
    for chart in (revision_chart, availability_chart, stabilization_chart, instrument_chart,
                  signal_chart, policy_charts, timeframe_chart):
        chart(args.results, out)
    print(f"charts written to {out}")


if __name__ == "__main__":
    main()
