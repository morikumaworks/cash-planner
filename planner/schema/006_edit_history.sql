CREATE TABLE edit_history (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    saved_at TEXT NOT NULL,
    operation TEXT NOT NULL,
    business_day TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;

-- REPLACE can bypass delete triggers when recursive triggers are off.
CREATE TRIGGER history_no_replace BEFORE INSERT ON edit_history
WHEN EXISTS (SELECT 1 FROM edit_history WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'immutable history');
END;

CREATE TRIGGER history_no_update BEFORE UPDATE ON edit_history
BEGIN
    SELECT RAISE(ABORT, 'immutable history');
END;

CREATE TRIGGER history_no_delete BEFORE DELETE ON edit_history
BEGIN
    SELECT RAISE(ABORT, 'immutable history');
END;

PRAGMA user_version = 6;
