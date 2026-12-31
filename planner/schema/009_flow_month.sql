ALTER TABLE flows ADD COLUMN month TEXT
    CHECK (length(month) = 7 AND date(month || '-01', '+0 days') IS (month || '-01'));

UPDATE flows SET month = CASE
    WHEN schedule_id IS NULL THEN substr(coalesce(actual_on, forecast_on), 1, 7)
    WHEN length(occurrence_key) = 7 THEN occurrence_key
    ELSE occurrence_key || (SELECT substr(anchor_on, 5, 3) FROM recurrences WHERE id = flows.schedule_id)
END WHERE kind <> 'transfer';

PRAGMA user_version = 9;
