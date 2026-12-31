def set_months(db):
    """Complete legacy fixture inserts before the next read."""
    db.execute("""UPDATE flows SET month = CASE
                  WHEN length(occurrence_key) = 4 THEN occurrence_key ||
                      (SELECT substr(anchor_on,5,3) FROM recurrences WHERE id = flows.schedule_id)
                  ELSE coalesce(occurrence_key, substr(coalesce(actual_on, forecast_on),1,7)) END
                  WHERE kind <> 'transfer' AND month IS NULL""")


def adopt(path, today):
    """Set up inferred recurring rules for manually entered test rows."""
    from planner.loading import load_planner_data, whole
    from planner.store import save_operation
    from planner.web_edit import FormError
    from planner.web_items import (
        _entries, _unused, _unset, _when, _open, _rules, uniform, _reread, rule_changes, _with_months,
    )
    data = whole(load_planner_data(path, today=today))
    changes = []
    for (item, account), rows in _entries(data).items():
        years, over = {int(row.month[:4]) for row in rows}, not any(_when(row) > today for row in rows)
        changes += _unused(data, item, account, [
            month for month in _unset(data, today, item, account, rows)
            if over or int(month[:4]) not in years and min(years) < int(month[:4]) < max(years)])
        ahead = [row for row in rows if _open(row, today) and row.id not in data.flow_occurrences]
        if _rules(data, today, item, account):
            continue
        read, moved_to = data, {}
        if not (rule := uniform(ahead, item, data.plan_end)) and len(ahead) > 1:
            read, moved_to = _reread(data, ahead)
            ahead = [row for row in read.flows if row.id in {r.id for r in ahead}]
            rule = uniform(ahead, item, data.plan_end) if moved_to else None
        if not rule:
            continue
        if rule.end_on:
            continue  # It may end there, or the rest was not entered yet. That is not guessed: the months wait.
        try:
            found, counts = rule_changes(read, today, item, account, rule, dates_by_month={r.month: r.forecast_on for r in ahead})
        except FormError:
            continue
        # Only a summary of what is there: no date and no amount may move.
        if not counts["changed"] and not counts["stopped"] and not counts["late"] and counts["same"] == len(ahead):
            changes += _with_months(found, moved_to)
    if changes:
        save_operation("recurrence-adopt", changes, path=path, today=today)
    return changes
