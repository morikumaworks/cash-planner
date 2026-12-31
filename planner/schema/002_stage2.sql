CREATE TABLE recurrences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    start_on TEXT NOT NULL CHECK (date(start_on, '+0 days') IS start_on AND start_on >= '0001-01-01'),
    end_on TEXT CHECK (date(end_on, '+0 days') IS end_on AND end_on >= start_on),
    cadence TEXT NOT NULL CHECK (cadence IN ('monthly', 'yearly')),
    anchor_on TEXT NOT NULL CHECK (date(anchor_on, '+0 days') IS anchor_on AND anchor_on >= '0001-01-01'),
    day_rule TEXT NOT NULL CHECK (day_rule IN ('anchor', 'month_end')),
    weekend TEXT NOT NULL CHECK (weekend IN ('none', 'previous', 'next')),
    amount_yen INTEGER NOT NULL CHECK (amount_yen > 0),
    payday INTEGER NOT NULL DEFAULT 0 CHECK (payday IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
) STRICT;

-- Preserve the AUTOINCREMENT high-water mark, including previously deleted IDs.
ALTER TABLE flows RENAME TO flows_v1;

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
    CHECK (origin <> 'proposal' OR kind = 'transfer'),
    CHECK ((schedule_id IS NULL) = (occurrence_key IS NULL)),
    CHECK ((origin = 'recurring') = (schedule_id IS NOT NULL)),
    CHECK (schedule_id IS NULL OR kind <> 'transfer'),
    CHECK (visibility <> 'retired' OR (origin = 'recurring' AND forecast_edited = 0)),
    UNIQUE (schedule_id, occurrence_key)
) STRICT;

INSERT INTO flows
    (id, kind, item_id, account_id, to_account_id, forecast_on, forecast_yen,
     actual_state, actual_on, actual_yen, payday, visibility, origin, memo, version)
SELECT id, kind, item_id, account_id, to_account_id, forecast_on, forecast_yen,
     actual_state, actual_on, actual_yen, payday, visibility, origin, memo, version
FROM flows_v1;

DELETE FROM sqlite_sequence WHERE name = 'flows';
INSERT INTO sqlite_sequence (name, seq)
SELECT 'flows', seq FROM sqlite_sequence WHERE name = 'flows_v1';
DROP TABLE flows_v1;

CREATE INDEX flows_forecast ON flows (forecast_on, id);
CREATE INDEX flows_actual ON flows (actual_on, id) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_account_forecast ON flows (account_id, forecast_on);
CREATE INDEX flows_account_actual ON flows (account_id, actual_on) WHERE actual_on IS NOT NULL;
CREATE INDEX flows_destination_forecast ON flows (to_account_id, forecast_on) WHERE to_account_id IS NOT NULL;
CREATE INDEX flows_destination_actual ON flows (to_account_id, actual_on)
    WHERE to_account_id IS NOT NULL AND actual_on IS NOT NULL;

CREATE TABLE last_edit (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    operation TEXT NOT NULL,
    after_revision INTEGER NOT NULL CHECK (after_revision > 0),
    before_payload TEXT NOT NULL
) STRICT;

CREATE TABLE operation_receipts (
    request_key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    result_ref TEXT NOT NULL,
    committed_revision INTEGER NOT NULL CHECK (committed_revision > 0)
) STRICT;

PRAGMA user_version = 2;
