-- TimescaleDB schema for an empty database or an already-current database.
-- This file never upgrades an older schema; migrating one is the deployment's job.
-- See docs/plans/enhance_db_schema.md for schema evolution history
\set ON_ERROR_STOP on
BEGIN;

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- Engine hypertables use 365-day chunks: a backtest writes years of history at once, and
-- with 7-day chunks a small database holds hundreds of chunks that every query plans over.
-- create_hypertable leaves an existing table's chunks as they are.

-- Refuse to stamp an unversioned existing database as current.
-- Every existence check here looks in current_schema() only, the schema that the
-- unqualified CREATEs below write to and the one librae.db.schema checks.
DO $$
DECLARE
    target text := quote_ident(current_schema());
BEGIN
    IF to_regclass(target || '.backtest_runs') IS NOT NULL
       AND to_regclass(target || '.librae_schema_revision') IS NULL THEN
        RAISE EXCEPTION
            'unversioned Librae schema; its deployment must migrate it before this bootstrap runs';
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS librae_schema_revision (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO librae_schema_revision (singleton, revision)
VALUES (TRUE, 18)
ON CONFLICT (singleton) DO NOTHING;
DO $$
BEGIN
    IF (SELECT revision FROM librae_schema_revision WHERE singleton = TRUE) <> 18 THEN
        RAISE EXCEPTION 'database schema revision does not match bootstrap revision 18';
    END IF;
END
$$;

-- Managed roles: quant_app writes runtime data; console_reader only reads it.
-- The connecting quant role remains reserved for migrations and administration.
\getenv quant_app_password POSTGRES_APP_PASSWORD
\getenv console_reader_password POSTGRES_CONSOLE_PASSWORD

SELECT 'CREATE ROLE quant_app'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'quant_app')
\gexec
ALTER ROLE quant_app WITH
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'quant_app_password';

SELECT 'CREATE ROLE console_reader'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'console_reader')
\gexec
ALTER ROLE console_reader WITH
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'console_reader_password';

-- Grants follow current_schema(), where the tables below are created.
DO $$
DECLARE
    target text := quote_ident(current_schema());
BEGIN
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %s FROM quant_app, console_reader', target);
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA %s FROM quant_app, console_reader', target
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA %s FROM quant_app, console_reader',
        target
    );
    EXECUTE format('GRANT USAGE ON SCHEMA %s TO quant_app, console_reader', target);
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %s TO quant_app', target
    );
    EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %s TO quant_app', target);
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %s TO console_reader', target);
    EXECUTE format(
        'REVOKE INSERT, UPDATE, DELETE ON %s.librae_schema_revision FROM quant_app, console_reader',
        target
    );

    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE quant IN SCHEMA %s '
        'REVOKE ALL PRIVILEGES ON TABLES FROM quant_app, console_reader',
        target
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE quant IN SCHEMA %s '
        'REVOKE ALL PRIVILEGES ON SEQUENCES FROM quant_app, console_reader',
        target
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE quant IN SCHEMA %s '
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO quant_app',
        target
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE quant IN SCHEMA %s '
        'GRANT USAGE, SELECT ON SEQUENCES TO quant_app',
        target
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE quant IN SCHEMA %s '
        'GRANT SELECT ON TABLES TO console_reader',
        target
    );
END
$$;

