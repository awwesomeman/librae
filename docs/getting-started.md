# Getting started

This guide covers installation, a first run, and contributor setup. System
boundaries and API design live in [`architecture.md`](../architecture.md);
usage examples and runtime behavior live in
[`docs/guides/engine-usage.md`](guides/engine-usage.md); runnable strategy
patterns live in the [examples index](../examples/README.md).

## Requirements

- Python 3.12 or newer
- Git only for a repository clone or direct Git installation
- [`uv`](https://docs.astral.sh/uv/) for the repository development workflow

The base install depends only on NumPy and pandas. TimescaleDB, the
monitoring console, chart viewing, exchange calendars, CLI wiring, notification clients, and
broker SDKs are optional. A direct Python backtest needs none of them unless
an instrument's trading calendar is used: a TAIFEX futures series, for example,
needs the `calendars` extra.

## Choose an installation workflow

| Workflow | Network at install time | Provides | Does not provide |
|---|---|---|---|
| Clone + editable install | Git host and package index or configured caches | Installed package plus repository examples, tests, Compose files, and deployment scripts | A frozen application dependency graph unless the caller keeps one |
| Direct Git dependency | Git host and package index or configured caches | Installed package and packaged SQL resources | Repository examples, Compose files, deployment scripts, or offline installation |
| Built wheel | Only the wheel's runtime dependencies | Installed package and packaged resources without a checkout | Repository-only files |
| Target-specific wheelhouse | No network on the target | Installed package, selected extras, and their runtime dependencies | One wheelhouse that is automatically portable across every OS, architecture, and Python version |

The wheel intentionally contains `librae.*`, the console entry point, SQL
schema files, and the monitoring console. It does not contain `examples/`,
`deploy/`, `tests/`, or the documentation tree. Clone the repository when you
want the runnable examples or reference Docker/VM workflow. A package-only
application can use the installed integrations with its own infrastructure.

## Install as a dependency

Librae is not on PyPI yet. Install the current default branch directly from
GitHub:

```bash
python -m pip install "librae @ git+https://github.com/awwesomeman/librae.git"
```

An unpinned Git dependency moves with the default branch. Pin a tag or full
commit SHA to identify the Librae source:

```bash
python -m pip install "librae @ git+https://github.com/awwesomeman/librae.git@<tag-or-full-sha>"
```

This does not pin NumPy, pandas, or optional integration dependencies. Keep a
lock file or wheelhouse in the calling application when the complete
environment must be repeatable.

The version is derived from Git by `setuptools_scm`; `pip show librae` and
`librae.__version__` identify the installed build. In a mutable clone,
`librae/_version.py` is generated during installation and does not update
merely because the working tree changes. After switching revisions, rerun
`uv sync` or reinstall the package. Use `git rev-parse HEAD` to inspect the
working tree revision.

### Optional dependencies

Install only the integration you use:

| Extra | Purpose |
|---|---|
| `calendars` | Exchange-session labeling and resampling |
| `cli` | Repository YAML/CLI orchestration helpers |
| `db` | TimescaleDB persistence and durable live state |
| `crypto-live` | CCXT crypto adapter |
| `tw-live` | Shioaji Taiwan futures adapter; stock account routing is not currently supported |
| `us-live` | IBKR US stocks and futures adapter |
| `stocks-data` | Binance Stocks catalog and latest quotes |
| `telegram` | Telegram notifications |
| `console` | Read-only Streamlit monitoring console over the database |

For example:

```bash
python -m pip install "librae[db,crypto-live] @ git+https://github.com/awwesomeman/librae.git@<tag-or-full-sha>"
```

### Restricted-network installation

On a networked machine matching the target OS, architecture, and Python
version, build Librae and the runtime dependencies for the selected extras
into a normal wheelhouse:

```bash
python -m pip wheel --wheel-dir wheelhouse "librae[db] @ git+https://github.com/awwesomeman/librae.git@<full-sha>"
```

Copy `wheelhouse/` to the target, then install without contacting an index:

```bash
python -m pip install --no-index --find-links wheelhouse "librae[db]"
```

Because the target installs a built Librae wheel, it does not need Git or
PEP 517 build tools. Build a separate wheelhouse when the target platform,
Python version, or selected extras differ. Configure private indexes,
certificates, proxies, authentication, and caches through normal `pip` or
organization policy; do not disable TLS verification in project commands.

## Run a package-only research backtest

This example runs from an installed distribution. It does not import the
repository `examples` package or enable a database, UI, notifier, or broker:

```python
import pandas as pd

from librae import Backtest, Context, CostModel, OrderIntent, Strategy


class BuyOnce(Strategy):
    def on_bar(self, context: Context) -> list[OrderIntent]:
        if context.period_index == 0:
            return [
                OrderIntent(action="long", symbol=context.symbol, quantity=1.0)
            ]
        return []


timestamps = pd.date_range("2025-01-01", periods=6, freq="h", tz="UTC")
index = pd.MultiIndex.from_arrays(
    [["BTCUSDT"] * len(timestamps), timestamps],
    names=["symbol", "datetime"],
)
close = pd.Series(
    [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
    index=index,
)
data = pd.DataFrame(
    {
        "open": close,
        "high": close + 0.5,
        "low": close - 0.5,
        "close": close,
        "volume": 1_000.0,
    },
    index=index,
)

backtest = Backtest(
    data=data,
    strategy=BuyOnce(),
    initial_balance=10_000.0,
    currency="USDT",
    cost_model=CostModel.zero(),
    data_source="synthetic",
)
backtest.run()
print(backtest.build_output().metrics)
```

This direct-constructor path is intentionally a minimal in-memory research
example. Promotion to sim/live requires an explicit `RunConfig`, exact market
data subscriptions, an adapter, runtime cadence, and durable state. Clone the
repository and start from the complete runners below when you need that
promotable wiring; copying only this snippet is not a deployment workflow.

## Run the examples

The repository examples use deterministic synthetic data:

```bash
git clone https://github.com/awwesomeman/librae.git
cd librae
uv sync --extra test --extra dev
uv run python -m examples.simple_sma.run --mode backtest --no-db
```

Continue with the [examples guide](../examples/README.md) to compare a
single-asset strategy, a prepared target-weight schedule, cross-sectional
selection, a strategy-owned optimizer, and an explicitly sized multi-leg
decision. Use the [strategy readiness checklist](guides/strategy-readiness.md)
before promoting a strategy beyond research.

## Add a new instrument

A symbol already in `librae/config/symbols.py`'s registry needs no
configuration — copy an existing entry for the same broker/asset class as a
working example. An unregistered contract of a built-in futures product
(`ProductInfo` in `librae/config/symbols.py`) sets `product` in its
`instrument_overrides` and inherits the product's specs and fee, leaving only
its route (`data_source`, `data_adapter`, `continuous_alias` or
`contract_month`). Any other unregistered symbol needs `instrument_overrides`
in `config.yaml`, resolved from three separate sources:

1. **The field schema** — routing and identity fields such as
   `venue_symbol`/`currency`/`security_type`/`exchange`/`continuous_alias`/
   `contract_month`, plus the optional common execution rules
   `quantity_step`/`min_quantity`/`price_increment`/`min_notional`. Unknown
   keys and invalid values are rejected when `RunConfig` is built. Accounting
   fields such as `multiplier` and cost-model `tick_size` belong in
   `symbol_cost_overrides`; a contract with no product declares its venue's
   margin terms in `margin` (see
   [Account margin](guides/engine-usage.md#account-margin)). Instrument
   metadata is defined by `SymbolInfo`; the
   broker request boundary is
   `PositionRequest`/`OrderRequest` in
   [`librae/live/executor.py`](../librae/live/executor.py), and both are walked
   through with worked IBKR stock and futures examples in the "Per-symbol
   overrides" section of [`architecture.md`](../architecture.md).
2. **Broker-specific rules** — which fields a given broker actually needs
   (for example, IBKR SMART-routes stocks by symbol alone and needs
   `exchange` only for futures) are documented in that adapter's module
   docstring: `librae/brokers/{shioaji,crypto,ibkr}_adapter.py`.
3. **The real-world value** (which `exchange` code, which `security_type`) —
   this is the broker's own contract data, not something Librae can look up
   for you. Check the broker's contract search (IBKR TWS/Gateway, Shioaji's
   `api.Contracts`, or `exchange.load_markets()` for a CCXT venue).

A registered symbol can still override select routing fields per run via
`instrument_overrides`; execution broker selection never falls back from
`data_source` — set `strategy.broker` or
`instrument_overrides.<symbol>.broker` explicitly.

Set `quantity_step`, `min_quantity`, and `min_notional` only when they are stable
constraints shared by research and live execution. The engine rounds quantity
down before margin, liquidity, and risk checks, then applies the minimum notional
to exposure-increasing orders; exits are never blocked by an entry minimum.
Set `price_increment` from authoritative venue metadata when strategies submit
explicit limit or protective prices. It is deliberately separate from the
cost-model `tick_size`, which is only a slippage approximation and never an
executable-price authority. Broker-discovered precision and changing venue
rules remain final adapter checks; do not copy a transient value into the
built-in registry.

## Environment variables

Librae components read environment variables but do not load `.env` files.
The calling process chooses how to load them, for example:

```bash
uv run --env-file .env python -m your_strategy.run --mode backtest
```

When working from a clone, configuration is split by who may see it.
`.env` holds non-secret settings and is synced to every deployment host.
`.env.secrets` holds everything sensitive — database passwords and connection
strings, the Telegram bot token, broker keys — and is created by hand on each
machine, never synced. Live trading additionally takes one
`.credentials/<account>.env` file per account, which `trade.sh` hands to
Docker with `--env-file` and never sources as shell code. An account file
holds only that account's broker credentials — copy it from
`.env.credentials.example`, not from `.env.secrets.example`, so the shared
infrastructure passwords are not duplicated into every account.

POSIX shell:

```bash
cp .env.example .env
cp .env.secrets.example .env.secrets && chmod 600 .env.secrets
mkdir -p .credentials
cp .env.credentials.example .credentials/ibkr-main.env
chmod 600 .credentials/ibkr-main.env
```

PowerShell:

```powershell
Copy-Item .env.example .env
Copy-Item .env.secrets.example .env.secrets
New-Item -ItemType Directory -Force .credentials
Copy-Item .env.credentials.example .credentials/ibkr-main.env
```

Windows has no POSIX `chmod`. Replace inherited permissions with your own
account, for each file you just created:

```powershell
icacls .env.secrets /inheritance:r /grant:r "${env:USERNAME}:(R,W)"
icacls .credentials/ibkr-main.env /inheritance:r /grant:r "${env:USERNAME}:(R,W)"
```

Use whatever ACL your organization requires instead, where it specifies one.

Fill in the values, then check the result:

```bash
librae doctor
```

It validates `.env` and `.env.secrets` against the variables librae declares
(`librae/config/env.py`): a misspelled name, a secret placed in the synced
`.env`, half of an API key pair, or a connection string that names the wrong
database role. It prints names, never values, and ignores variables that
belong to other tools sharing the files. Placeholder values are sufficient
for the test suite because external broker and database calls are mocked.

If you installed the package without cloning the repository, scaffold the
minimal template with:

POSIX shell:

```bash
librae init
cp .env.example .env
```

PowerShell:

```powershell
librae init
Copy-Item .env.example .env
```

`librae init` writes only `.env.example`. It does not create a strategy,
Compose files, credentials, or deployment scripts. Fill in `.env` and run
`librae doctor` as above; with a single `.env` and no `.env.secrets` it
treats that file as the whole configuration and skips the split-related
checks.

See [Optional infrastructure](guides/optional-infrastructure.md) before
enabling a database, monitoring, or broker integration.

## Contributing to this repository

See [CONTRIBUTING.md](../CONTRIBUTING.md) for the development setup, checks,
and conventions.
