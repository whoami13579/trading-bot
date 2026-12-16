"""Describe the unpublished raw data and the analysis: ``results/manifest.json``. Offline.

  uv run --locked python research/candle-publication-latency/manifest.py

Run it from a clean checkout of the commit that holds the analysis code, after analyze.py
and charts.py. The manifest identifies the data exactly, so that a holder of the files can
check them. It contains no candle, account or credential, and does not make the results
reproducible for anyone without the files.
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from candle_latency import plan  # noqa: E402
from candle_latency.collector import DATA  # noqa: E402

ANALYSIS_VERSION = 2  # 1: the analysis of commit a77faf8. 2: REVIEW_CORRECTIONS.md.
RUNS = {"smoke": "trial of the harness; in no table", "pilot": "exploration; in no table",
        "expanded": "every published table"}
# What recorded the data. The runs were made from a working tree before the first commit;
# these files were not edited after the expanded run started (plan.py: one trailing blank).
COLLECTION_CODE = ("collect.py", *(f"candle_latency/{n}.py" for n in ("guard", "plan", "collector", "candles")))
ANALYSIS_CODE = ("analyze.py", "charts.py", "manifest.py",
                 *(f"candle_latency/{n}.py" for n in ("observations", "policies", "replay", "study")))
COMMANDS = (
    "uv run --locked python research/candle-publication-latency/analyze.py --run expanded",
    "uv run --locked --with matplotlib==3.10.8 python research/candle-publication-latency/charts.py",
    "uv run --locked python research/candle-publication-latency/manifest.py",
)


def digest(path):
    value = hashlib.sha256()
    with open(path, "rb") as stream:
        while block := stream.read(1 << 20):
            value.update(block)
    return {"bytes": path.stat().st_size, "sha256": value.hexdigest()}


def describe(run, directory=DATA):
    """One run: times, files and how many records of each kind it holds."""
    folder = directory / run
    state, records = json.loads((folder / "state.json").read_text(encoding="utf-8")), Counter()
    with open(folder / "observations.jsonl", encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            records[record["k"] + ("_error" if record.get("err") else "")] += 1
    return {"use": RUNS.get(run, ""), "configuration": state.get("config"),
            "configuration_sha256_12": state.get("config_digest"), "collection_started": state.get("started"),
            "collection_ended": state.get("updated"), "status": state.get("status"),
            "boundary_of_last_request": state.get("last_boundary"), "requests": state.get("segment_requests"),
            "records": dict(sorted(records.items())),
            "files": {name: digest(folder / name) for name in ("observations.jsonl", "state.json")}}


def git(*arguments):
    return subprocess.run(["git", "-C", str(HERE), *arguments], capture_output=True, text=True,
                          check=True).stdout.strip()


def main():
    configurations = {}
    for path in sorted((HERE / "config").glob("*.json")):
        config = plan.load(path)
        configurations[path.name] = {**digest(path), "instruments": sorted({e for e, _ in config.series}),
                                     "timeframes": sorted({t for _, t in config.series}),
                                     "series": len(config.series), "content": json.loads(path.read_text())}
    code = [*COLLECTION_CODE, *ANALYSIS_CODE]
    results = HERE / "results"
    manifest = {
        "analysis_version": ANALYSIS_VERSION, "analysis_commit": git("rev-parse", "HEAD"),
        "analysis_code_modified_since_commit": bool(git("status", "--porcelain", "--", *code)),
        "collection_code_first_committed_in": "a77faf8e65c0b39af22e1c4ec1d5eb37b0145c45",
        "raw_data": "local and git-ignored: .cache/candle-latency/<run>/. Not published.",
        "runs": {run: describe(run) for run in RUNS}, "configurations": configurations,
        "code_sha256": {name: digest(HERE / name)["sha256"] for name in code},
        "commands": COMMANDS,
        "results_sha256": {str(p.relative_to(results)): digest(p)["sha256"] for p in sorted(results.rglob("*"))
                           if p.suffix in (".csv", ".png") or p.name == "summary.json"},
    }
    (results / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"manifest written; analysis commit {manifest['analysis_commit'][:12]}, "
          f"modified since: {manifest['analysis_code_modified_since_commit']}")


if __name__ == "__main__":
    main()