-- ============================================================
-- backtest_runs — Run 中樞 (1 row / run)
-- ============================================================
CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id          TEXT PRIMARY KEY,
    strategy_name   TEXT NOT NULL,
    symbols         JSONB NOT NULL,
    timeframe       TEXT NOT NULL,
    data_source     TEXT,
    data_source_by_symbol JSONB NOT NULL DEFAULT '{}'::jsonb,
    primary_subscriptions JSONB NOT NULL,
    session_mode    TEXT NOT NULL DEFAULT 'extended',
    started_at      TIMESTAMPTZ,
    ended_at        TIMESTAMPTZ,
    run_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mode            TEXT DEFAULT 'backtest',
    poll_seconds    INTEGER,
    last_heartbeat_at TIMESTAMPTZ,
    -- When a sim/live process last ended on purpose (a stop request, not a crash);
    -- a heartbeat after it means the run started again. Never set for a backtest.
    stopped_at      TIMESTAMPTZ,
    params          JSONB,
    execution_policy JSONB,
    risk_policy     JSONB,
    config_hash     VARCHAR(32),
    backtest_revision TEXT,
    backtest_cache_key VARCHAR(32),
    execution_identity JSONB,
    -- The strategy's free-text description for readers; not part of config_hash.
    description     TEXT,
    -- The strategy version: a hash of code_revision (the image ID) and
    -- version_settings (the run's settings without its environment).
    -- strategy_version and code_revision are set together; a run without a
    -- code revision is unversioned. version_settings may be set either way.
    strategy_version VARCHAR(32),
    version_settings JSONB,
    code_revision   TEXT,
    -- Trading sessions the data source had no bars for inside the run's window,
    -- as [{"symbol": ..., "date": "YYYY-MM-DD"}]: a position held across one has its
    -- P&L land on the next bar. NULL where the run did not record them.
    data_gaps       JSONB,
    CONSTRAINT chk_mode CHECK (mode IN ('backtest', 'sim', 'live')),
    CONSTRAINT chk_run_data_sources_object
        CHECK (jsonb_typeof(data_source_by_symbol) = 'object'),
    CONSTRAINT chk_primary_subscriptions_array
        CHECK (
            jsonb_typeof(primary_subscriptions) = 'array'
            AND (
                jsonb_array_length(primary_subscriptions) = 0
                OR jsonb_array_length(primary_subscriptions) = jsonb_array_length(symbols)
            )
        ),
    CONSTRAINT chk_session_mode CHECK (session_mode IN ('regular', 'extended', 'overnight')),
    CONSTRAINT chk_execution_identity_object
        CHECK (execution_identity IS NULL OR jsonb_typeof(execution_identity) = 'object'),
    CONSTRAINT chk_version_settings_object
        CHECK (version_settings IS NULL OR jsonb_typeof(version_settings) = 'object'),
    CONSTRAINT chk_strategy_version_code_revision
        CHECK ((strategy_version IS NULL) = (code_revision IS NULL)),
    CONSTRAINT chk_data_gaps_array
        CHECK (data_gaps IS NULL OR jsonb_typeof(data_gaps) = 'array')
);
CREATE INDEX IF NOT EXISTS idx_backtest_runs_config_hash
    ON backtest_runs(config_hash) WHERE config_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_backtest_runs_cache_key
    ON backtest_runs(backtest_cache_key) WHERE backtest_cache_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_backtest_runs_strategy_version
    ON backtest_runs(strategy_name, strategy_version);

-- ============================================================
-- execution_runtime_state -- atomic sim/live restart checkpoint
-- ============================================================
CREATE TABLE IF NOT EXISTS execution_runtime_state (
    state_key       TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    config_hash     VARCHAR(32) NOT NULL,
    mode            TEXT NOT NULL,
    state           JSONB NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_runtime_mode CHECK (mode IN ('sim', 'live'))
);
CREATE INDEX IF NOT EXISTS idx_execution_runtime_run_id
    ON execution_runtime_state(run_id);

-- Completed orders remain here for audit/idempotency while only unfinished
-- orders stay in the compact runtime checkpoint.
CREATE TABLE IF NOT EXISTS broker_orders (
    state_key       TEXT NOT NULL REFERENCES execution_runtime_state(state_key) ON DELETE CASCADE,
    client_order_id TEXT NOT NULL,
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    broker_order_id TEXT,
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,
    status          TEXT NOT NULL,
    placement_attempted BOOLEAN NOT NULL DEFAULT FALSE,
    placement_attempted_at TIMESTAMPTZ,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    requested_quantity DOUBLE PRECISION NOT NULL,
    filled_quantity DOUBLE PRECISION NOT NULL DEFAULT 0,
    filled_notional DOUBLE PRECISION NOT NULL DEFAULT 0,
    commission      DOUBLE PRECISION NOT NULL DEFAULT 0,
    slippage        DOUBLE PRECISION NOT NULL DEFAULT 0,
    tax             DOUBLE PRECISION NOT NULL DEFAULT 0,
    submitted_at    TIMESTAMPTZ NOT NULL,
    executed_at     TIMESTAMPTZ,
    request         JSONB NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    error           TEXT,
    PRIMARY KEY (state_key, client_order_id),
    CONSTRAINT chk_broker_order_side CHECK (side IN ('buy', 'sell')),
    CONSTRAINT chk_broker_order_status CHECK (
        status IN (
            'submitted', 'accepted', 'partial', 'cancel_pending',
            'filled', 'cancelled', 'rejected'
        )
    )
);
CREATE INDEX IF NOT EXISTS idx_broker_orders_active
    ON broker_orders(state_key, status, updated_at DESC);

