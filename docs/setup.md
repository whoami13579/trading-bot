# Setup

Verified on Ubuntu 26.04.1 LTS, x86_64, WSL2, using Bash, Git 2.53.0,
uv 0.12.11, and CPython 3.12.10. The existing checkout is
`/home/chu/code/trading-bot`; no additional clone is needed.

```bash
cd /home/chu/code/trading-bot
export PATH="$HOME/.local/bin:$PATH"
export UV_CACHE_DIR=/tmp/trading-bot-uv-cache
uv --version
uv python list --only-installed
uv sync --frozen
.venv/bin/python --version
```

uv and Python 3.12 are already installed on this machine and were reused. uv finds
Python at `/home/chu/.local/share/uv/python/cpython-3.12.10-linux-x86_64-gnu/bin/python3.12`.
The system `python3` is 3.14.4; use `.venv/bin/python` or `uv run` for this project.
There is no need to change the system Python, install system pip, or activate the
virtual environment.

For a fresh Linux machine without uv, follow the
[official uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/).
If Python 3.12 is absent, run `uv python install 3.12`, then `uv sync --frozen`.
[uv detects existing Python installations](https://docs.astral.sh/uv/guides/install-python/).
The first sync downloads locked packages from PyPI. It does not contact Capital.com.
`--frozen` preserves `uv.lock`; do not regenerate it as part of setup.

The read-only Discord monitor uses the optional `discord` extra (discord.py and
aiohttp). Install it only where `tb-discord` runs: `uv sync --frozen --extra discord`
(or `--locked`). A plain sync without `--extra discord` removes it again.
`tb-check-environment` reports whether it is installed. See [Discord monitoring](discord.md).

The cache override makes uv usable within the restricted development workspace,
where the default home cache is read-only. It applies only to the current shell.
If uv reports a hardlink fallback across filesystems, copying is harmless; set
`export UV_LINK_MODE=copy` to silence that warning. No OS packages are needed. uv builds the editable project using setuptools in an isolated build environment; runtime dependencies remain locked.

## Safe offline validation

After syncing, run:

```bash
cd /home/chu/code/trading-bot
export UV_CACHE_DIR=/tmp/trading-bot-uv-cache
uv sync --frozen --offline --check
uv pip check --python .venv/bin/python
uv run --locked tb-check-environment     # same as: .venv/bin/python scripts/check_environment.py
```

The checker verifies Python 3.12 and all seven locked package versions, compiles
root, scripts, tests, and src Python files, imports dependencies and safe project modules, checks
explicit `TradingApi` constructor signatures statically, and exercises indicators and legacy
price readers with synthetic data. It runs the `test.py`, `scripts/`, history-probe module and installed console CLI `--help` paths
with API construction, HTTP requests, network connections, dotenv loading, and
sleep blocked. The checker inspects `test.py` statically and exercises its help path; the regression suite also runs `test.py` against a mocked DEMO broker, so no order is sent. No account access is needed. To check your Capital.com setup with one real DEMO order, run `uv run test.py` (see the [DEMO order test](integration-testing.md#demo-order-test-testpy)).

You can also inspect the supported CLIs individually without starting a loop:

```bash
uv run --offline --no-sync tb-trade --help
uv run --offline --no-sync tb-trade --list-strategies
uv run --offline --no-sync tb-trade --strategy hma --help
uv run --offline --no-sync tb-trade --strategy multiple-hma --help
uv run --offline --no-sync tb-trade --strategy ema-hma --help
uv run --offline --no-sync tb-backtest --list-strategies
uv run --offline --no-sync tb-ping --help
```

The legacy console forms (`trading-bot-hma --help`, `trading-bot-multiple-hma --help`,
`trading-bot-ema-hma --help`, `trading-bot-ping --help`, …) print the same options.
The root-level `hma.py`, `main.py`, … wrappers were removed; see the
[migration table](cli.md#removed-root-level-modules).
`uv --offline` prevents uv from downloading packages; it does **not** prevent a
Python program from accessing the network. These help commands are safe because
argument parsing exits on `--help` before configuration or API construction;
`tb-trade --help` and `--list-strategies` do not even import a strategy module.
See the [CLI guide](cli.md) for every command.
Use the checker above for validation with network access blocked in Python.


## Editable installation and builds

The project now requires Python >=3.12; `.python-version` selects 3.12. Run
`uv sync --locked` after updating the checkout to install the src package and its
console commands: the preferred `tb-*` commands and the original `trading-bot-*`
commands. `uv run --locked tb-check-offline` (equivalently
`uv run --locked scripts/check_offline.py`) runs unittest discovery under socket,
HTTP and credential-loading guards. The old `scripts/test_offline.py` command is
an alias. `uv build` produces an sdist and wheel; the wheel includes
only the package and metadata. The sdist also includes public checkout tools,
tests, fixtures and documentation, never `.env` or integration journals.

Editable installs retain fixed checkout paths independently of the working
directory. A standalone wheel has no associated checkout: its default configuration
and journal root is `<sys.prefix>/share/trading-bot`, and missing configuration fails
closed. This does not search the shell's current directory. Operational development
commands and the environment/offline checkers require the editable checkout.
API callers can continue supplying explicit credential arguments or a credential
file to the existing loader. No CLI or implicit credential search was added.

See [configuration](configuration.md), [safety](trading-safety.md), and
[integration procedures](integration-testing.md) before contacting an account.
