"""Read trading bot status and events from the local management store.

``tb-manage`` is a frontend of the management interface
(``trading_bot.management.interface``). It reads the private local store that
strategies write by default (unless run with ``--no-management``); it never loads credentials, contacts a broker or
the trading process, or changes anything.
"""

import argparse
import json
from pathlib import Path
import sys

from trading_bot.management import schema
from trading_bot.management.interface import Command, ControlRequest, ManagementInterface
from trading_bot.management.store import ManagementReader, default_runtime_dir

PROG = "tb-manage"
EXAMPLES = """\
examples:
  tb-manage list
  tb-manage status                              # the only recorded instance
  tb-manage status --instance hma-eurusd --environment demo
  tb-manage events --instance hma-eurusd --limit 20
  tb-manage status --json                       # contract response as JSON

Status is assessed when read: a snapshot whose heartbeat is older than three
intervals, or whose process no longer holds its instance lock, is reported as stale
and its position as unknown. See docs/management.md.
"""


def build_parser():
    parser = argparse.ArgumentParser(
        prog=PROG, description=__doc__.split("\n\n", 1)[0],
        epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False)
    parser.add_argument("--runtime-dir", type=Path, metavar="DIR",
                        help=f"Management runtime directory (default: {default_runtime_dir()})")
    parser.add_argument("--json", action="store_true",
                        help="Print the management contract response as JSON")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser("list", help="List recorded instances")
    for name, text in (("status", "Show the assessed status of one instance"),
                       ("events", "Show recent events of one instance")):
        command = commands.add_parser(name, help=text, allow_abbrev=False)
        command.add_argument("--environment", choices=schema.ENVIRONMENTS)
        command.add_argument("--instance", dest="instance_id", metavar="ID")
        if name == "events":
            command.add_argument("--limit", type=int, default=20, help="default: %(default)s")
            command.add_argument("--after", dest="after_id", type=int, metavar="EVENT_ID",
                                 help="Only events after this event ID")
    return parser


def _request(args):
    command = {"list": Command.LIST_INSTANCES, "status": Command.GET_STATUS,
               "events": Command.GET_EVENTS}[args.command]
    options = {key: getattr(args, key) for key in ("environment", "instance_id", "limit", "after_id")
               if getattr(args, key, None) is not None}
    return ControlRequest(command=command, **options)


def _render(response) -> str:
    data = response.data
    if response.command == Command.LIST_INSTANCES:
        rows = data["instances"]
        if not rows:
            return "No recorded instances."
        return "\n".join(f"{row['environment'].upper():5} {row['instance_id']:32} {row['process']}"
                         for row in rows)
    if response.command == Command.GET_EVENTS:
        rows = data["events"]
        if not rows:
            return "No recorded events."
        return "\n".join(
            f"{row['id']:>6} {row['at']} {row['type']:20} "
            + " ".join(f"{key}={value}" for key, value in sorted(row["fields"].items())
                       if value is not None)
            for row in rows)
    status, assessment = data["status"] or {}, data["assessment"]
    instance = status.get("instance") or {}
    position = status.get("position") or {}
    orders = status.get("orders") or {}
    signal = status.get("last_signal") or {}
    lines = [
        f"Instance:     {data['instance_id']} ({data['environment'].upper()}) process={data['process']}",
        f"Strategy:     {instance.get('label') or '-'} | {instance.get('symbol') or '-'}",
        f"Health:       {assessment['health']} (availability {assessment['availability']}"
        + (f"; {', '.join(assessment['reasons'])}" if assessment["reasons"] else "") + ")",
        f"Lifecycle:    {status.get('lifecycle') or 'unknown'}"
        + (f" reason={status['stop_reason']}" if status.get("stop_reason") else ""),
        f"Position:     {assessment['position']}"
        + (f" {position['side']}" if assessment["position"] == "open" and position.get("side") else "")
        + (f" (verified {position['verified_at']})" if position.get("verified_at") else ""),
        f"Orders:       pending entries={orders.get('pending_entries')} "
        f"exits={orders.get('pending_exits')} uncertain={orders.get('outcome_uncertain')}",
        f"Last signal:  {signal.get('signal') or '-'}"
        + (f" (boundary {signal['boundary']})" if signal.get("boundary") else ""),
        f"Next boundary: {status.get('next_boundary') or '-'}",
        f"Heartbeat:    {status.get('heartbeat_at') or '-'}"
        + (f" ({assessment['heartbeat_age_seconds']:.0f} s ago)"
           if assessment["heartbeat_age_seconds"] is not None else ""),
    ]
    return "\n".join(lines)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    interface = ManagementInterface(ManagementReader(args.runtime_dir))
    try:
        request = _request(args)
    except ValueError:
        parser.error("invalid option value")
    response = interface.handle(request)
    if args.json:
        print(json.dumps(response.to_dict(), indent=2, sort_keys=True))
    elif response.ok:
        print(_render(response))
    else:
        print(f"{PROG}: {response.error}", file=sys.stderr)
    return 0 if response.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
