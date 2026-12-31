ALTER TABLE accounts ADD COLUMN position INTEGER;
UPDATE accounts SET position = id;

-- Rebuild before creating billing references, preserving row IDs and their high-water mark.
ALTER TABLE flows RENAME TO flows_v2;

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
    visibility TEXT NOT NULL DEFAULT 'visible' CHECK (visibility IN ('visible', 'excluded', 'retired')),
    origin TEXT NOT NULL DEFAULT 'manual' CHECK (origin IN ('manual', 'recurring', 'proposal')),
    schedule_id INTEGER REFERENCES recurrences(id) ON DELETE RESTRICT,
    occurrence_key TEXT CHECK (occurrence_key >= '0001' AND (
        (length(occurrence_key) = 4 AND date(occurrence_key || '-01-01', '+0 days')
            IS (occurrence_key || '-01-01'))
        OR (length(occurrence_key) = 7 AND date(occurrence_key || '-01', '+0 days')
            IS (occurrence_key || '-01'))
    )),
    forecast_edited INTEGER NOT NULL DEFAULT 0 CHECK (forecast_edited IN (0, 1)),
    memo TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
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
    CHECK (origin <> 'proposal' OR kind = 'transfer'),
    CHECK ((schedule_id IS NULL) = (occurrence_key IS NULL)),
    CHECK ((origin = 'recurring') = (schedule_id IS NOT NULL)),
    CHECK (schedule_id IS NULL OR kind <> 'transfer'),
    CHECK (visibility <> 'retired' OR (origin = 'recurring' AND forecast_edited = 0)),
    UNIQUE (schedule_id, occurrence_key)
) STRICT;

INSERT INTO flows SELECT * FROM flows_v2;
DELETE FROM sqlite_sequence WHERE name = 'flows';
INSERT INTO sqlite_sequence (name, seq)
SELECT 'flows', seq FROM sqlite_sequence WHERE name = 'flows_v2';
DROP TABLE flows_v2;

CREATE INDEX flows_forecast ON flows (forecast_on, id);
CREATE INDEX flows_actual ON flows (actual_on, id) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_account_forecast ON flows (account_id, forecast_on);
CREATE INDEX flows_account_actual ON flows (account_id, actual_on) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_destination_forecast ON flows (to_account_id, forecast_on) WHERE to_account_id IS NOT NULL;
CREATE INDEX flows_destination_actual ON flows (to_account_id, actual_on)
    WHERE to_account_id IS NOT NULL AND actual_on IS NOT NULL;

CREATE TABLE subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    purpose TEXT NOT NULL,
    amount_yen INTEGER NOT NULL CHECK (amount_yen > 0),
    renewal_anchor TEXT NOT NULL CHECK (date(renewal_anchor, '+0 days') IS renewal_anchor
        AND renewal_anchor >= '0001-01-01'),
    cadence TEXT NOT NULL CHECK (cadence IN ('monthly', 'yearly')),
    usage_frequency TEXT NOT NULL,
    card_item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    active_from TEXT NOT NULL CHECK (date(active_from, '+0 days') IS active_from
        AND active_from >= '0001-01-01'),
    active_to TEXT CHECK (date(active_to, '+0 days') IS active_to AND active_to >= active_from),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
) STRICT;

CREATE TABLE subscription_billing (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE RESTRICT,
    renewal_on TEXT NOT NULL CHECK (date(renewal_on, '+0 days') IS renewal_on
        AND renewal_on >= '0001-01-01'),
    flow_id INTEGER NOT NULL REFERENCES flows(id) ON DELETE RESTRICT,
    amount_yen INTEGER NOT NULL CHECK (amount_yen > 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    UNIQUE (subscription_id, renewal_on)
) STRICT;

CREATE INDEX subscription_billing_flow ON subscription_billing (flow_id);

PRAGMA user_version = 3;
