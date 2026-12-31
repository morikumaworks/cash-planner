-- What a rule pays in which month: '' is the same amount every time, 'each' only says the day and pays nothing.
-- The values are checked by planner/db.py, so that a later version can add some without another table.
ALTER TABLE recurrences ADD COLUMN months TEXT NOT NULL DEFAULT '';

PRAGMA user_version = 8;
