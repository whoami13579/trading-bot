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
           "A_fixed_guard": (BLUE, "s", "A: fixed delay"),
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
        axis.fill_between(x, [100 * num(r, "wrong_ci95_low_by_boundary") for r in mine],
                          [100 * num(r, "wrong_ci95_high_by_boundary") for r in mine], color=INK, alpha=.08, lw=0)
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
         "The completed candle alone, as recorded. Shaded: 95% interval of 'any difference', counting each boundary once "
         "however many instruments share it.")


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


def single_delays(results, sample):
    """{strategy: rows} of the plain fixed delays, every input read at the same moment."""
    found = {}
    for r in read(results, "mitigation_comparison.csv"):
        if (r["split"] == "all" and r["sample"] == sample and r["policy"][6:-1].isdigit()  # fixed_<N>s
                and r["timing"] != "independent"):
            found.setdefault(r["strategy"], []).append(r)
    return found


def coverage(row):
    """How much of a panel rests on complete recorded responses."""
    n, seen = int(row["decisions"]), int(row["observed_decisions"])
    return f"n={n}, {100 * seen / n:.0f}% fully observed"


def signal_chart(results, out):
    rows = single_delays(results, "own")
    fig, axes = facets(list(rows))
    for axis, (name, mine) in zip(axes, rows.items()):
        x = [int(r["policy"].split("_")[1][:-1]) for r in mine]
        axis.fill_between(x, [100 * num(r, "signal_ci95_low") for r in mine],
                          [100 * num(r, "signal_ci95_high") for r in mine], color=BLUE, alpha=.12, lw=0)
        axis.plot(x, [100 * num(r, "signal_disagreement_rate") for r in mine], color=BLUE, marker="o",
                  markersize=6, markeredgecolor=SURFACE)
        axis.set_title(f"{name}\n({coverage(mine[0])})", fontsize=10)
        axis.set_ylim(0, max(5, axis.get_ylim()[1]))
        axis.set_xlabel("fixed read delay (s)")
        axis.set_ylabel("signal differs (%)")
    save(fig, out, "signal_disagreement.png", "Signals that differ from those on settled candles",
         "n: decisions at +5 s. Shaded: 95% interval, each boundary counted once. The rest of n was completed from the "
         "reference history. '@': non-default timeframes, for sample size only.")


def layers_chart(results, out):
    """The four questions the first version answered with one number."""
    rows = {k: v for k, v in single_delays(results, "common").items() if v[0]["online_default"] == "True"}
    fig, axes = facets(list(rows), height=3.1)
    lines = (("response_discrepancy_rate", MUTED, "anything in the response"),
             ("latest_candle_discrepancy_rate", AQUA, "newest required candle"),
             ("input_discrepancy_rate", BLUE, "prices the strategy uses"),
             ("signal_disagreement_rate", ORANGE, "signal"))
    for axis, (name, mine) in zip(axes, rows.items()):
        x = [int(r["policy"].split("_")[1][:-1]) for r in mine]
        for key, color, label in lines:
            axis.plot(x, [100 * num(r, key) for r in mine], color=color, marker="o", markersize=5,
                      markeredgecolor=SURFACE, label=label)
        axis.set_title(f"{name}\n({coverage(mine[0])})", fontsize=10)
        axis.set_ylim(0, 100)
        axis.set_xlim(0, max(x) + 2)
        axis.set_xlabel("fixed read delay (s)")
        axis.set_ylabel("% that differ")
    fig.legend(*axes[0].get_legend_handles_labels(), loc="lower right", bbox_to_anchor=(0.97, 0.18), fontsize=10)
    save(fig, out, "discrepancy_layers.png", "What differs from the settled data: response, candle, input, signal",
         "Paired decisions: every policy evaluable. sma and moving-average use opening prices, so a response can be right "
         "while the candle they need is not listed yet. Coinciding lines cover each other.")