-- ============================================================
-- equity_curve — 每 bar 淨值 (hypertable, FK CASCADE)
-- ============================================================
CREATE TABLE IF NOT EXISTS equity_curve (
    ts                  TIMESTAMPTZ NOT NULL,
    run_id              TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    account_id          TEXT NOT NULL,
    currency            TEXT NOT NULL,
    equity              DOUBLE PRECISION,
    drawdown            DOUBLE PRECISION,
    period_return       DOUBLE PRECISION,
    gross_exposure      DOUBLE PRECISION,
    net_exposure        DOUBLE PRECISION,
    concentration       DOUBLE PRECISION,
    turnover            DOUBLE PRECISION,
    exposed             BOOLEAN,
    strategy_name       TEXT NOT NULL
);
SELECT create_hypertable('equity_curve', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS idx_equity_curve_run_id ON equity_curve(run_id, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_equity_curve_unique
    ON equity_curve(run_id, account_id, ts);

-- ============================================================
-- position_events — 部位生命週期事件 (hypertable, 獨立)
-- ============================================================
-- event_type: open/add = entry side, reduce/close = exit side.
-- realized_pnl/net_return/entry_at/periods_held are populated on reduce/close
-- only (computed against the weighted-average entry_price), not on open/add.
-- entry_price = running weighted-average entry basis, not this row's fill
-- price; remaining_quantity = position size AFTER this event (not the
-- fill_quantity of this event).
CREATE TABLE IF NOT EXISTS position_events (
    event_id        TEXT NOT NULL,
    run_id          TEXT,
    strategy_name   TEXT NOT NULL,
    mode            TEXT NOT NULL,
    timeframe       TEXT NOT NULL,
    ts              TIMESTAMPTZ NOT NULL,
    account_id      TEXT NOT NULL,
    currency        TEXT NOT NULL,
    symbol          TEXT,
    side            TEXT,
    event_type      TEXT,
    fill_quantity   DOUBLE PRECISION,
    price           DOUBLE PRECISION,
    entry_price     DOUBLE PRECISION,
    remaining_quantity DOUBLE PRECISION,
    notional        DOUBLE PRECISION,
    commission      DOUBLE PRECISION NOT NULL DEFAULT 0,
    slippage        DOUBLE PRECISION NOT NULL DEFAULT 0,
    tax             DOUBLE PRECISION NOT NULL DEFAULT 0,
    entry_commission DOUBLE PRECISION,
    entry_slippage  DOUBLE PRECISION,
    entry_tax       DOUBLE PRECISION,
    realized_pnl    DOUBLE PRECISION,
    net_return      DOUBLE PRECISION,
    entry_at        TIMESTAMPTZ,
    periods_held       INTEGER,
    reason          TEXT,
    group_id        TEXT,
    time_in_force   TEXT,
    -- Initial margin of the position left after this fill, at the fill's
    -- price under the margin terms in force then (a spot long: its value);
    -- leverage is that position's notional over it. 0 and NULL once closed.
    initial_margin  DOUBLE PRECISION,
    leverage        DOUBLE PRECISION,
    -- What this fill moved in the account's wallet balance, net of this row's
    -- commission+slippage+tax (the total after them, not a second copy).
    -- Spot: buying pays the notional, selling or selling short receives it.
    -- Contracts: only the costs, plus the gross PnL a reduce or close
    -- realizes; margin is a requirement on equity, never moved through cash.
    cash_flow       DOUBLE PRECISION,
    -- The dated contract this fill traded, <product><YYYYMM> such as TX202701;
    -- NULL for a symbol the engine does not roll.
    contract        TEXT,
    CONSTRAINT chk_event_side CHECK (side IN ('long', 'short')),
    CONSTRAINT chk_event_type CHECK (event_type IN ('open', 'add', 'reduce', 'close')),
    CONSTRAINT chk_event_mode CHECK (mode IN ('backtest', 'sim', 'live')),
    CONSTRAINT chk_event_time_in_force CHECK (time_in_force IN ('day', 'gtc', 'ioc', 'fok'))
);
SELECT create_hypertable('position_events', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_position_events_pk ON position_events(event_id, ts);
CREATE INDEX IF NOT EXISTS idx_position_events_run_id ON position_events(run_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_position_events_strategy ON position_events(strategy_name, mode, symbol, ts DESC);

-- Timestamped position-financing cash flows applied by research runtimes:
-- perpetual funding settlements and interest on a short's borrowed asset.
CREATE TABLE IF NOT EXISTS financing_cash_flows (
    ts              TIMESTAMPTZ NOT NULL,
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    account_id      TEXT NOT NULL,
    currency        TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    kind            TEXT NOT NULL,
    side            TEXT NOT NULL,
    quantity        DOUBLE PRECISION NOT NULL,
    mark_price      DOUBLE PRECISION NOT NULL,
    multiplier      DOUBLE PRECISION NOT NULL,
    rate            DOUBLE PRECISION NOT NULL,
    cash_flow       DOUBLE PRECISION NOT NULL,
    group_id        TEXT,
    entry_at        TIMESTAMPTZ NOT NULL,
    CONSTRAINT chk_financing_kind CHECK (kind IN ('funding', 'borrow')),
    CONSTRAINT chk_financing_side CHECK (side IN ('long', 'short')),
    CONSTRAINT chk_financing_quantity CHECK (quantity > 0),
    CONSTRAINT chk_financing_mark_price CHECK (mark_price > 0),
    CONSTRAINT chk_financing_multiplier CHECK (multiplier > 0)
);
SELECT create_hypertable('financing_cash_flows', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
-- kind belongs in the key: a funding settlement and a borrow accrual land on
-- the same symbol at the same ts and must not overwrite each other.
CREATE UNIQUE INDEX IF NOT EXISTS idx_financing_cash_flows_unique
    ON financing_cash_flows(run_id, account_id, symbol, kind, ts);
CREATE INDEX IF NOT EXISTS idx_financing_cash_flows_run_id
    ON financing_cash_flows(run_id, account_id, ts DESC);

-- ============================================================
-- runtime_events — operational audit trail (restarts, skipped decisions,
-- halts, halt resets, group failures, simulated margin calls), not a fill. event_type is
-- deliberately small; extend it only when a new call site actually needs to
-- report one.
-- ============================================================
CREATE TABLE IF NOT EXISTS runtime_events (
    ts              TIMESTAMPTZ NOT NULL,
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    event_type      TEXT NOT NULL,
    symbol          TEXT,
    detail          JSONB,
    CONSTRAINT chk_runtime_event_type
        CHECK (event_type IN (
            'state_recovered', 'decision_skipped', 'halted', 'halt_reset', 'group_failed',
            'margin_call'
        ))
);
SELECT create_hypertable('runtime_events', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
-- COALESCE(symbol, '') so multiple NULL-symbol events (state_recovered,
-- batch-level rebalance skips) still dedupe on retry — plain NULL columns
-- never collide with each other under a standard unique index.
CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_events_unique
    ON runtime_events(run_id, ts, event_type, COALESCE(symbol, ''));
CREATE INDEX IF NOT EXISTS idx_runtime_events_run_id ON runtime_events(run_id, ts DESC);

-- ============================================================
-- strategy_performance — 帳戶 KPI (1 row / account / run, FK CASCADE)
-- ============================================================
CREATE TABLE IF NOT EXISTS strategy_performance (
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    account_id      TEXT NOT NULL,
    currency        TEXT NOT NULL,
    initial_cash    DOUBLE PRECISION NOT NULL,
    final_equity    DOUBLE PRECISION NOT NULL,
    net_pnl         DOUBLE PRECISION NOT NULL,
    total_return    DOUBLE PRECISION,
    mean_period_return DOUBLE PRECISION,
    period_volatility DOUBLE PRECISION,
    period_downside_deviation DOUBLE PRECISION,
    period_sharpe   DOUBLE PRECISION,
    period_sortino  DOUBLE PRECISION,
    positive_period_rate DOUBLE PRECISION,
    max_drawdown    DOUBLE PRECISION,
    win_rate        DOUBLE PRECISION,
    profit_factor   DOUBLE PRECISION,
    payoff_ratio    DOUBLE PRECISION,
    trades          INTEGER,
    avg_trade_return DOUBLE PRECISION,
    exposure_ratio  DOUBLE PRECISION,
    total_turnover  DOUBLE PRECISION,
    average_gross_exposure DOUBLE PRECISION,
    max_gross_exposure DOUBLE PRECISION,
    max_abs_net_exposure DOUBLE PRECISION,
    max_concentration DOUBLE PRECISION,
    total_commission DOUBLE PRECISION DEFAULT 0,
    total_slippage  DOUBLE PRECISION DEFAULT 0,
    total_tax       DOUBLE PRECISION DEFAULT 0,
    -- Equity reached zero or below: total_return and max_drawdown come from the
    -- raw curve and can pass -1; the period statistics stop before it.
    bankrupt        BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (run_id, account_id)
);

-- ============================================================
-- instrument_type — one definition for every table that stores it.
-- Adding a new instrument type (e.g. options) is a single edit here;
-- keep librae/config/symbols.py's ALLOWED_INSTRUMENT_TYPES in step.
-- ============================================================
-- CREATE DOMAIN has no IF NOT EXISTS; the DO block keeps re-runs idempotent
-- (with ON_ERROR_STOP a bare duplicate aborts everything after this line).
DO $$ BEGIN
    CREATE DOMAIN instrument_type_t AS TEXT
        CONSTRAINT chk_instrument_type
        CHECK (VALUE IN ('spot', 'contract_perpetual', 'contract_monthly', 'contract_quarterly'));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- ============================================================
-- run_bars — the bars one run saw (hypertable, FK CASCADE)
-- ============================================================
-- Run evidence, not a market-data store: collected market data is the
-- caller's. symbol is the run's own code for the instrument; the other
-- identity columns name the series it stood for in this run.
-- One row per bar version, a version being available_at plus the bar's
-- values. A correction is stored beside the version it corrects, so what a
-- decision saw is never overwritten; a repeat of a stored version is ignored
-- and keeps the time it was first received. Which bars are stored is in
-- docs/architecture/data-ownership.md ("Data acquisition and ownership boundary").
-- observed_at is when a sim/live engine received the version; NULL for bars a
-- backtest stored, which it replayed rather than observed.
CREATE TABLE IF NOT EXISTS run_bars (
    ts              TIMESTAMPTZ NOT NULL,
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    symbol          TEXT NOT NULL,
    timeframe       TEXT NOT NULL,
    calendar_id     TEXT NOT NULL,
    session_mode    TEXT NOT NULL,
    data_source     TEXT NOT NULL,
    instrument_type instrument_type_t NOT NULL,
    available_at    TIMESTAMPTZ NOT NULL,
    observed_at     TIMESTAMPTZ,
    open            DOUBLE PRECISION NOT NULL,
    high            DOUBLE PRECISION NOT NULL,
    low             DOUBLE PRECISION NOT NULL,
    close           DOUBLE PRECISION NOT NULL,
    volume          DOUBLE PRECISION,
    CONSTRAINT chk_run_bars_session_mode CHECK (session_mode IN ('regular', 'extended', 'overnight')),
    CONSTRAINT chk_run_bars_available_at CHECK (available_at >= ts)
);
SELECT create_hypertable('run_bars', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
-- A run maps each symbol to exactly one subscription (primary_subscriptions),
-- so the symbol stands for the whole identity within the run. The values are
-- in the key because a source can revise a closed bar without moving its
-- available_at, which the calendar derives; a restarted run reads the revised
-- values, and keying on available_at alone would keep only the old ones.
-- volume is NULL where the source reports none; NULLS NOT DISTINCT makes a
-- repeat of such a version a conflict like any other.
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_bars_unique
    ON run_bars (run_id, symbol, ts, available_at, open, high, low, close, volume)
    NULLS NOT DISTINCT;

-- ============================================================
-- signal_events — 訊號品質監控 (hypertable, 獨立)
-- ============================================================
CREATE TABLE IF NOT EXISTS signal_events (
    ts              TIMESTAMPTZ NOT NULL,
    run_id          TEXT,
    strategy_name   TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    mode            TEXT NOT NULL,
    timeframe       TEXT NOT NULL,
    signal_value    DOUBLE PRECISION NOT NULL,
    price           DOUBLE PRECISION,
    -- entry and exit: a strategy's, and the sign of the value is the side of the
    -- position. buy, sell and value: a signal saved on its own; a value says
    -- neither whether to buy nor to sell, and can be zero or below.
    signal_type     TEXT NOT NULL DEFAULT 'entry',
    -- The values the strategy decided this signal from, as it gave them: a
    -- handful of scalars, not windows. NULL when it gave none.
    inputs          JSONB,
    CONSTRAINT chk_signal_mode CHECK (mode IN ('backtest', 'sim', 'live')),
    CONSTRAINT chk_signal_type
        CHECK (signal_type IN ('entry', 'exit', 'buy', 'sell', 'value'))
);
SELECT create_hypertable('signal_events', 'ts', chunk_time_interval => INTERVAL '365 days', if_not_exists => TRUE);
-- run_id is part of the dedup key so re-writing one run's signals (e.g. a
-- parameter-sweep re-run) can never collide with / silently overwrite
-- another run's rows for the same (ts, strategy_name, symbol, ...).
CREATE UNIQUE INDEX IF NOT EXISTS idx_signal_events_unique
    ON signal_events (ts, run_id, strategy_name, symbol, mode, timeframe, signal_type);
CREATE INDEX IF NOT EXISTS idx_signal_events_run_id ON signal_events(run_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_signal_events_lookup
    ON signal_events (strategy_name, symbol, mode, ts DESC);

-- ============================================================
-- signal_effects — what price did after a backtest's signals and after all of
-- its bars, 1 row / signals / number of bars later (FK CASCADE)
-- ============================================================
-- Figures librae/core/signal_effect.py works out once a backtest is stored,
-- from the bars and signals it stored: reading every bar again takes too long
-- for a page. No row means they were not worked out, never that there is
-- nothing to tell. A price move is a fraction of the start price.
CREATE TABLE IF NOT EXISTS signal_effects (
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    symbol          TEXT NOT NULL,
    signal_type     TEXT NOT NULL,
    -- The sign of the signals a row is about, 0 for all of them.
    side            SMALLINT NOT NULL,
    bars_after      INTEGER NOT NULL,
    -- The signals' windows. NULL where there are none to average.
    count           INTEGER NOT NULL,
    change          DOUBLE PRECISION,
    rises           DOUBLE PRECISION,
    mfe             DOUBLE PRECISION,
    mae             DOUBLE PRECISION,
    edge            DOUBLE PRECISION,
    -- Half the 95% interval of the signals' figure less every bar's, or of the
    -- figure itself where every bar has a signal; NULL where too few are apart
    -- from each other to say.
    change_error    DOUBLE PRECISION,
    rises_error     DOUBLE PRECISION,
    edge_error      DOUBLE PRECISION,
    effective       DOUBLE PRECISION NOT NULL,
    -- The windows of every bar, with a signal or without.
    all_count       INTEGER NOT NULL,
    all_change      DOUBLE PRECISION,
    all_rises       DOUBLE PRECISION,
    all_mfe         DOUBLE PRECISION,
    all_mae         DOUBLE PRECISION,
    all_edge        DOUBLE PRECISION,
    PRIMARY KEY (run_id, symbol, signal_type, side, bars_after),
    CONSTRAINT chk_signal_effect_type
        CHECK (signal_type IN ('entry', 'exit', 'buy', 'sell', 'value')),
    CONSTRAINT chk_signal_effect_side CHECK (side IN (-1, 0, 1)),
    CONSTRAINT chk_signal_effect_bars_after CHECK (bars_after >= 1)
);

-- signal_effect_details — more of some rows of signal_effects: how the changes
-- spread and how the signals did over time. Arrays, as each is read whole.
CREATE TABLE IF NOT EXISTS signal_effect_details (
    run_id          TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    signal_type     TEXT NOT NULL,
    side            SMALLINT NOT NULL,
    bars_after      INTEGER NOT NULL,
    -- The measured signals', NULL without one; and how many are not measured,
    -- for a contract change in the window or too few bars after it.
    first_signal_at TIMESTAMPTZ,
    last_signal_at  TIMESTAMPTZ,
    crosses         INTEGER NOT NULL,
    ended           INTEGER NOT NULL,
    median          DOUBLE PRECISION,
    all_median      DOUBLE PRECISION,
    middle          DOUBLE PRECISION,
    -- An entry per range of the change: its ends, the share of the signals and
    -- of all bars in it, and whether it also holds what lies beyond it.
    range_low       DOUBLE PRECISION[] NOT NULL,
    range_high      DOUBLE PRECISION[] NOT NULL,
    range_signals   DOUBLE PRECISION[] NOT NULL,
    range_usual     DOUBLE PRECISION[] NOT NULL,
    range_beyond    BOOLEAN[] NOT NULL,
    -- An entry per quarter of an hour with a signal: what to add up for any
    -- stretch of time, without the early signals, that came too soon to be
    -- compared. Its first signal is on the bar at that place in the run, and
    -- each bit of places is a bar from there on, set where it has a signal.
    early           INTEGER NOT NULL,
    quarter_starts  TIMESTAMPTZ[] NOT NULL,
    quarter_count   INTEGER[] NOT NULL,
    quarter_total   DOUBLE PRECISION[] NOT NULL,
    quarter_squares DOUBLE PRECISION[] NOT NULL,
    quarter_bar     INTEGER[] NOT NULL,
    quarter_places  BIGINT[] NOT NULL,
    PRIMARY KEY (run_id, symbol, signal_type, side, bars_after),
    CONSTRAINT fk_signal_effect_details
        FOREIGN KEY (run_id, symbol, signal_type, side, bars_after)
        REFERENCES signal_effects ON DELETE CASCADE
);

-- ============================================================
-- signal_strength — whether a backtest's stronger signals were followed by
-- larger price changes or a wider price range, 1 row / signals / number of
-- bars later (FK CASCADE)
-- ============================================================
-- Figures librae/core/signal_strength.py works out with those of
-- signal_effects, for signals whose stored values are not all of one size. No
-- row means there is no strength, or that it was not worked out. The strength
-- is the size of the stored value without its sign, but for the type value,
-- which is taken as it is. An error is half a 95% interval; NULL, or NaN in an
-- array, where a figure is not known.
CREATE TABLE IF NOT EXISTS signal_strength (
    run_id          TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
    symbol          TEXT NOT NULL,
    signal_type     TEXT NOT NULL,
    -- As in signal_effects.
    side            SMALLINT NOT NULL,
    bars_after      INTEGER NOT NULL,
    -- The signals measured.
    count           INTEGER NOT NULL,
    first_signal_at TIMESTAMPTZ,
    last_signal_at  TIMESTAMPTZ,
    effective       DOUBLE PRECISION NOT NULL,
    -- One standard deviation of the strength, and the change that goes with it.
    spread          DOUBLE PRECISION,
    slope           DOUBLE PRECISION,
    slope_error     DOUBLE PRECISION,
    -- Out-of-sample R², and how it added up by some of the signals' times.
    r2              DOUBLE PRECISION,
    r2_error        DOUBLE PRECISION,
    gained_at       TIMESTAMPTZ[] NOT NULL,
    gained          DOUBLE PRECISION[] NOT NULL,
    -- The average change after every bar, with a signal or without, and how far
    -- the highest price was above the lowest by then. Every column of the range
    -- is NULL but for the type value.
    usual           DOUBLE PRECISION,
    usual_range     DOUBLE PRECISION,
    -- An entry per group of signals from the weakest up: the highest strength
    -- in it, but for the last, its average change, and the error of the
    -- difference from every bar's, then the same of the range. The errors of the
    -- ends are of the last less the first.
    level_up_to       DOUBLE PRECISION[] NOT NULL,
    level_change      DOUBLE PRECISION[] NOT NULL,
    level_error       DOUBLE PRECISION[] NOT NULL,
    level_range       DOUBLE PRECISION[],
    level_range_error DOUBLE PRECISION[],
    ends_error        DOUBLE PRECISION,
    ends_range_error  DOUBLE PRECISION,
    PRIMARY KEY (run_id, symbol, signal_type, side, bars_after),
    CONSTRAINT chk_signal_strength_type
        CHECK (signal_type IN ('entry', 'buy', 'sell', 'value')),
    CONSTRAINT chk_signal_strength_side CHECK (side IN (-1, 0, 1)),
    CONSTRAINT chk_signal_strength_bars_after CHECK (bars_after >= 1)
);

DO $$
DECLARE
    target text := quote_ident(current_schema());
BEGIN
    IF to_regclass(target || '.backtest_runs') IS NULL
       OR to_regclass(target || '.execution_runtime_state') IS NULL
       OR to_regclass(target || '.broker_orders') IS NULL
       OR to_regclass(target || '.position_events') IS NULL
       OR to_regclass(target || '.runtime_events') IS NULL
       OR to_regclass(target || '.run_bars') IS NULL
       OR to_regclass(target || '.signal_effects') IS NULL
       OR to_regclass(target || '.signal_effect_details') IS NULL
       OR to_regclass(target || '.signal_strength') IS NULL
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'backtest_runs'
             AND column_name = 'execution_identity'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'backtest_runs'
             AND column_name = 'description'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'backtest_runs'
             AND column_name = 'stopped_at'
       )
       OR (
           SELECT count(*)
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'backtest_runs'
             AND column_name IN ('strategy_version', 'version_settings', 'code_revision')
       ) <> 3
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'backtest_runs'
             AND column_name = 'data_gaps'
       )
       OR (
           SELECT count(*)
           FROM pg_constraint
           WHERE conrelid = to_regclass(target || '.backtest_runs')
             AND conname IN ('chk_version_settings_object', 'chk_strategy_version_code_revision')
       ) <> 2
       OR NOT EXISTS (
           SELECT 1
           FROM pg_constraint
           WHERE conrelid = to_regclass(target || '.backtest_runs')
             AND conname = 'chk_data_gaps_array'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'signal_events'
             AND column_name = 'inputs'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'strategy_performance'
             AND column_name = 'bankrupt'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'position_events'
             AND column_name = 'initial_margin'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'position_events'
             AND column_name = 'contract'
       )
       OR EXISTS (
           SELECT 1
           FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = 'position_events'
             AND column_name IN ('margin_locked', 'liquidation_price', 'margin_roi', 'margin_mode')
       )
       OR NOT EXISTS (
           SELECT 1
           FROM pg_constraint
           WHERE conrelid = to_regclass(target || '.runtime_events')
             AND conname = 'chk_runtime_event_type'
             AND pg_get_constraintdef(oid) LIKE '%margin_call%'
       )
       OR NOT EXISTS (
           SELECT 1
           FROM pg_index
           WHERE indexrelid = to_regclass(target || '.idx_run_bars_unique')
             AND indnullsnotdistinct
       ) THEN
        RAISE EXCEPTION 'bootstrap did not produce the complete Librae schema revision 18';
    END IF;
END
$$;

COMMIT;
