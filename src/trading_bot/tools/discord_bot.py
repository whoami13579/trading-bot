"""Run the optional Discord monitor (and opt-in DEMO control) for trading bot instances.

``tb-discord`` is an independent process and a frontend of the management interface.
It reads the private local management store that strategies write by default
(unless run with ``--no-management``), answers guild-scoped slash commands from allowlisted users and posts
notifications. It never loads Capital.com credentials or contacts a broker, and is
read-only unless ``DISCORD_CONTROL_USER_IDS`` is set: those users can then pause, resume
and stop DEMO instances started with ``--remote-control``. Requires the ``discord`` extra.
"""

import argparse
import json
import logging
from pathlib import Path
import sys

from trading_bot.discord_monitor import config as discord_config
from trading_bot.discord_monitor.service import DEFAULT_POLL_INTERVAL, DiscordService
from trading_bot.management import schema
from trading_bot.management.control_socket import ControlClient
from trading_bot.management.interface import Command, ControlRequest, ManagementInterface
from trading_bot.management.store import ManagementReader, default_runtime_dir

PROG = "tb-discord"
INSTALL_HINT = "install the optional extra: uv sync --locked --extra discord"
EXAMPLES = f"""\
examples:
  uv sync --locked --extra discord              # once: install discord.py
  uv run tb-discord --check-config              # validate .env.discord; no connection
  uv run tb-discord                             # serve until Ctrl+C
  uv run tb-discord --runtime-dir .runtime      # a repository-local management store

Configuration: a private .env.discord (mode 600) beside .env; see .env.discord.example
and docs/discord.md. Default configuration file: {discord_config.DEFAULT_PATH.name}.
"""


def _positive_seconds(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds") from None
    if not 1.0 <= value <= 3600.0:
        raise argparse.ArgumentTypeError("must be between 1 and 3600 seconds")
    return value


def build_parser():
    parser = argparse.ArgumentParser(
        prog=PROG, description=__doc__.split("\n\n", 1)[0], epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--config", type=Path, metavar="FILE",
                        help="Private Discord configuration (default: .env.discord in this checkout)")
    parser.add_argument("--runtime-dir", type=Path, metavar="DIR",
                        help=f"Management runtime directory (default: {default_runtime_dir()})")
    parser.add_argument("--poll-interval", type=_positive_seconds, default=DEFAULT_POLL_INTERVAL,
                        metavar="SECONDS", help="Store poll interval (default: %(default)s)")
    parser.add_argument("--check-config", action="store_true",
                        help="Validate the configuration and the store, print a summary without "
                             "the token or IDs, and exit without connecting to Discord")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        config = discord_config.load_config(args.config)
    except discord_config.DiscordConfigError as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 2
    reader = ManagementReader(args.runtime_dir)
    interface = ManagementInterface(
        reader, control=ControlClient(reader) if config.control_enabled else None)
    if args.check_config:
        listing = interface.handle(ControlRequest(command=Command.LIST_INSTANCES))
        summary = {**config.summary(), "store": "readable" if listing.ok else listing.error,
                   "recorded_instances": (len([entry for entry in listing.data["instances"]
                                               if entry["environment"] in config.environments])
                                          if listing.ok else None)}
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    from trading_bot.discord_monitor import gateway
    try:
        gateway.require_discord()
    except gateway.DiscordUnavailable:
        print(f"{PROG}: {gateway.EXTRA_MISSING}: {INSTALL_HINT}", file=sys.stderr)
        return 2

    def service(transport):
        return DiscordService(config, interface, transport, poll_interval=args.poll_interval)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        gateway.run(config, service)
    except RuntimeError as error:
        # Only fixed codes are printed; any other message could carry unexpected text.
        code = str(error)
        print(f"{PROG}: {code if schema.code(code) == code else 'discord_client_failed'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
