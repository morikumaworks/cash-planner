CREATE TABLE accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    active_from TEXT NOT NULL CHECK (date(active_from, '+0 days') IS active_from AND active_from >= '0001-01-01'),
    active_to TEXT CHECK (date(active_to, '+0 days') IS active_to AND active_to >= active_from),
    floor_yen INTEGER NOT NULL DEFAULT 0,
    planning INTEGER NOT NULL CHECK (planning IN (0, 1)),
    opening_on TEXT CHECK (date(opening_on, '+0 days') IS opening_on
        AND opening_on >= active_from AND (active_to IS NULL OR opening_on <= active_to)),
    opening_yen INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    CHECK ((opening_on IS NULL) = (opening_yen IS NULL))
) STRICT;

CREATE TABLE items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
    active_from TEXT NOT NULL CHECK (date(active_from, '+0 days') IS active_from AND active_from >= '0001-01-01'),
    active_to TEXT CHECK (date(active_to, '+0 days') IS active_to AND active_to >= active_from),
    card_code TEXT CHECK (card_code IS NULL OR kind = 'expense'),
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (id, kind)
) STRICT;

CREATE TABLE flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('income', 'expense', 'transfer')),
    item_id INTEGER,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    to_account_id INTEGER REFERENCES accounts(id) ON DELETE RESTRICT,
    forecast_on TEXT NOT NULL CHECK (date(forecast_on, '+0 days') IS forecast_on AND forecast_on >= '0001-01-01'),
    forecast_yen INTEGER NOT NULL CHECK (forecast_yen >= 0),
    actual_state TEXT NOT NULL DEFAULT 'pending',
    actual_on TEXT CHECK (date(actual_on, '+0 days') IS actual_on AND actual_on >= '0001-01-01'),
    actual_yen INTEGER,
    payday INTEGER NOT NULL DEFAULT 0 CHECK (payday IN (0, 1) AND (payday = 0 OR kind = 'income')),
    visibility TEXT NOT NULL DEFAULT 'visible' CHECK (visibility IN ('visible', 'excluded')),
    origin TEXT NOT NULL DEFAULT 'manual' CHECK (origin IN ('manual', 'proposal')),
    memo TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (item_id, kind) REFERENCES items(id, kind) ON DELETE RESTRICT,
    CHECK (
        (kind = 'transfer' AND item_id IS NULL AND to_account_id IS NOT NULL
            AND to_account_id <> account_id AND forecast_yen > 0)
        OR (kind IN ('income', 'expense') AND item_id IS NOT NULL AND to_account_id IS NULL)
    ),
    CHECK (
        (actual_state = 'pending' AND actual_on IS NULL AND actual_yen IS NULL)
        OR (actual_state = 'confirmed' AND actual_on IS NOT NULL AND actual_yen IS NOT NULL AND actual_yen > 0)
        OR (actual_state = 'none' AND actual_on IS NOT NULL AND actual_yen IS 0)
    ),
    CHECK (visibility = 'visible' OR actual_state = 'pending'),
    CHECK (origin <> 'proposal' OR kind = 'transfer')
) STRICT;

CREATE INDEX flows_forecast ON flows (forecast_on, id);
CREATE INDEX flows_actual ON flows (actual_on, id) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_account_forecast ON flows (account_id, forecast_on);
CREATE INDEX flows_account_actual ON flows (account_id, actual_on) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_destination_forecast ON flows (to_account_id, forecast_on) WHERE to_account_id IS NOT NULL;
CREATE INDEX flows_destination_actual ON flows (to_account_id, actual_on)
    WHERE to_account_id IS NOT NULL AND actual_on IS NOT NULL;

CREATE TABLE balance_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    on_date TEXT NOT NULL CHECK (date(on_date, '+0 days') IS on_date AND on_date >= '0001-01-01'),
    observed_yen INTEGER NOT NULL,
    delta_yen INTEGER NOT NULL,
    discrepancy_ack_yen INTEGER,
    memo TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (account_id, on_date)
) STRICT;

CREATE TABLE transfer_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    to_account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    priority INTEGER NOT NULL CHECK (priority > 0),
    lead_days INTEGER NOT NULL CHECK (lead_days > 0),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    CHECK (from_account_id <> to_account_id),
    UNIQUE (from_account_id, to_account_id),
    UNIQUE (to_account_id, priority)
) STRICT;

CREATE TABLE settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    plan_end_month TEXT NOT NULL CHECK (
        date(plan_end_month || '-01', '+0 days') IS (plan_end_month || '-01')
        AND plan_end_month >= '0001-01'
    ),
    round_unit_yen INTEGER NOT NULL DEFAULT 1000 CHECK (round_unit_yen > 0),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
) STRICT;

PRAGMA user_version = 1;
