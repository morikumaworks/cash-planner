"""Add the next years to the plan when the pages come to show them.

The last year that is there says what goes on. Rows are only added, together with the new end of the plan in one
transaction, so that nothing is added twice and nothing half. Only an existing entry for a month after the
end of the plan is changed or taken away, because the new years bring that month.
"""

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date, timedelta
import json

from . import backup, years
from .db import DatabaseError, _connect, _database_operation, _database_path
from .loading import load_planner_data, read_planner_data, whole
from .recurrences import amount as monthly_amount, nominal_month, paying, compare, month_end, outside
from .store import Change, StoreError, save_operation
from .web_edit import check_calculable
from .web_items import _below, _empty, _entries, _key_month, _month, _payments, _row_month, _unused, uniform
from .workdays import SPAN, around

OPERATION = "horizon-grow"


def missing(path, today):
    """Return what identifies the attempt if years have to be added, else None. Cheap enough for every page."""
    with _database_operation("データベースを読み取ることができません。"):
        with closing(_connect(_database_path(path), "ro")) as connection:
            month, revision = connection.execute("SELECT plan_end_month, revision FROM settings").fetchone()
            ready = connection.execute("SELECT 1 FROM accounts LIMIT 1").fetchone()
    end = _month(years.shown_end(years.read(path)[0], today))
    first = _month(month_end(date.fromisoformat(month + "-01")) + timedelta(days=1))
    return (end, revision, first) if ready and month < end else None


def _stopped(path, rows):
    """Whether the rows were last changed by stopping the item."""
    last = {}
    with _database_operation("データベースを読み取ることができません。"):
        with closing(_connect(_database_path(path), "ro")) as connection:
            for operation, payload in connection.execute("SELECT operation, payload FROM edit_history ORDER BY id"):
                for entry in json.loads(payload).get("rows", ()):
                    if entry["table"] == "flows":
                        last[entry["id"]] = operation
    return any(last.get(row.id) == "recurrence-end" for row in rows)


def _by_hand(data):
    """The months that already have a payment without a rule. The rule pays nothing more there: one payment stays one.

    Where a row of the rule was there beside it before, both stay as they are."""
    return {(data.flow_item_ids[row.id], row.account_id, row.month) for row in data.flows
            if row.kind != "transfer" and row.visibility == "visible" and row.id not in data.flow_occurrences}


def _free(data, row, today):
    """Whether the new years may bring this row up to date. One that was taken back does not wait on its old day."""
    return outside(data, row, today) or row.visibility == "retired" and row.month > _month(data.plan_end)


