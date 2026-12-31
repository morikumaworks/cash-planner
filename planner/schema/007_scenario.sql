-- Without AUTOINCREMENT: sqlite_sequence is part of the check that lets the last plan edit be undone.
CREATE TABLE scenarios (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    name TEXT NOT NULL CHECK (trim(name) <> ''),
    memo TEXT,
    position INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0)
) STRICT;

CREATE TABLE scenario_changes (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    scenario_id INTEGER NOT NULL REFERENCES scenarios (id),
    position INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('amount', 'stop', 'shift', 'add')),
    item_id INTEGER REFERENCES items (id),
    flow_id INTEGER REFERENCES flows (id),
    start_on TEXT NOT NULL CHECK (start_on = date(start_on)),
    end_on TEXT CHECK (end_on = date(end_on) AND end_on >= start_on),
    mode TEXT CHECK (mode IN ('set', 'delta', 'percent', 'days', 'months')),
    value INTEGER,
    name TEXT,
    flow_kind TEXT CHECK (flow_kind IN ('income', 'expense')),
    account_id INTEGER REFERENCES accounts (id),
    amount_yen INTEGER CHECK (amount_yen > 0),
    cadence TEXT CHECK (cadence IN ('once', 'monthly', 'yearly')),
    UNIQUE (scenario_id, position),
    CHECK (CASE kind WHEN 'add'
        THEN name IS NOT NULL AND flow_kind IS NOT NULL AND account_id IS NOT NULL
             AND amount_yen IS NOT NULL AND cadence IS NOT NULL
             AND item_id IS NULL AND flow_id IS NULL AND mode IS NULL AND value IS NULL
        ELSE (item_id IS NULL) <> (flow_id IS NULL)
             AND name IS NULL AND flow_kind IS NULL AND account_id IS NULL
             AND amount_yen IS NULL AND cadence IS NULL
             AND (kind <> 'stop' OR (mode IS NULL AND value IS NULL))
             AND (kind <> 'amount' OR (mode IN ('set', 'delta', 'percent') AND value IS NOT NULL))
             AND (kind <> 'shift' OR (mode IN ('days', 'months') AND value IS NOT NULL))
        END)
) STRICT;

PRAGMA user_version = 7;
