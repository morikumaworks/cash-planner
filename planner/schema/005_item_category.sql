ALTER TABLE items ADD COLUMN category TEXT NOT NULL DEFAULT 'other'
    CHECK (category IN ('extra', 'other')
        OR (kind = 'income' AND category IN ('salary', 'bonus', 'side'))
        OR (kind = 'expense' AND category IN ('loan', 'saving', 'card')));

UPDATE items SET category = 'card' WHERE card_code IS NOT NULL;

CREATE TRIGGER items_card_insert BEFORE INSERT ON items
WHEN (NEW.category = 'card') <> (NEW.card_code IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'invalid card category');
END;

CREATE TRIGGER items_card_update BEFORE UPDATE ON items
WHEN (NEW.category = 'card') <> (NEW.card_code IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'invalid card category');
END;

PRAGMA user_version = 5;