def growth(data, end, stopped, today=date.min):
    """Return the rows to add up to the new end, and the pairs of item and account by what becomes of them."""
    start = date.fromordinal(data.plan_end.toordinal() + 1)
    number = start.year * 12 + start.month - 1
    year = [f"{n // 12:04d}-{n % 12 + 1:02d}" for n in range(number - 12, number)]  # The last year of the plan.
    grown = replace(data, plan_end=end)
    entries = _entries(data)
    variable = {(r.item_id, r.account_id) for r, _ in data.recurrences.values() if r.months == "each"}
    rules = defaultdict(list)
    for id_, (rule, _) in paying(data).items():
        rules[rule.item_id, rule.account_id].append((id_, rule))
    accounts = {account.id: account for account in data.accounts}
    known = defaultdict(dict)
    for row in data.flows:
        if link := data.flow_occurrences.get(row.id):
            known[link[0]][link[1]] = row
    by_hand = _by_hand(data)
    changes, told = [], dict(on=[], new=[], open=[], off=[], hand=[])

    def pay(rule, id_):
        kind, item_from, item_to = data.item_metadata[rule.item_id]
        account = accounts[rule.account_id]
        first, last = max(account.active_from, item_from), min(account.active_to or date.max, item_to or date.max)
        found = []
        wanted = _payments(grown, rule)
        for key, on in wanted.items():
            month = _key_month(rule, key)
            held = known[id_].get(key)
            if month < _month(start) and (on < start or held):
                continue
            if not first <= on <= last:
                continue
            if held and (not _free(data, held, today) or (
                    held.visibility == "visible" and held.forecast_on == on and held.forecast_yen == monthly_amount(rule, nominal_month(rule, key)[1]))):
                continue
            hand = (rule.item_id, rule.account_id, month) in by_hand and not (held and held.visibility == "visible")
            if hand and (rule.item_id, rule.account_id) not in told["hand"]:
                told["hand"].append((rule.item_id, rule.account_id))
            values = dict(kind=kind, account_id=rule.account_id, item_id=rule.item_id, forecast_on=on,
                          forecast_yen=monthly_amount(rule, nominal_month(rule, key)[1]), payday=rule.payday, month=month, origin="recurring", occurrence_key=key)
            if id_ is not None:
                values["schedule_id"] = id_
            if held:
                changes.append(Change("flows", dict(values, visibility="excluded" if hand else "visible"), held.id,
                                      data.flow_metadata[held.id][0]))
            else:
                changes.append(Change("flows", dict(values, visibility="excluded") if hand else values))
            found.append(month)
        for key, row in known[id_].items():
            if key not in wanted and outside(data, row, today):
                changes.append(Change("flows", None, row.id, data.flow_metadata[row.id][0]))
        return found

    for pair in dict.fromkeys([*entries, *rules]):
        item, account = pair
        rows = entries.get(pair, [])
        # Also of a rule that has ended: the weekend can move its last payment into the new year.
        paid = [month for id_, rule in rules[pair] for month in pay(rule, id_)]
        empty = [month for month in _empty(grown, start, item, account, rows) if month not in paid]
        going = [(id_, rule) for id_, rule in rules[pair] if rule.end_on is None or rule.end_on >= start]
        if going:
            if all(rule.end_on for _, rule in going):  # It ends in the years that are added.
                over = max(rule.end_on for _, rule in going)
                changes += _unused(data, item, account, [month for month in empty if month > _month(over)])
            if paid:
                told["on"].append(pair)
            continue
        if not empty:
            continue  # The item or the account has ended, or the years are filled already.
        months = defaultdict(list)
        for row in rows:
            months[_row_month(data, row)].append(row)
        # Without an entry nobody has decided about the month yet.
        visible = {month: any(row.visibility == "visible" for row in months[month]) for month in year if months[month]}
        loose = [row for row in rows if row.id not in data.flow_occurrences and row.visibility == "visible"
                 and row.month in year]
        ended = max((rule.end_on for _, rule in rules[pair]), default=None)
        if len(visible) == 12 and not any(visible.values()):
            off = True  # Not used in the whole year.
        elif visible.get(year[-1]) is False and stopped(months[year[-1]]):
            off = True
        else:
            # After an end the user may have gone on with an amount for each month.
            off = (ended is not None and _month(ended) >= year[0]
                   and not any(row.month > _month(ended) for row in loose))
        if off:
            changes += _unused(data, item, account, empty)
            told["off"].append(pair)
            continue
        rule = uniform(loose, item, data.plan_end) if pair not in variable and ended is None and len(loose) == 12 else None
        if rule and not rule.end_on and len(empty) == len(_empty(grown, start, item, account, [])):
            # From the month after the twelfth row on: a holiday can move its day into the year before or after.
            rule = replace(rule, start_on=rule.start_on.replace(year=rule.start_on.year + 1))
            changes.append(Change("recurrences", asdict(rule)))
            pay(rule, None)
            told["new"].append(pair)
        else:
            told["open"].append(pair)
    return changes, told


def transfers(data, end):
    """Return the transfers of the last year again for every year up to the new end, and how many had to be left out.

    Each is a copy of its own: same day, amount and accounts. A deleted one, or one that did not happen, is not copied.
    """
    start = date.fromordinal(data.plan_end.toordinal() + 1)
    accounts = {account.id: account for account in data.accounts}
    changes, left = [], 0
    for row in sorted(data.flows, key=lambda row: (row.forecast_on, row.id)):
        if (row.kind != "transfer" or row.visibility != "visible" or row.actual_state == "none"
                or not _month(start.replace(year=start.year - 1)) <= _month(row.forecast_on) < _month(start)):
            continue
        # From the last year that was there, so that several years at once do not multiply. February 29 stays the 28th,
        # as it would if the years came one by one.
        day = min(row.forecast_on.day, 28) if row.forecast_on.month == 2 else row.forecast_on.day
        for year in range(row.forecast_on.year + 1, end.year + 1):
            on = date(year, row.forecast_on.month, day)
            if on > end:
                break
            if all(accounts[id_].active_from <= on <= (accounts[id_].active_to or date.max)
                   for id_ in (row.account_id, row.to_account_id)):
                changes.append(Change("flows", dict(kind="transfer", account_id=row.account_id, forecast_on=on,
                                                    to_account_id=row.to_account_id, forecast_yen=row.forecast_yen)))
            else:
                left += 1
                break  # The next years go on from a year in which it is no longer there.
    return changes, left