def policy_charts(results, out):
    rows = [r for r in read(results, "mitigation_comparison.csv")
            if r["split"] == "evaluation" and r["sample"] == "common" and r["online_default"] == "True"
            and r["timing"] != "independent" and "hours_75s" not in r["policy"]]
    names = list(dict.fromkeys(r["strategy"] for r in rows))
    for filename, y, scale, title, ylabel in (
            ("reliability_vs_latency.png", "input_discrepancy_rate", 100,
             "Accepted strategy inputs that differ, against waiting time", "inputs that differ (%)"),
            ("signals_vs_latency.png", "same_signal_rate_all_decisions", 100,
             "Decisions with the settled signal, skips counted as failures, against waiting time",
             "of all decisions (%)"),
            ("requests_vs_latency.png", "requests_per_decision", 1,
             "API requests against waiting time", "requests per decision")):
        fig, axes = facets(names, height=3.2)
        for axis, name in zip(axes, names):
            for method, (color, marker, label) in METHODS.items():
                mine = [r for r in rows if r["strategy"] == name and r["method"] == method]
                for checked in (False, True):
                    part = [r for r in mine if checked == any(
                        word in r["policy"] for word in ("_complete", "_guard", "_sides", "_forming", "_history"))]
                    if part:
                        axis.scatter([num(r, "measured_latency_mean_s") for r in part],
                                     [scale * num(r, y) for r in part], s=64,
                                     marker=marker, facecolor=color if not checked else SURFACE,
                                     edgecolor=color, linewidth=1.8, zorder=3, clip_on=False,
                                     label=label + (" + checks" if checked else ""))
            axis.set_title(name)
            axis.set_xlim(left=0)
            if y == "same_signal_rate_all_decisions":
                axis.set_ylim(min(95, axis.get_ylim()[0]), 100.2)
            else:
                axis.set_ylim(0, max(5, axis.get_ylim()[1]))
            axis.set_xlabel("mean measured latency (s)")
            axis.set_ylabel(ylabel)
        handles = {}
        for axis in axes:
            handles.update(zip(*axis.get_legend_handles_labels()[::-1]))
        fig.legend(handles.values(), handles.keys(), loc="lower right", bbox_to_anchor=(0.99, 0.08), fontsize=9)
        save(fig, out, filename, title, "Evaluation half, paired decisions. Open markers: an integrity check decides; "
             "most of those, and most hma and multiple-hma decisions, use reconstructed history.")


def timeframe_chart(results, out):
    """Four designs per timeframe: wrong candles accepted, skips and waiting time."""
    rows = [r for r in read(results, "timeframe_policies.csv") if r["split"] == "all"]
    used = [t for t in TIMEFRAMES if any(r["timeframe"] == t for r in rows)]

    def pick(timeframe, kind):
        """One design, its observed and reconstructed decisions added up."""
        mine = [r for r in rows if r["timeframe"] == timeframe]
        if kind == "checked":  # The longest re-reading range that starts at +15 s.
            name = max((r["policy"] for r in mine if r["policy"].startswith("match1_15_")
                        and r["policy"].endswith("_complete_wide")), key=len)
        else:
            name = {"today": "fixed_5s", "delay": "fixed_30s_hours_75s", "guard": "fixed_30s_hours_75s_guard"}[kind]
        mine = [r for r in mine if r["policy"] == name]
        total = lambda key: sum(num(r, key) for r in mine)  # noqa: E731
        return {"wrong": 100 * total("latest_candle_discrepancies") / total("accepted"),
                "skipped": 100 * total("skipped") / total("decisions"),
                "wait": sum(num(r, "latency_mean_s") * num(r, "decisions") for r in mine) / total("decisions")}
    designs = (("today", INK, "read once at +5 s (today)"), ("delay", BLUE, "read once at +30 s (HOUR, HOUR_4: +75 s)"),
               ("guard", AQUA, "the same, refused if the guard objects"),
               ("checked", ORANGE, "from +15 s, re-read until the checks pass"))
    fig, axes = plt.subplots(1, 3, figsize=(12, 0.75 * len(used) + 2.3), sharey=True)
    measures = (("wrong", "wrong candles accepted (%)"), ("skipped", "decisions skipped (%)"), ("wait", "mean wait (s)"))
    for axis, (key, label) in zip(axes, measures):
        for shift, (kind, color, name) in zip((-.33, -.11, .11, .33), designs):
            values = [pick(t, kind)[key] for t in used]
            axis.barh([y + shift for y in range(len(used))], values, height=.19, color=color, label=name)
            for y, value in enumerate(values):
                axis.text(value, y + shift, f" {value:.1f}", va="center", fontsize=8, color=INK)
        axis.set_xlabel(label)
        axis.set_xlim(0, max(1, axis.get_xlim()[1] * 1.15))
        axis.grid(axis="y", visible=False)
        axis.set_yticks(range(len(used)), used)
    axes[0].invert_yaxis()
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper left", bbox_to_anchor=(0.005, 0.95),
               ncols=2, fontsize=9)
    save(fig, out, "timeframe_designs.png", "Four ways of reading the completed candle, by timeframe",
         "Newest candle only. 0.0 means none was seen (HOUR_4: six boundaries), not that none can occur. Checks see 48 or "
         "201 candles, mostly completed from the reference.", top=0.88)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=HERE / "results")
    args = parser.parse_args(argv)
    out = args.results / "charts"
    out.mkdir(parents=True, exist_ok=True)
    for chart in (revision_chart, availability_chart, stabilization_chart, instrument_chart,
                  signal_chart, layers_chart, policy_charts, timeframe_chart):
        chart(args.results, out)
    print(f"charts written to {out}")


if __name__ == "__main__":
    main()
