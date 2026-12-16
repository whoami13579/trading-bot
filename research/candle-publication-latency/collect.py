"""Start, resume, stop or inspect a bounded read-only collection run (DEMO only).

  uv run --locked python research/candle-publication-latency/collect.py budget CONFIG --hours 24
  uv run --locked python research/candle-publication-latency/collect.py start  CONFIG --hours 24 --run-id ID
  uv run --locked python research/candle-publication-latency/collect.py resume CONFIG --run-id ID
  uv run --locked python research/candle-publication-latency/collect.py stop   --run-id ID
  uv run --locked python research/candle-publication-latency/collect.py status --run-id ID

There is no LIVE option. Every run ends at its planned time or on SIGINT/SIGTERM.
"""

import argparse
import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from candle_latency import collector, plan  # noqa: E402

MAX_HOURS = 24 * 8


def holder():
    """PID holding the collector lock, or None. Reads the lock, never process names."""
    import fcntl

    try:
        with open(collector.DATA / "collector.lock", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None  # Nobody holds it.
            except BlockingIOError:
                return int(handle.read() or 0) or None
    except FileNotFoundError:
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("budget", "start", "resume", "stop", "status"))
    parser.add_argument("config", nargs="?")
    parser.add_argument("--hours", type=float)
    parser.add_argument("--run-id")
    args = parser.parse_args(argv)
    if args.command in ("budget", "start") and not (args.hours and 0 < args.hours <= MAX_HOURS):
        parser.error(f"--hours is required, at most {MAX_HOURS}")
    if args.command in ("budget", "start", "resume") and not args.config:
        parser.error("a configuration file is required")
    if args.command != "budget" and not (args.run_id and args.run_id.replace("-", "").isalnum()):
        parser.error("--run-id is required (letters, digits and hyphens)")
    if args.command == "budget":
        start = int(collector.utc_now()) // 14400 * 14400  # Includes a HOUR_4 boundary.
        print(json.dumps(plan.budget(plan.load(args.config), start,
                                     start + int(args.hours * 3600)), indent=1))
        return 0
    store = collector.RunStore(args.run_id)
    if args.command in ("stop", "status"):
        state = store.load()
        running = holder() == state.get("pid") and state.get("pid") is not None
        if args.command == "stop" and running:
            os.kill(state["pid"], signal.SIGTERM)
        print(json.dumps({**state, "process_running": running}, indent=1))
        return 0
    completed = collector.collect(plan.load(args.config), args.run_id,
                                  hours=args.hours if args.command == "start" else None)
    print("collection completed" if completed else "collection stopped; resume to continue")
    return 0 if completed else 3


if __name__ == "__main__":
    raise SystemExit(main())