def _written(connection, today):
    """Compare the plan before and after the years are added. What does not add up leaves nothing written."""
    def content():
        names = [name for name, in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        tables = {name: {tuple(row) for row in connection.execute(f"SELECT * FROM {name}")}
                  for name in names if name not in ("settings", "last_edit", "edit_history", "operation_receipts")}
        tables["settings"] = {(key, row[key]) for row in connection.execute("SELECT * FROM settings")
                              for key in row.keys() if key not in ("plan_end_month", "revision")}
        return tables

    def require(ok, what):
        if not ok:
            raise StoreError(f"年を追加した後の照合が合いません（{what}）。何も変えていません。")

    before, old = content(), read_planner_data(connection)
    by_hand, shown = _by_hand(old), {row.id for row in old.flows if row.visibility == "visible"}

    def check():
        after, data = content(), read_planner_data(connection)
        eligible = {r.id for r in old.flows if _free(old, r, today)}
        revived = {r.id for r in data.flows if r.id in eligible and r.visibility == "visible"
                   and data.flow_occurrences.get(r.id) == old.flow_occurrences.get(r.id)}
        revived |= {r.id for r in data.flows if r.id in eligible and r.visibility == "excluded"
                    and (data.flow_item_ids[r.id], r.account_id, r.month) in by_hand}
        expected = {i: _payments(data, rule) for i, (rule, _) in data.recurrences.items()}
        removed = set()
        for row in old.flows:
            if link := old.flow_occurrences.get(row.id):
                schedule, key = link
                if key not in expected[schedule] and outside(old, row, today):
                    removed.add(row.id)
        require(removed.isdisjoint(r.id for r in data.flows), "古い払い")
        allowed = revived | removed
        # A row on which nothing was done, down to its version. What could not be brought up to date stays as it was.
        same = {row[0] for row in before["flows"] & after["flows"]}
        columns = [column for _, column, *_ in connection.execute("PRAGMA table_info(flows)")]
        month = columns.index("month")
        fixed = [at for at, column in enumerate(columns)
                 if column not in ("forecast_on", "forecast_yen", "payday", "visibility", "version")]
        now = {row[0]: row for row in after["flows"]}
        # A row that comes back belongs to the month in which its rule pays now.
        moved = {i: _key_month(data.recurrences[link[0]][0], link[1]) for i in revived
                 if (link := data.flow_occurrences.get(i)) and i not in same}
        for name, rows in after.items():
            if name == "flows":
                require(all(r in rows or r[0] in allowed for r in before[name]), "前からある行")
                require(all(now[r[0]][at] == (moved.get(r[0], r[at]) if at == month else r[at])
                            for r in before[name] if r[0] in now for at in fixed), "前からある行")
                continue
            require(rows == before[name] or name == "recurrences" and rows > before[name], "前からある行")
        start, known = date.fromordinal(old.plan_end.toordinal() + 1), {row.id for row in old.flows}
        accounts = {account.id: account for account in data.accounts}
        pairs = {(r.item_id, r.account_id) for r, _ in paying(data).values()}
        compare(old, data, around(start, -SPAN), pairs, same - eligible)
        rows = {place: row for row in data.flows if (place := data.flow_occurrences.get(row.id))}
        added = {row.id for row in data.flows} - known
        paid = set()
        for id_, (rule, _) in data.recurrences.items():
            _, item_from, item_to = data.item_metadata[rule.item_id]
            account = accounts[rule.account_id]
            # Every payment of the rule from its beginning, whatever growth() made of it.
            wanted = {key: on for key, on in expected[id_].items()
                      if _key_month(rule, key) >= _month(old.plan_end) and on >= max(account.active_from, item_from)
                      and on <= min(account.active_to or date.max, item_to or date.max)}

            for (schedule, key), row in rows.items():
                if schedule == id_ and (row.id in added or row.id in revived) and (key in wanted or row.id not in same):
                    require((row.forecast_on, row.forecast_yen, row.visibility, row.account_id, data.flow_item_ids[row.id])
                            == (wanted.get(key), monthly_amount(rule, nominal_month(rule, key)[1]),
                                "excluded" if (rule.item_id, rule.account_id, row.month) in by_hand and row.id not in shown else "visible",
                                rule.account_id, rule.item_id), "決まりの払い")
                    paid.add(row.id)
        # The transfers: for each of the last year, one on the same day of every new year in which both accounts are used.
        wanted = Counter()
        for number in range(start.year, data.plan_end.year + 1):
            for row in old.flows:
                months = (start.year - row.forecast_on.year) * 12 + start.month - row.forecast_on.month
                on = f"{number}{str(row.forecast_on)[4:].replace('-02-29', '-02-28')}"
                if (row.kind == "transfer" and row.visibility == "visible" and row.actual_state != "none"
                        and 1 <= months <= 12 and str(start) <= on <= str(data.plan_end)
                        and all(str(accounts[id_].active_from) <= on <= str(accounts[id_].active_to or date.max)
                                for id_ in (row.account_id, row.to_account_id))):
                    wanted[on, row.account_id, row.to_account_id, row.forecast_yen] += 1
        moved = [row for row in data.flows if row.id in added and row.kind == "transfer"]
        require(all(row.visibility == "visible" and row.actual_state == "pending" for row in moved)
                and wanted == Counter((str(row.forecast_on), row.account_id, row.to_account_id, row.forecast_yen)
                                      for row in moved), "資金移動の件数と合計")
        paid |= {row.id for row in moved}
        used = {(data.flow_item_ids.get(row.id), row.account_id, _row_month(data, row))
                for row in data.flows if row.visibility == "visible"}
        for row in data.flows:
            if row.id in added - paid:  # Only "not used" is added without a rule, and never beside a payment.
                require(row.visibility == "excluded" and row.forecast_on >= start
                        and (data.flow_item_ids[row.id], row.account_id, _row_month(data, row)) not in used, "使わない月")
    return check


def extend(path, today):
    """Add what is missing. A backup is made first. What was edited before can no longer be undone."""
    data = whole(load_planner_data(path, today=today))
    end = years.shown_end(years.read(path)[0], today)
    if end <= data.plan_end:
        return
    changes, told = growth(data, end, lambda rows: _stopped(path, rows), today)
    moves, left = transfers(data, end)
    changes += moves
    check_calculable(data, today, changes, plan_end=end)
    below = _below(data, today, end, changes) if changes else []
    names = {kind: [f"{data.item_names[item]}（{data.account_names[account]}）" for item, account in pairs]
             for kind, pairs in told.items()}
    save_operation(
        OPERATION, [*changes, Change("settings", {"plan_end_month": _month(end)}, 1, data.revision)],
        path=path, today=today, expected_day=today, expected_revision=data.revision, check=lambda connection: _written(connection, today),
        before_write=lambda day: backup.create(path, kind="growth", day=day),
        note=dict(first=_month(date.fromordinal(data.plan_end.toordinal() + 1)), last=_month(end),
                  quiet=not any(names.values()) and not moves and not left, moves=len(moves), left=left, **({"below": below} if below else {}), **names))


def news(path):
    """What was added since the user closed the last message, newest first."""
    seen = years.read(path)[1]
    with _database_operation("データベースを読み取ることができません。"):
        with closing(_connect(_database_path(path), "ro")) as connection:
            found = [dict(json.loads(payload)["note"], key=f"{at} {id_}") for id_, at, payload in connection.execute(
                "SELECT id, saved_at, payload FROM edit_history WHERE operation = ? ORDER BY id", (OPERATION,))]
    keys = [note["key"] for note in found]
    # By its place, as the clock of the PC can go back. After a restore it may be gone: then by the time.
    found = found[keys.index(seen) + 1:] if seen in keys else [note for note in found if note["key"] > seen]
    return [note for note in reversed(found) if not note["quiet"]]
