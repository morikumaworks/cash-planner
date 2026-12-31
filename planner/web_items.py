"""Income and expenses by item: one amount for every month, and the months that differ."""

from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import date, timedelta

from . import Flow, calculate
from .backup import create as make_backup
from .db import DatabaseError, open_readonly
from .loading import Recurrence, load_planner_data, whole
from .recurrences import (amount as monthly_amount, key_month as _key_month, month_end, months_text, nominal_month,
                          occurrence, occurrences, outside, paying, payments as _payments, read_months,
                          row_month as _row_month, write_months)
from .store import Change, ConflictError, StoreError, UndoUnavailable, latest_undo, save_operation
from .web_edit import FormError, amount, build_changes, check_calculable, day_value, integer, snapshot_values
from .web_undo import undo_label
from .workdays import SPAN, around, moved
from .years import months_seen, write_months_seen


WEEKENDS = {"none": "", "previous": "休みの日は前の営業日", "next": "休みの日は後の営業日"}


def _when(row):
    return row.actual_on or row.forecast_on


def _open(row, today):
    return row.actual_state == "pending" and row.forecast_on > today


def _entries(data):
    """The rows of each pair of item and account, in the order of the dates."""
    found = defaultdict(list)
    for row in sorted(data.flows, key=lambda row: (_when(row), row.id)):
        if row.kind != "transfer":
            found[data.flow_item_ids[row.id], row.account_id].append(row)
    return found


def _rules(data, today, item, account):
    """The rules that still have days ahead."""
    return [id_ for id_, (rule, _) in paying(data).items()
            if (rule.item_id, rule.account_id) == (item, account) and (rule.end_on is None or rule.end_on > today)]


def _month(on):
    return f"{on.year:04d}-{on.month:02d}"


def _describe(rule):
    if rule.day_rule == "month_end":
        day = "末日"
    else:
        day = f"{rule.anchor_on.day}日"
    if rule.cadence == "yearly":
        day = f"{rule.anchor_on.month}月{day}"
    mode, values = read_months(rule.months, rule.cadence)
    return f"{'・'.join(map(str, values))}月 {day}" if mode == "=" else day


def _empty(data, today, item, account, rows, since=""):
    """The months to come, while the item and the account last, that have no row at all."""
    owner = next(a for a in data.accounts if a.id == account)
    _, begins, ends = data.item_metadata[item]
    first = max(today, begins, owner.active_from)
    last = min(data.plan_end, ends or date.max, owner.active_to or date.max)
    known = {_row_month(data, row) for row in rows}
    return [month for number in range(first.year * 12 + first.month - 1, last.year * 12 + last.month)
            if (month := f"{number // 12:04d}-{number % 12 + 1:02d}") not in known and month >= since]


def _unset(data, today, item, account, rows):
    """The months to come without an amount. They count as 0 yen, and that is told until the user decides.

    Nothing is guessed from other months. A month is decided only if it has a row, also one that was taken out or
    that says "not used", or if a rule pays in it.
    """
    rules = [rule for rule, _ in paying(data).values() if (rule.item_id, rule.account_id) == (item, account)]
    if not rows and not rules:
        return []  # Never used: "not decided yet".
    empty, covered = _empty(data, today, item, account, rows), set()
    for rule in rules if empty else ():
        # The weekend can move the last payment out of the plan.
        keys = [key for key, on in _payments(data, rule).items() if on > today]
        covered |= {_key_month(rule, key) for key in keys}
        if rule.months.startswith("="):
            covered.update(m for m in empty if _month(rule.start_on) <= m <= _month(rule.end_on or date.max)
                           and monthly_amount(rule, int(m[5:])) is None)
        if rule.cadence == "yearly" and keys:  # The user chose once a year.
            covered |= {month for month in empty if _month(rule.start_on) <= month
                        and (rule.end_on is None or month <= _month(rule.end_on))}
    return [month for month in empty if month not in covered]


def _unused(data, item, account, months):
    """The rows that say "not used" for these months: taken out from the beginning, and without an amount."""
    kind, _, ends = data.item_metadata[item]
    closed = next(a.active_to for a in data.accounts if a.id == account)
    return [Change("flows", dict(
        month=month, kind=kind, account_id=account, item_id=item, forecast_yen=0, visibility="excluded",
        forecast_on=min(month_end(date(int(month[:4]), int(month[5:]), 1)), ends or date.max, closed or date.max)))
        for month in months]


def unset_text(data, today):
    """Every page that judges the balance has to tell which items have no amount."""
    return unset_items(data, today)[0]


def unset_items(data, today):
    """Say from when which items have no amount, and how many they are, or None and 0."""
    waiting = sorted((column["unset"][0], number, column["name"])
                     for number, column in enumerate(_columns(data, today)[0]) if column["unset"])
    if not waiting:
        return None, 0
    month, _, name = waiting[0]
    others = len({name for _, _, name in waiting}) - 1
    return (f"金額が未定の項目があります（{month[:4]}年{int(month[5:])}月から、{name}"
            f"{f'ほか{others}項目' if others else ''}）。0円として計算しています。"), others + 1


def _chain(data, ids):
    ordered = sorted(ids, key=lambda i: data.recurrences[i][0].start_on)
    rules = [data.recurrences[i][0] for i in ordered]
    if len(ids) > 1 and (any(r.cadence != "monthly" for r in rules)
                         or any((a.end_on or date.max) >= b.start_on for a, b in zip(rules, rules[1:]))):
        return []
    return ordered


def _section(id_, rule):
    mode, values = read_months(rule.months, rule.cadence)
    return dict(mode=mode, extra={str(m): str(yen) for m, yen in values.items()}, id=str(id_), text=_describe(rule), yearly=rule.cadence == "yearly", yen=str(rule.amount_yen),
                day="end" if rule.day_rule == "month_end" else str(rule.anchor_on.day), weekend=rule.weekend,
                month=str(rule.anchor_on.month), start=_month(rule.start_on), end=_month(rule.end_on) if rule.end_on else "")


def _each(data, item, account):
    return next(((i, r, v) for i, (r, v) in data.recurrences.items()
                 if r.months == "each" and r.end_on is None and (r.item_id, r.account_id) == (item, account)), None)


def _columns(data, today):
    first = today.replace(day=1)
    entries = _entries(data)
    pairs = dict.fromkeys(entries)
    pairs.update(dict.fromkeys((rule.item_id, rule.account_id) for rule, _ in data.recurrences.values()))
    used = {item for item, _ in pairs}
    pairs.update(dict.fromkeys((item, None) for item in data.item_names if item not in used))
    order = {account.id: number for number, account in enumerate(data.accounts)}
    columns, start = [], first
    settled = {}  # The last day planned for what is settled already. It can lie ahead when it was paid early.
    for (item, _), rows in entries.items():
        settled[item] = max([settled.get(item, today), *(r.forecast_on for r in rows if r.actual_state != "pending")])
    for item, account in sorted(pairs, key=lambda pair: (data.item_metadata[pair[0]][0] != "income", pair[0],
                                                         order.get(pair[1], -1))):
        kind, _, ends = data.item_metadata[item]
        rows = [row for row in entries.get((item, account), ())
                if _row_month(data, row) <= _month(data.plan_end)]
        shown = [row for row in rows if row.visibility == "visible"]
        rules = _rules(data, today, item, account)
        sections = [_section(id_, data.recurrences[id_][0]) for id_ in _chain(data, rules)]
        months = defaultdict(list)
        for row in rows:
            link = data.flow_occurrences.get(row.id)
            month = _row_month(data, row)
            if row.visibility == "retired":
                continue
            if row.visibility == "excluded" and not (link and link[0] in rules):
                continue
            months[month].append(dict(
                id=str(row.id), day=str(_when(row)), yen=str(row.actual_yen if row.actual_on else row.forecast_yen),
                done=row.actual_state != "pending", due=row.actual_state == "pending" and row.forecast_on <= today,
                off=row.visibility == "excluded", free=link is None and row.visibility == "visible", linked=bool(link and link[0] in rules),
                edited=bool(link and link[0] in rules and row.forecast_edited)))
        # Whether an item is in use does not depend on how many years are shown.
        ahead = any(row.visibility == "visible" and _open(row, today) for row in entries.get((item, account), ()))
        if not rules and not ahead and ends is not None and ends <= settled.get(item, today):
            state = "ended"
        elif not rules and not ahead and entries.get((item, account)):
            state = "idle"  # Nothing is planned any more.
        else:
            state = "open"
        if shown:
            start = min(start, date.fromisoformat(min(r.month for r in shown) + "-01"))
        unset = _unset(data, today, item, account, entries.get((item, account), ())) if account is not None else []
        if unset:
            state = "open"  # What still waits for an amount is not hidden with the items out of use.
        each = None if rules else _each(data, item, account)
        columns.append(dict(
            each=_section(*each[:2]) if each else None,
            item=str(item), account="" if account is None else str(account), name=data.item_names[item],
            account_name=data.account_names.get(account, ""), kind=kind, state=state, rules=len(rules),
            rule=sections[0] if sections else None, sections=sections,
            bundle=not rules and account is not None and bool(_bundle(data, today, item, account)),
            records=any(r.visibility == "visible" and not _open(r, today) for r in entries.get((item, account), ())),
            unset=unset,
            months=months))
    return columns, start


def _doubtful(data, today, path):
    """Rows without a rule that may count for another month than they are meant for. Nothing is changed by itself."""
    seen, found = months_seen(path), []
    for (item, account), rows in _entries(data).items():
        loose = [r for r in rows if r.id not in data.flow_occurrences and r.visibility == "visible"]
        ahead = [r for r in loose if _open(r, today) and not r.forecast_edited]
        read = nominal_months(ahead) if len(ahead) > 2 and not _rules(data, today, item, account) else None
        for row in loose:
            to = (read or {}).get(row.id, row.month)
            sure = to != row.month
            if row.actual_on and _month(row.actual_on) == row.month != _month(row.forecast_on):
                to = _month(row.forecast_on)  # Paid in another month than planned.
            if to != row.month and (str(row.id), row.month, str(_when(row))) not in seen:
                found.append(dict(id=str(row.id), title=f"{data.item_names[item]}（{data.account_names[account]}）", day=str(_when(row)),
                                  yen=str(row.actual_yen if row.actual_on else row.forecast_yen), month=row.month, to=to, sure=sure))
    return sorted(found, key=lambda r: (r["title"], r["day"]))


def _set_months(data, moves):
    """Only the month that a payment is meant for. Its day and amount, and so every balance, stay."""
    flows, changes, lines = {str(row.id): row for row in data.flows}, [], []
    for id_, _, month in (move.partition(":") for move in moves.split(",") if move):
        row = flows.get(id_)
        if row is None or row.kind == "transfer" or row.id in data.flow_occurrences or row.visibility != "visible":
            raise FormError("この予定の月は変更できません。画面を読み直してください。")
        if month != _month(day_value(month + "-01")) or abs(int(month[:4]) - _when(row).year) > 1:
            raise FormError("何月の分かを選んでください。")
        if month != row.month:
            changes.append(Change("flows", dict(month=month), row.id, data.flow_metadata[row.id][0]))
            lines.append(f"{data.item_names[data.flow_item_ids[row.id]]} {_day_text(_when(row))}："
                         f"{_months_text([row.month])}の分 → {_months_text([month])}の分")
    if len({c.row_id for c in changes}) != len(changes):
        raise FormError("同じ予定が2つあります。")
    if not changes:
        raise FormError("変更がありません。")
    to = {c.row_id: c.values["month"] for c in changes}
    place = lambda row: (data.flow_item_ids[row.id], row.account_id, to.get(row.id, row.month))
    count = Counter(place(row) for row in data.flows if row.kind != "transfer" and row.visibility == "visible")
    for item, account, month in sorted({place(row) for row in data.flows if row.id in to}):
        if count[item, account, month] > 1:
            lines.append(f"{data.item_names[item]} {_months_text([month])}は {count[item, account, month]}件になります。")
    return changes, dict(lines=lines + ["日付・金額・残高は変わりません。"], count=len(changes))


def view(path, today, notice=""):
    data = load_planner_data(path, today=today)
    columns, start = _columns(data, today)
    names = [_month(date(number // 12, number % 12 + 1, 1))
             for number in range(start.year * 12 + start.month - 1, data.plan_end.year * 12 + data.plan_end.month)]
    for col in columns:
        if info := col["each"]:
            rule = data.recurrences[int(info["id"])][0]
            col["suggestions"] = {m: str(occurrence(rule, int(m[:4]), int(m[5:]))[1]) for m in names}
    undo = ""
    try:
        name, _, changes = latest_undo(path, expected_revision=data.revision)
        undo = undo_label(name, changes)
    except UndoUnavailable:
        pass
    return dict(snapshot=f"{today}:{data.revision}", today=str(today), this_month=_month(today), last=_month(data.plan_end),
                doubtful=_doubtful(data, today, path), months=names, columns=columns, undo=undo, notice=notice,
                accounts=[[str(a.id), data.account_names[a.id]] for a in data.accounts
                          if a.active_to is None or a.active_to > today])


def _detach_payments(data, rows, today, changes):
    for row in rows:
        if row.visibility == "visible" and row.id in data.flow_occurrences and _open(row, today):
            values = dict(origin="manual", schedule_id=None, occurrence_key=None)
            changes.append(Change("flows", values, row.id, data.flow_metadata[row.id][0]))


def _skip_month(data, rule, target, key, on, reserved, changes, counts):
    """Reserve the occurrence without moving any visible payment."""
    month = _key_month(rule, key)
    if month == _month(rule.start_on):
        raise FormError(f"{_months_text([month])}は2回以上あるので、まとめて決められません。月ごとに変更してください。")
    counts.setdefault("multiple", set()).add(month)
    if reserved:
        if reserved.visibility == "retired":
            changes.append(Change("flows", dict(visibility="excluded"), reserved.id, data.flow_metadata[reserved.id][0]))
            return
        if reserved.visibility != "visible" or reserved.actual_state != "pending":
            return
        changes.append(Change("flows", dict(origin="manual", schedule_id=None, occurrence_key=None),
                              reserved.id, data.flow_metadata[reserved.id][0]))
    values = dict(kind=data.item_metadata[rule.item_id][0], item_id=rule.item_id, account_id=rule.account_id,
                  month=month, forecast_on=on, forecast_yen=monthly_amount(rule, int(month[5:])),
                  payday=rule.payday, origin="recurring", occurrence_key=key, visibility="excluded")
    if target is not None:
        values["schedule_id"] = target
    changes.append(Change("flows", values))


def rule_changes(data, today, item, account, rule, schedule_id=None, *, dates_by_month=None, align=False):
    """One rule for every month to come. What is settled, or was changed for one month, stays as it is.

    Rows without a rule are taken into it, so that no month gets a second row.
    """
    changes = []
    if schedule_id is None:
        changes.append(Change("recurrences", asdict(rule)))
    else:
        old, version = data.recurrences[schedule_id]
        values = {name: value for name, value in asdict(rule).items() if value != getattr(old, name)}
        if values:
            changes.append(Change("recurrences", values, schedule_id, version))
    rows = _entries(data).get((item, account), [])
    linked = {data.flow_occurrences[row.id][1]: row for row in rows
              if data.flow_occurrences.get(row.id, (None,))[0] == schedule_id and schedule_id is not None}
    loose = [row for row in rows if row.id not in data.flow_occurrences]
    held = defaultdict(list)  # What was changed for one month under a rule that does not reach that month any more.
    active_ids = set(_rules(data, today, item, account))
    for row in rows:
        link = data.flow_occurrences.get(row.id)
        if link and link[0] != schedule_id and row.visibility != "retired":
            owner = data.recurrences[link[0]][0]
            month = row.month
            if link[0] not in active_ids or month > _month(owner.end_on or date.max):
                held[month].append(row)
    dates = dates_by_month or _payments(data, rule)
    months = {_key_month(rule, key): key for key in dates}
    mine = defaultdict(list)
    for row in loose:
        if key := months.get(row.month):
            mine[key].append(row)
    account_row = next(a for a in data.accounts if a.id == account)
    kind, item_from, item_to = data.item_metadata[item]
    valid_from = max(account_row.active_from, item_from)
    valid_to = min(account_row.active_to or date.max, item_to or date.max)
    counts = dict(changed=[], kept=[], same=0, stopped=[], old=set(), late=[], typed=[])

    visible_count = Counter(r.month for r in rows if r.visibility == "visible" and (
        r.id not in data.flow_occurrences or data.flow_occurrences[r.id][0] == schedule_id or r in held.get(r.month, ())))

    def update(row, values):
        changes.append(Change("flows", values, row.id, data.flow_metadata[row.id][0]))

    for key, on in dates.items():
        month = _key_month(rule, key)
        usable = on is not None and today < on and valid_from <= on <= valid_to
        row = linked.get(key)
        link = {}
        if visible_count[month] > 1:
            if not row and all(not _open(r, today) for r in mine[key] + held[month]):
                continue
            if usable:
                _skip_month(data, rule, schedule_id, key, on, row, changes, counts)
            else:
                counts.setdefault("multiple", set()).add(month)
            continue
        if visible_count[month]:
            held[month] = [r for r in held[month] if r.visibility == "visible"]
        if held[month] and (row is None or row.visibility == "retired"):
            if not _open(held[month][0], today):
                if any(_open(row, today) for row in held[month]):
                    counts["kept"].append(month)
                continue
            # The month goes on under this rule, as it is unless the user has it aligned.
            if row:
                update(row, dict(origin="manual", schedule_id=None, occurrence_key=None, visibility="excluded"))
            row = held[month][0]
            link = dict(origin="recurring", occurrence_key=key)
            if schedule_id is not None:
                link["schedule_id"] = schedule_id
            if not align:
                update(row, dict(link, forecast_edited=1) if row.visibility == "visible" else link)
                counts["kept"].append(month)
                continue
        if row is None:
            visible = [row for row in mine[key] if row.visibility == "visible"]
            if any(not _open(row, today) for row in visible):
                continue
            row = next(iter(visible or [row for row in mine[key] if _open(row, today)]), None)
            link = dict(origin="recurring", occurrence_key=key)
            if schedule_id is not None:
                link["schedule_id"] = schedule_id
        if row is None:
            if usable:
                changes.append(Change("flows", dict(
                    link, month=month, kind=kind, account_id=account, item_id=item, forecast_on=on, forecast_yen=monthly_amount(rule, int(month[5:])),
                    payday=rule.payday)))
                counts["changed"].append(month)
            continue
        if not _open(row, today):
            continue
        # Never a second payment beside the one that is shown in that month.
        doubled = row.visibility != "visible" and any(
            other.visibility == "visible" for other in mine[key] + held[month] if other is not row)
        if link and row.visibility == "excluded" and not doubled:  # Taken out while there was no rule: an empty month like others.
            if usable:
                update(row, dict(link, forecast_on=on, forecast_yen=monthly_amount(rule, int(month[5:])), forecast_edited=0,
                                 visibility="visible"))
                counts["changed"].append(month)
            continue
        if doubled or (not align and (row.visibility == "excluded" or row.forecast_edited)):
            if link:
                update(row, link)
            counts["kept"].append(month)
            continue
        values = dict(link)
        if usable:
            wanted = dict(month=month, forecast_on=on, forecast_yen=monthly_amount(rule, int(month[5:])))
            if align:
                wanted.update(visibility="visible", forecast_edited=0)
            if row.visibility == "retired":
                wanted["visibility"] = "visible"
            different = {name: value for name, value in wanted.items() if getattr(row, name) != value}
            if different:
                counts["changed"].append(month)
                counts["old"].add(row.forecast_yen)
            else:
                counts["same"] += 1
            values.update(different)
        elif row.visibility == "visible":
            counts["late"].append(row)
        if values:
            update(row, values)
    for key, row in linked.items():
        if outside(data, row, today):
            update(row, None)
        elif key not in dates and _open(row, today) and row.visibility == "visible":
            month = row.month
            if visible_count[month] > 1:
                _detach_payments(data, [row], today, changes)
                counts.setdefault("multiple", set()).add(month)
                continue
            if row.forecast_edited and not align:
                counts["kept"].append(month)
            else:
                update(row, {"visibility": "retired", "forecast_edited": 0})
                counts["stopped"].append(month)
    if rule.months.startswith("="):  # Nothing is paid in the other months.
        taken = {row.id for group in mine.values() for row in group}
        others = [(month, row) for month, group in held.items() if month not in {_key_month(rule, key) for key in dates} for row in group]
        for month, row in [(row.month, row) for row in loose] + others:
            if row.id in taken or not _open(row, today) or row.visibility != "visible" \
                    or not _month(rule.start_on) <= month <= _month(rule.end_on or date.max):
                continue
            if visible_count[month] > 1:
                counts.setdefault("multiple", set()).add(month)
                continue
            # Beside a rule, a row without one was typed for its month alone.
            linked_row = row.id in data.flow_occurrences
            if (schedule_id is not None or linked_row or row.forecast_edited) and not align:
                counts["kept"].append(month)
            else:
                update(row, {"visibility": "retired" if linked_row else "excluded", "forecast_edited": 0})
                counts["stopped"].append(month)
    counts["variable"] = bool(rule.months or schedule_id is not None and data.recurrences[schedule_id][0].months)
    return changes, counts


def loosen(data, today, schedule_id):
    """Back to an amount for each month: keep the month and the payment date."""
    rule, version = data.recurrences[schedule_id]
    changes = []
    end = today
    for row in data.flows:
        if data.flow_occurrences.get(row.id, (None,))[0] != schedule_id:
            continue
        if outside(data, row, today):
            changes.append(Change("flows", None, row.id, data.flow_metadata[row.id][0]))
        elif _open(row, today) and row.visibility != "retired":
            values = dict(origin="manual", schedule_id=None, occurrence_key=None)
            nominal = occurrence(rule, *map(int, row.month.split("-")))[0]
            end = min(end, nominal - timedelta(days=1))
            changes.append(Change("flows", values,
                                  row.id, data.flow_metadata[row.id][0]))
    changes.insert(0, Change("recurrences", _cut(rule, end + timedelta(days=1), end), schedule_id, version))
    if rule.months.startswith("="):  # The user had chosen that nothing is paid in the other months.
        rows = _entries(data).get((rule.item_id, rule.account_id), [])
        changes += _unused(data, rule.item_id, rule.account_id, [
            month for month in _empty(data, today, rule.item_id, rule.account_id, rows, _month(rule.start_on))
            if month <= _month(rule.end_on or date.max) and monthly_amount(rule, int(month[5:])) is None])
    return changes


def _moves(day, weekend, month, legacy):
    """The day in the month (year, month). Before version 8 only weekends were avoided, not holidays."""
    rule = Recurrence(0, 0, date.min, None, "monthly", date(2000, 1, min(day, 31)),
                      "month_end" if day == 31 else "anchor", weekend, 1, 0)
    on, new = occurrence(rule, *month)
    if not legacy:
        return new
    while weekend != "none" and on.weekday() >= 5:
        on += timedelta(days=1 if weekend == "next" else -1)
    return on


def _readings(fits):
    """The days that explain all rows: as they are, else moved by the holidays, else moved by weekends only."""
    for ways, legacy in ((("none",), False), (("previous", "next"), False), (("previous", "next"), True)):
        found = [(day, way, legacy, months) for way in ways for day in range(1, 32)
                 if (months := fits(day, way, legacy))]
        if found:
            return found
    return []


def nominal_months(rows):
    """The month of each row, read off the days alone: a holiday can move a payment into the month before or after.

    None unless one day and one way of moving explains every row, each in a month of its own. A row whose month is
    already another than that of its day keeps it: that was decided.
    """
    def fits(day, weekend, legacy):
        found = {}
        for row in rows:
            number = row.forecast_on.year * 12 + row.forecast_on.month - 1
            n = next((n for n in (number, number - 1, number + 1)
                      if _moves(day, weekend, (n // 12, n % 12 + 1), legacy) == row.forecast_on), None)
            if n is None or n in found or row.month not in (_month(row.forecast_on), f"{n // 12:04d}-{n % 12 + 1:02d}"):
                return None
            found[n] = row.id
        return {id_: f"{n // 12:04d}-{n % 12 + 1:02d}" for n, id_ in found.items()}

    found = _readings(fits)
    return found[0][3] if len(found) == 1 else None


def _reread(data, rows):
    """The same data with these rows in the months that nominal_months reads, and the rows that this moves."""
    months = nominal_months(rows) or {}
    moved_to = {row.id: months[row.id] for row in rows if months.get(row.id, row.month) != row.month}
    return replace(data, flows=tuple(replace(row, month=moved_to.get(row.id, row.month)) for row in data.flows)), moved_to


def _with_months(changes, moved_to):
    return [replace(c, values=dict(c.values, month=moved_to[c.row_id]))
            if c.table == "flows" and c.values and c.row_id in moved_to else c for c in changes]


def uniform(rows, item, plan_end):
    """The rule that says exactly the same as the rows, or None when a month differs or is missing."""
    if len(rows) < 2 or len({row.forecast_yen for row in rows}) != 1 or not rows[0].forecast_yen:
        return None
    if any(row.forecast_edited or row.visibility != "visible" for row in rows):
        return None
    rows = sorted(rows, key=lambda r: r.month)
    months = [tuple(map(int, row.month.split("-"))) for row in rows]
    numbers = [year * 12 + month for year, month in months]
    if numbers != list(range(numbers[0], numbers[0] + len(rows))):
        return None

    def fits(day, weekend, legacy):
        if all(_moves(day, weekend, month, legacy) == row.forecast_on for month, row in zip(months, rows)):
            return months

    found = _readings(fits)
    if len(found) != 1:
        return None  # Nothing fits, or it cannot be said which day is meant.
    (day, weekend, legacy, months), = found
    first, last = date(*months[0], 1), month_end(date(*months[-1], 1))
    rule = Recurrence(item, rows[0].account_id, first, None, "monthly",
                      date(first.year, 1, day), "month_end" if day == 31 else "anchor", weekend,
                      rows[0].forecast_yen, int(all(row.payday for row in rows)))
    # The payment after the last row may only be missing because it is moved out of the plan, by the way of these rows.
    after = last + timedelta(days=1)
    going = _moves(day, weekend, (after.year, after.month), legacy) > plan_end
    return rule if going else replace(rule, end_on=last)


def seasonal(rows, item):
    """The rule with its own amounts in some months of every year that says the same as the rows, and their months.

    None unless there is only one way to read them. An amount that was seen in one year only proves nothing.
    """
    if len(rows) < 4 or any(row.forecast_edited or not row.forecast_yen for row in rows):
        return None

    def fits(day, weekend, legacy):
        found = {}
        for row in rows:
            year, month = map(int, row.month.split("-"))
            n = year * 12 + month - 1
            if _moves(day, weekend, (year, month), legacy) != row.forecast_on:
                return None
            if n in found:
                return None
            found[n] = row
        return found

    readings = _readings(fits)
    if len(readings) != 1:
        return None
    (day, weekend, legacy, found), = readings
    first, last = min(found), max(found)
    amounts = defaultdict(list)
    for n, row in found.items():
        amounts[n % 12 + 1].append(row.forecast_yen)
    if any(len(set(yens)) > 1 for yens in amounts.values()):
        return None
    if len(found) == last - first + 1 and len(amounts) == 12:
        base = min(yens[0] for yens in amounts.values())
        special = {m: yens[0] - base for m, yens in amounts.items() if yens[0] > base}
        if not 0 < len(special) < 6:
            return None
        mode = "+"
    else:
        special, mode = {m: yens[0] for m, yens in amounts.items()}, "="
        base = special[min(special)]
        if [n for n in range(first, last + 1) if n % 12 + 1 in special] != sorted(found):
            return None
    if any(len(amounts[m]) < 2 for m in special):
        return None
    rule = Recurrence(item, rows[0].account_id, date(first // 12, first % 12 + 1, 1), None, "monthly",
                      date(2000, 1, day), "month_end" if day == 31 else "anchor", weekend, base,
                      int(all(row.payday for row in rows)), write_months(mode, special))
    return rule, {f"{n // 12:04d}-{n % 12 + 1:02d}": row.forecast_on for n, row in sorted(found.items())}


def _all_months(start, end):
    return [f"{n // 12:04d}-{n % 12 + 1:02d}"
            for n in range(start.year * 12 + start.month - 1, end.year * 12 + end.month)]


def _bundle(data, today, item, account):
    """The changes that put rows without a rule under one, if no date and no amount moves by that.

    It goes on after the last row only through months that still wait for an amount.
    """
    def read(data):
        rows = _entries(data).get((item, account), [])
        ahead = [row for row in rows if _open(row, today) and row.visibility == "visible" and row.id not in data.flow_occurrences]
        return rows, ahead, seasonal(ahead, item)

    moved_to = {}
    rows, ahead, found = read(data)
    if not found and len(ahead) > 3:
        data, moved_to = _reread(data, ahead)
        rows, ahead, found = read(data) if moved_to else (rows, ahead, None)
    if not found:
        return None
    rule, dates = found
    seen = dates
    mode, special = read_months(rule.months)
    if mode == "=":  # The months before the first payment are decided as well, back to the one that has no row.
        start = rule.start_on
        while start > today.replace(day=1) and (start - timedelta(days=1)).month not in special:
            start = (start - timedelta(days=1)).replace(day=1)
        rule = replace(rule, start_on=start)
    waiting = set(_unset(data, today, item, account, rows))
    if any(month > max(dates) and month not in waiting for month in _all_months(rule.start_on, data.plan_end)):
        return None
    dates = dates | {key: on for key, on in _payments(data, rule).items() if key > max(dates)}
    try:
        changes, counts = rule_changes(data, today, item, account, rule, dates_by_month=dates)
    except FormError:
        return None
    if any(counts[name] for name in ("stopped", "late", "kept")) or counts["same"] != len(ahead) \
            or not waiting.issuperset(counts["changed"]):
        return None
    counts["moved"] = moved_to
    return rule, _with_months(changes, moved_to), counts, seen


def _months_text(months):
    years = defaultdict(list)
    for month in sorted(months):
        years[month[:4]].append(str(int(month[5:])))
    return "、".join(f"{year}年{'・'.join(numbers)}月" for year, numbers in years.items())


def _yearly_text(months):
    """The same months of several years: 1・7月（2027〜2029年）."""
    years = defaultdict(list)
    for month in sorted(set(months)):
        years[int(month[5:])].append(int(month[:4]))
    groups = defaultdict(list)
    for number, found in sorted(years.items()):
        groups[tuple(found)].append(number)

    def spans(numbers):
        runs = []
        for number in numbers:
            if runs and runs[-1][1] == number - 1:
                runs[-1][1] = number
            else:
                runs.append([number, number])
        return "・".join(str(a) if a == b else f"{a}〜{b}" for a, b in runs)
    return "、".join(f"{spans(numbers)}月（{spans(found)}年）" for found, numbers in groups.items())


def _spans_text(months):
    """Months in a row as one span: every month of some years would be a wall of numbers."""
    spans = []
    for month in sorted(months):
        number = int(month[:4]) * 12 + int(month[5:])
        if spans and spans[-1][1] == number - 1:
            spans[-1][1:] = number, month
        else:
            spans.append([month, number, month])
    name = lambda month: f"{month[:4]}年{int(month[5:])}月"
    return "、".join(name(first) if first == last else f"{name(first)}〜{name(last)}" for first, _, last in spans)


def _rows_text(data, rows, account=None):
    """Every row with its month, amount and reason. Months in a row share a line if each has one such row."""
    found = Counter()
    for row in sorted(rows, key=lambda r: (r.account_id != account, r.account_id, _row_month(data, r), r.id)):
        month, memo = _row_month(data, row), (data.flow_metadata[row.id][1] or "").strip()
        amount_ = f"{row.forecast_yen:,}円"
        if row.visibility != "visible":
            amount_ = "なし" + (f"（元の金額 {amount_}）" if row.forecast_yen else "")
        found[month, (row.account_id, amount_, memo)] += 1
    groups = []  # What, the months, how many in each of them.
    for (month, same), times in found.items():
        number = int(month[:4]) * 12 + int(month[5:])
        if groups and times == groups[-1][2] == 1 and groups[-1][0] == same and number == groups[-1][3] + 1:
            groups[-1][1].append(month)
            groups[-1][3] = number
        else:
            groups.append([same, [month], times, number])
    return [("" if owner == account else data.account_names[owner] + "　") + _spans_text(months) + f"：{text}"
            + (f" × {len(months) * times}件" if len(months) * times > 1 else "") + (f"　理由：{memo}" if memo else "")
            for (owner, text, memo), months, times, _ in groups]


def _describe_changes(counts):
    lines = []
    if counts["changed"]:
        first, last = (f"{month[:4]}年{int(month[5:])}月" for month in (min(counts["changed"]), max(counts["changed"])))
        lines.append(f"{first}から{last}までの {len(counts['changed'])}か月分が変わります。" if first != last
                     else f"{first}の 1か月分が変わります。")
    elif not counts["stopped"] and not counts.get("unused"):
        lines.append("これから先の月で、変わる所はありません。")
    if len(counts["old"]) > 1 and not counts.get("variable"):
        lines.append(f"月ごとに違っていた額（{min(counts['old']):,}〜{max(counts['old']):,}円）も、同じ額になります。")
    if counts["stopped"]:
        lines.append(f"{len(counts['stopped'])}か月分の予定がなくなります。")
    if counts.get("unused"):
        lines.append(f"金額が未定の {len(counts['unused'])}か月は、使わない月（－）になります。")
    if counts.get("multiple"):
        lines.append(f"{_months_text(sorted(counts['multiple']))}は2件以上あるので変えません。")
    if counts["typed"]:
        lines.append(f"月ごとに変更した {len(counts['typed'])}か月（{_months_text(counts['typed'])}）も含みます。")
    for row in counts["late"]:
        lines.append(f"{row.forecast_on.month}月{row.forecast_on.day}日の {row.forecast_yen:,}円は、"
                     "新しい日がもう過ぎているので、そのまま残します。")
    if counts.get("outside"):
        lines.append(f"新しい日が項目や口座の期間の外になる {len(counts['outside'])}か月（{_months_text(counts['outside'])}）は、"
                     "今のまま残します。")
    if counts["kept"]:
        what = "もう決めてある" if counts.get("later") else "個別に変更した"
        lines.append(f"{what} {len(counts['kept'])}か月（{_months_text(counts['kept'])}）は変えません。")
    lines.append("今日までの分と、済んだ月は変えません。")
    return lines


def _check_refs(data, path, today, item, rows, last):
    ids = {row.id for row in rows}
    with open_readonly(path, today=today) as db:
        for name, target, flow in db.execute("""
                SELECT s.name, c.item_id, c.flow_id FROM scenario_changes c
                JOIN scenarios s ON s.id=c.scenario_id ORDER BY s.position"""):
            if (last and target == item) or flow in ids:
                raise StoreError(f"試算「{name}」が使っています。先に、その試算から条件を外してください。")
    linked = {b.subscription_id for b in data.billing if b.flow_id in ids}
    for sub in data.subscriptions.values():
        if (last and sub.card_item_id == item) or sub.id in linked:
            raise FormError(f"サブスク「{sub.name}」が使っています。先に、サブスクの設定や対応づけを変更してください。")


def _in_use(data, today, item, account, rows):
    return bool(_rules(data, today, item, account)
                or any(r.visibility == "visible" and _open(r, today) for r in rows)
                or _unset(data, today, item, account, rows))


def _end_item(data, path, today, item, ids):
    from .web_master import period_blockers
    kind, start, old = data.item_metadata[item]
    # What was paid ahead stays inside the period with the day it was planned for.
    end = max([min(today, old or today), *(r.forecast_on for r in data.flows
                                           if data.flow_item_ids.get(r.id) == item and r.actual_state != "pending")])
    # Even excluded placeholders must be inside the item's period.
    removed = [r for r in data.flows if data.flow_item_ids.get(r.id) == item and _open(r, today)]
    _check_refs(data, path, today, item, removed, False)
    changes = [Change("flows", None, r.id, data.flow_metadata[r.id][0]) for r in removed]
    rules = data.recurrences.copy()
    for i in ids:
        rule, version = rules[i]
        values = _cut(rule, today.replace(day=1), today)
        changes.append(Change("recurrences", values, i, version))
        rules[i] = replace(rule, **values), version
    gone = {r.id for r in removed}
    proposed = replace(data, flows=tuple(r for r in data.flows if r.id not in gone), recurrences=rules)
    blockers = period_blockers(proposed, "item", item, start, end, start, old)
    if blockers:
        raise FormError("終了日より後に記録があります。" + blockers[0][0])
    if end != old:
        changes.append(Change("items", dict(active_to=end), item, data.item_settings[item][1]))
    if end > today:  # The months until then are decided: not used.
        proposed = replace(proposed, item_metadata={**data.item_metadata, item: (kind, start, end)})
        for (owner, account), rows in _entries(proposed).items():
            if owner == item:
                changes += _unused(proposed, item, account, _empty(proposed, today, item, account, rows))
    return changes


def _erase(data, item, account, rows, last):
    changes = [Change("flows", None, row.id, data.flow_metadata[row.id][0]) for row in rows]
    changes.extend(Change("recurrences", None, i, version) for i, (rule, version) in data.recurrences.items()
                   if (rule.item_id, rule.account_id) == (item, account))
    if last:
        changes.append(Change("items", None, item, data.item_settings[item][1]))
    return changes


def _day_text(on):
    return f"{on.year}年{on.month}月{on.day}日（{'月火水木金土日'[on.weekday()]}）"


WAYS = {"none": "決まりの日", "previous": "前の営業日", "next": "後の営業日"}


def _adjust(data, today, chosen=None):
    """Move what is planned onto business days. Every item is listed, and only the chosen ones are changed."""
    changes, groups, skipped = [], [], []
    count = 0
    for (item, account), rows in sorted(_entries(data).items(), key=lambda entry: (
            data.item_metadata[entry[0][0]][0] != "income", entry[0])):
        title = f"{data.item_names[item]}（{data.account_names[account]}）"
        owner = next(a for a in data.accounts if a.id == account)
        kind, first, last = data.item_metadata[item]
        way = "previous" if kind == "income" else "next"
        each = _each(data, item, account)
        # A rule that keeps the day gets the usual way together with its rows.
        rules = {i: replace(data.recurrences[i][0], weekend=way) for i in _rules(data, today, item, account)
                 if data.recurrences[i][0].weekend == "none"}
        inferred = None
        if not each and not _rules(data, today, item, account) and all(
                _open(r, today) and r.id not in data.flow_occurrences for r in rows):
            inferred = uniform(rows, item, data.plan_end)
        updates, ways = [], []
        for row in rows:
            if not _open(row, today) or row.visibility != "visible" or row.forecast_edited:
                continue
            old = row.forecast_on
            link = data.flow_occurrences.get(row.id)
            if not link and row.origin == "manual" and not each and len(rows) == 1:
                continue  # A single manual plan keeps the date the user entered.
            if link:
                rule = rules.get(link[0]) or data.recurrences[link[0]][0]
                on, by = occurrence(rule, *nominal_month(rule, link[1]))[1], rule.weekend
            elif each:
                on, by = occurrence(each[1], *map(int, row.month.split("-")))[1], each[1].weekend
            elif inferred and inferred.weekend != "none":
                on, by = occurrence(inferred, *nominal_month(inferred, row.month))[1], inferred.weekend
            else:
                on, by = moved(old, way), way
            if on == old:
                continue
            if not on or not max(first, owner.active_from, today + timedelta(days=1)) <= on <= min(
                    last or date.max, owner.active_to or date.max):
                skipped.append(f"{title} {_day_text(old)}：営業日にすると、明日より前か、項目・口座の期間の外になるため変更しません。")
                continue
            updates.append((row, on))
            ways.append(WAYS[by])
        if not updates:
            continue
        name, notes = f"{item}-{account}", []
        if rules:
            notes.extend(months_text(r.months) for r in rules.values() if r.months)
            notes.append("「そのままの日」の決まりも変わり、これから追加される年も同じになります。")
        several = len(set(ways)) > 1
        groups.append(dict(id=name, title=title, way="・".join(dict.fromkeys(ways)), notes=notes, days=[
            f"{_day_text(row.forecast_on)} → {_day_text(on)}" + (f"（{by}）" if several else "")
            for (row, on), by in zip(updates, ways)]))
        if chosen is not None and name not in chosen:
            continue
        count += len(updates)
        changes.extend(Change("recurrences", dict(weekend=way), i, data.recurrences[i][1]) for i in rules)
        changes.extend(Change("flows", dict(forecast_on=on), r.id, data.flow_metadata[r.id][0]) for r, on in updates)
    return changes, dict(count=count, lines=[], groups=groups, skipped=skipped)


def _pricing(payload, old, since=None):
    mode, values = read_months(old.months if old else "")
    if since:
        m = since.month  # Only this month's own amount changes, or the amount of every month.
        if mode == "=":
            values[m] = amount(payload.get("yen", ""), positive=True)
        elif m in values:
            part = payload.get("part")
            if part not in ("base", "extra"):
                raise FormError("毎月分か加算を選んでください。")
            if part == "extra":
                values[m] = amount(payload.get("yen") or "0")
                payload = dict(payload, yen=str(old.amount_yen))
    elif "mode" in payload:
        mode = payload["mode"]
        if mode not in ("", "+", "=") or (mode and old and old.cadence == "yearly"):
            raise FormError("金額の決め方を確認してください。")
        values = {m: amount(payload[f"m{m}"], positive=mode == "=") for m in range(1, 13)
                  if mode and payload.get(f"m{m}")}
    values = {m: v for m, v in values.items() if v}
    if mode == "=" and not values:
        raise FormError("月を選んで金額を入力してください。")
    yen = values[min(values)] if mode == "=" else amount(payload.get("yen", ""), positive=True)
    if mode == "+":
        amount(str(yen + max(values.values(), default=0)))
    return yen, write_months(mode if values else "", values)


def _differences(data, changes, waiting):
    """Every month whose amount changes, with the amounts before and after."""
    rows = {r.id: r for r in data.flows}
    groups = defaultdict(list)

    def money(yen):
        return "－" if yen is None else f"{yen:,}円"
    for change in changes:
        if change.table != "flows":
            continue
        row = rows.get(change.row_id)
        fields = change.values or {}
        before = row.forecast_yen if row and row.visibility == "visible" else None
        after = fields.get("forecast_yen", row.forecast_yen if row else None)
        if change.values is None or fields.get("visibility", row.visibility if row else "visible") != "visible":
            after = None
        if before == after:
            continue
        month = fields.get("month") or (_row_month(data, row) if row else "")
        if len(month) != 7:
            continue
        groups["未定" if row is None and month in waiting else money(before), money(after)].append(month)
    return [f"{_yearly_text(months)}：{a} → {b}"
            for (a, b), months in sorted(groups.items(), key=lambda g: min(m[5:] + m for m in g[1]))]


def update(payload, data, today, path, fixed_day, backup):
    """Handle what belongs to this page. The rows of single months are saved like those of the daily sheet."""
    shown_end, data = data.plan_end, whole(data)
    if any(not isinstance(value, str) for value in payload.values()):
        raise FormError("入力内容を確認してください。")
    action = payload.get("action")
    day, revision = snapshot_values(payload)
    if action == "check" and (day != today or revision != data.revision):
        raise ConflictError()
    wanted = payload.get("then", "") if action == "check" else action

    def chosen():
        item = integer(payload.get("item", ""), "項目を選んでください。", signed=True)
        account = integer(payload.get("account", ""), "口座を選んでください。", signed=True)
        if item not in data.item_metadata or account not in data.account_names:
            raise FormError("項目と口座を選んでください。")
        rules = _rules(data, today, item, account)
        chain = _chain(data, rules)
        if rules and not chain:
            raise FormError("この項目には毎月の決まりが2つ以上あります。下の「決まりの一覧」で変更してください。")
        return item, account, chain

    def rule():
        item, account, ids = chosen()
        id_ = ids[0] if ids else None
        if wanted == "rule" and "id" in payload:
            id_ = integer(payload["id"], "決まりを選んでください。", signed=True)
            if id_ not in ids:
                raise FormError("決まりを選んでください。")
        old = data.recurrences[id_][0] if id_ is not None else None
        weekend, on = payload.get("weekend", ""), payload.get("day", "")
        if weekend not in WEEKENDS:
            raise FormError("休みの日のときの扱いを選んでください。")
        if on != "end" and not (on.isascii() and on.isdigit() and 1 <= int(on) <= 31):
            raise FormError("毎月の日は、1〜31日か末日を選んでください。")
        number = 31 if on == "end" else int(on)
        rows = _entries(data).get((item, account), [])
        if old is None:
            ahead = [r for r in rows if _open(r, today) and r.visibility == "visible"]
            payday = int(bool(ahead) and all(r.payday for r in ahead))
        else:
            payday = old.payday
        if wanted == "from":
            since = day_value(payload.get("month", "") + "-01")
            if not today.replace(day=1) <= since <= shown_end or payload.get("align", "1") != "1":
                raise FormError("今月から計画の終わりまでの月を選んでください。")
            if old and old.cadence != "monthly":
                raise FormError("毎月の決まりを選んでください。")
            # The setting that the page shows for this month. One that has ended, or begins later, says nothing about it.
            source = next((r for i in ids if _month((r := data.recurrences[i][0]).start_on) <= _month(since)
                           <= _month(r.end_on or date.max)), None)
            yen, spec = _pricing(payload, source, since)
            new = Recurrence(item, account, since, None, "monthly", date(2000, 1, number),
                             "month_end" if on == "end" else "anchor", weekend, yen, payday, spec)
            return _revise(data, today, ids, rows, new, "align" in payload)
        yen, spec = _pricing(payload, old)
        if old is None:
            since = day_value(payload.get("since", "") + "-01")
            if since < today.replace(day=1) or since > shown_end:
                raise FormError("始める月は、今月から計画の終わりまでで選んでください。")
            new = Recurrence(item, account, since, None, "monthly", date(2000, 1, number), "", weekend, yen, payday)
        else:
            month = old.anchor_on.month if old.cadence == "yearly" else 1
            number = min(number, monthrange(2000, month)[1])
            new = replace(old, anchor_on=date(2000, month, number), weekend=weekend, amount_yen=yen)
            if payload.get("since") == "again":
                if id_ != ids[-1]:
                    raise FormError("後に決まりがあるため続けられません。")
                new = replace(new, end_on=None)
                if old.start_on == old.end_on:  # Stopped before its first payment: start in that month again.
                    new = replace(new, start_on=date.fromordinal(month_end(old.end_on).toordinal() + 1))
        new = replace(new, months=spec, day_rule="month_end" if on == "end" else "anchor")
        if old and "align" not in payload and all(getattr(old, name) == getattr(new, name) for name in ("months", "weekend", "amount_yen", "day_rule", "end_on")) \
                and old.anchor_on.day == new.anchor_on.day:
            raise FormError("変更がありません。")
        changes, counts = rule_changes(data, today, item, account, new, id_, align=payload.get("align") == "1")
        if old is None and not rows:  # A new item: the months before the chosen one are not used.
            changes += _unused(data, item, account, [month for month in _empty(data, today, item, account, rows)
                                                     if month < payload["since"]])
        return changes, counts

    def delete():
        item = integer(payload.get("item", ""), "項目を選んでください。", signed=True)
        account = None if payload.get("account") == "" else integer(
            payload.get("account", ""), "口座を選んでください。", signed=True)
        entries = _entries(data)
        accounts = {a for i, a in entries if i == item}
        accounts.update(r.account_id for r, _ in data.recurrences.values() if r.item_id == item)
        if item not in data.item_names or account not in (accounts or {None}):
            raise FormError("項目と口座を選んでください。")
        others = accounts - {account}
        rows = entries.get((item, account), [])
        visible = [r for r in rows if r.visibility == "visible"]
        records = [r for r in visible if not _open(r, today)]
        name = data.item_names[item]
        title = name if account is None else f"{name}（{data.account_names[account]}）"
        future = [r for r in visible if _open(r, today)]
        lines = []
        if wanted == "clear":
            if account is None:
                raise FormError("口座を選んでください。")
            changes, counts = stop((item, account, _rules(data, today, item, account)))
            removed = {c.row_id for c in changes if c.table == "flows"}
            for bill in data.billing:
                if bill.flow_id in removed:
                    sub = data.subscriptions[bill.subscription_id]
                    raise FormError(f"サブスク「{sub.name}」が使っています。先に、引落行との対応を外してください。")
            ahead = [r for r in future if r.id in removed]
            lines.append(f"{title}の予定 {len(ahead)}件（合計 {sum(r.forecast_yen for r in ahead):,}円）と未定の月 {len(counts['unused'])}件をなくし、決まりを停止します。")
            lines.append(f"今日までの記録 {len(records)}件は残ります。")
        else:
            if not records:
                _check_refs(data, path, today, item, rows, not others)
            amounts = {_row_month(data, r) for r in future if r.forecast_yen}
            if amounts:
                months = _spans_text(amounts)
                if action == "check":
                    return [], dict(blocked=months)
                raise FormError(f"これからの月に金額が入っているので、削除できません（{months}）。")
            if not records:
                changes = _erase(data, item, account, rows, not others)
                lines.append(f"{title}は記録がないので、完全に削除します。")
                lines.extend(f"別の口座（{data.account_names[a]}）の「{name}」は残ります。" for a in sorted(others))
            else:
                # The end belongs to the item, so every account has to be done with it.
                busy = [a for a in sorted(others) if _in_use(data, today, item, a, entries.get((item, a), []))]
                if busy:
                    names = "、".join(data.account_names[a] for a in busy)
                    reason = f"別の口座（{names}）で使っているので、「使っていない項目」に残ります。"
                    if action != "check":
                        raise FormError(reason)
                    return [], dict(shared=True, lines=[reason], cleanup=_in_use(data, today, item, account, rows))
                if not _in_use(data, today, item, account, rows):
                    lines.append("もう使っていません。過ぎた分の記録だけが残っています。")
                changes = _end_item(data, path, today, item, _rules(data, today, item, account))
                lines.append(f"過ぎた分の記録 {len(records)}件は残り、残高は変わりません。")
                if others:
                    lines.append(f"別の口座（{'、'.join(data.account_names[a] for a in sorted(others))}）の「{name}」も一緒に、一覧から消えます。")
                lines.append("一覧から消えます。「設定」で終了日を空にすると、表に戻ります。")
        if wanted != "clear":
            gone = {c.row_id for c in changes if c.table == "flows" and c.values is None}
            ahead = [r for r in data.flows if r.id in gone]
            if ahead:
                lines.append("下の行と理由も消えます。どれも残高の計算に入っていないので、残高は変わりません。")
        late = sum(r.actual_state == "pending" and r.forecast_on < today for r in records)
        if late:
            lines.append(f"過ぎた予定のうち {late}件はまだ済みにしていません。先に済みにしてください。")
        lines.append("「元に戻す」で戻せます。")
        return changes, dict(lines=lines, records=len(records), rows=_rows_text(data, ahead, account))

    def stop(target=None):
        item, account, ids = target or chosen()
        schedules = paying(data)
        since = today.replace(day=1) if target else day_value(payload.get("since", "") + "-01")
        if since < today.replace(day=1):
            raise FormError("停止する月は、今月から後で選んでください。")
        changes, counts = [], dict(changed=[], kept=[], same=0, stopped=[], old=set(), late=[], typed=[])
        if not target and ids and (data.recurrences[ids[-1]][0].end_on or date.max) < since:
            raise FormError("その月より前に、もう停止しています。")
        for i in ids:
            old, version = data.recurrences[i]
            if (old.end_on or date.max) >= since:
                fallback = today if target or len(ids) > 1 else since - timedelta(days=1)
                changes.append(Change("recurrences", _cut(old, since, fallback), i, version))
        for row in _entries(data).get((item, account), []):
            if _row_month(data, row) > _month(data.plan_end) and row.id in data.flow_occurrences:
                if data.flow_occurrences[row.id][0] in ids and outside(data, row, today):
                    changes.append(Change("flows", None, row.id, data.flow_metadata[row.id][0]))
                continue
            month = _row_month(data, row)
            if not _open(row, today) or (not target and month < _month(since)):
                continue
            link = data.flow_occurrences.get(row.id)
            if row.visibility != "visible" and not (target and link and row.visibility == "excluded"):
                continue
            if not target and link and link[0] in schedules and (link[0] not in ids or row.forecast_edited):
                counts["kept"].append(month)
                continue
            values = {"visibility": "retired" if link else "excluded"}
            if link and (target or link[0] not in schedules):
                values["forecast_edited"] = 0
            changes.append(Change("flows", values, row.id, data.flow_metadata[row.id][0]))
            if row.visibility == "visible":
                counts["stopped"].append(month)
            if row.forecast_edited:
                counts["typed"].append(month)
        # Months that are still empty are decided with it.
        rows, since = _entries(data).get((item, account), []), _month(since)
        counts["unused"] = [month for month in _unset(data, today, item, account, rows) if month >= since]
        changes += _unused(data, item, account, _empty(data, today, item, account, rows, since))
        if not changes and counts["kept"]:
            raise FormError(f"残っているのは、個別に変更した月（{_months_text(counts['kept'])}）だけです。月ごとに予定を削除してください。")
        if not changes:
            raise FormError("その月から後に、予定がありません。")
        return changes, counts

    def unused():
        """Months without an amount, one or all of them, that the item does not use."""
        item, account, _ = chosen()
        months = [month for month in _unset(data, today, item, account, _entries(data).get((item, account), []))
                  if month <= _month(shown_end)]
        if "month" in payload:
            months = [month for month in months if month == payload["month"]]
        if not months:
            raise FormError("未定の月がありません。")
        return _unused(data, item, account, months), None

    def each():
        item, account, ids = chosen()
        if ids:
            raise FormError("毎回違う項目を選んでください。")
        current = _each(data, item, account)
        on, way = payload.get("day"), payload.get("weekend")
        if on == "" and current:
            return [Change("recurrences", dict(end_on=max(today, current[1].start_on)), current[0], current[2])], None
        if way not in WEEKENDS or on not in {"end", *(str(i) for i in range(1, 32))}:
            raise FormError("基準日と休みの日の扱いを選んでください。")
        anchor = date(2000, 1, 31 if on == "end" else int(on))
        mode = "month_end" if on == "end" else "anchor"
        if current:
            values = dict(anchor_on=anchor, day_rule=mode, weekend=way)
            return [Change("recurrences", values, current[0], current[2])], None
        # The schema requires a positive amount even for a date-only rule.
        new = Recurrence(item, account, today, None, "monthly", anchor, mode, way, 1, 0, "each")
        return [Change("recurrences", asdict(new))], None

    def bundle():
        item, account, ids = chosen()
        found = None if ids else _bundle(data, today, item, account)
        if not found:
            raise FormError("1つの設定にまとめられる予定がありません。")
        new, changes, counts, dates = found
        mode, values = read_months(new.months)
        price = f"毎月{_describe(new)}・{new.amount_yen:,}円" if mode == "+" else _describe(new)
        way = "" if new.weekend == "none" else f"（{WAYS[new.weekend]}）"
        counts["notes"] = [f"{price}{way}、{months_text(new.months)}の設定になります。",
                           "今ある予定の日付と金額は変わりません。これから追加される年にも入ります。"]
        flows = {row.id: row for row in data.flows}
        for id_, month in sorted(counts.pop("moved").items(), key=lambda e: flows[e[0]].forecast_on):
            counts["notes"].append(f"{_day_text(flows[id_].forecast_on)} → {_months_text([month])}の分になります。")
        if counts["changed"]:
            counts["notes"].append(f"金額が未定の{_spans_text(counts['changed']) if mode == '+' else _months_text(counts['changed'])}に、この設定の金額が入ります。")
        if mode == "=":
            counts["notes"].append("ほかの月は「－」（予定なし）になります。")
        if new.weekend == "none" and all(moved(on, "next") == on for on in dates.values()):
            counts["notes"].append("今ある予定には、休みの日に当たる月がありません。休みの日のときは「そのままの日」にします。後で変更できます。")
        return changes, counts

    def irregular():
        _, _, ids = chosen()
        if not ids:
            raise FormError("変更がありません。")
        return [c for i in ids for c in loosen(data, today, i)], None

    def again():
        """A month that was changed or taken out: use what was typed, or the amount of every month."""
        row = next((row for row in data.flows if str(row.id) == payload.get("id")), None)
        if row is None or row.actual_state != "pending" or row.id not in data.flow_occurrences:
            raise FormError("この月は戻せません。")
        id_, key = data.flow_occurrences[row.id]
        owner = data.recurrences[id_][0]
        if payload.get("yen") is None:
            on = occurrence(owner, *nominal_month(owner, key))[1]
            values = dict(forecast_on=on, forecast_yen=monthly_amount(owner, nominal_month(owner, key)[1]), forecast_edited=0)
        else:
            values = dict(forecast_on=day_value(payload.get("day", "")), forecast_edited=1,
                          forecast_yen=amount(payload["yen"], positive=True))
        limit = shown_end
        if payload.get("yen") is None and _key_month(owner, key) <= _month(shown_end):
            limit = around(shown_end, SPAN)
        if values["forecast_yen"] is None or values["forecast_on"] is None or not today < values["forecast_on"] <= limit:
            raise FormError("日付は、明日から計画の終わりまでで入力してください。")
        return [Change("flows", dict(values, visibility="visible"), row.id, data.flow_metadata[row.id][0])], None

    builders = dict(each=(each, "recurrence-revise"), rule=(rule, "recurrence-revise"), stop=(stop, "recurrence-end"),
                    irregular=(irregular, "recurrence-revise"), unused=(unused, "row-exclude"), again=(again, "row-plan"))
    builders["bundle"] = bundle, "recurrence-revise"
    builders["clear"] = builders["delete"] = delete, "recurrence-end"
    if action == "months_seen":  # Kept beside the database: no payment changes.
        if day != today or revision != data.revision:
            raise ConflictError()
        chosen_ids = set(payload.get("ids", "").split(","))
        write_months_seen(path, months_seen(path) | {(r["id"], r["month"], r["day"]) for r in _doubtful(data, today, path)
                                                     if r["id"] in chosen_ids})
        return view(path, today, "確認しました。予定は変えていません。")
    if wanted in ("adjust", "months"):
        chosen_items = set(payload["items"].split(",")) if "items" in payload else None
        builders["adjust"] = (lambda: _adjust(data, today, chosen_items)), "recurrence-revise"
        builders["months"] = (lambda: _set_months(data, payload.get("moves", ""))), "row-plan"

        def backup(day):
            try:
                make_backup(path, day=day)
            except DatabaseError:
                raise StoreError("控えを保存できないため変更しませんでした。") from None

    builders["from"] = builders["rule"]
    if wanted == "item":
        def build():
            return build_changes(data, today, "item", None, dict(
                payload, op="item", key=payload["key"], category="other"))[0], None
        operation = "row-item"
    elif wanted in builders:
        build, operation = builders[wanted]
    else:
        raise FormError("入力内容を確認してください。")
    notices = ["保存しました。"]
    if action == "check":
        changes, counts = build()
        check_calculable(data, today, changes)
        if not counts:
            raise FormError("入力内容を確認してください。")
        if wanted == "months":
            return counts
        if wanted == "adjust":
            if changes:
                end = max(data.plan_end, *(c.values["forecast_on"] for c in changes if c.table == "flows"))
                counts["lines"][:0] = _below(data, today, end, changes)
            return counts
        if wanted in ("delete", "clear"):
            if not changes:
                return counts
            counts["lines"][-1:-1] = _below(data, today, shown_end, changes)
            return counts
        lines = counts["notes"] if wanted == "bundle" else _describe_changes(counts) + counts.get("notes", [])
        if counts.get("variable"):
            item, account, _ = chosen()
            lines += _differences(data, changes, _unset(data, today, item, account, _entries(data).get((item, account), [])))
        lines += _below(data, today, shown_end, changes)
        return dict(lines=lines, kept=len(counts["kept"]), limited=counts.get("limited", False))

    def prepare():
        if day != today or revision != data.revision:
            raise ConflictError()
        try:
            changes, _ = build()
            if wanted == "rule" and not changes:
                raise FormError("変更がありません。")
            if wanted == "adjust" and not changes:
                raise FormError("変更する予定はありません。")
            waiting = check_calculable(data, today, changes)
        except FormError as error:
            raise StoreError(str(error)) from None
        for entry in waiting:
            notices.append(f"{data.account_names[entry.account_id]} {entry.on_date} の残高のずれ {entry.current:+,}円")
        return changes

    save_operation(operation, prepare, path=path, today=fixed_day, expected_day=day, expected_revision=revision,
                   request_key=payload["key"], before_write=backup, request_payload=["items", payload])
    return view(path, today, " ".join(notices))


def _cut(rule, since, fallback):
    if rule.start_on < since:
        return dict(end_on=since - timedelta(days=1))
    while next(occurrences(replace(rule, start_on=fallback, end_on=fallback), date.max), None):
        fallback -= timedelta(days=1)
    return dict(start_on=fallback, end_on=fallback)


def _revise(data, today, ids, rows, rule, align):
    first = _month(rule.start_on)
    item, account = rule.item_id, rule.account_id
    groups = defaultdict(list)
    others = set(_rules(data, today, item, account)) - set(ids)
    for row in rows:
        if data.flow_occurrences.get(row.id, (None,))[0] not in others:
            groups[_row_month(data, row)].append(row)
    end = data.recurrences[ids[-1]][0].end_on if ids else None
    if end:
        end = month_end(end)
    if not ids and groups:  # An item that was never used has no months that are left out on purpose.
        used = set(_unset(data, today, item, account, rows))
        used.update(m for m, group in groups.items() if any(r.visibility == "visible" for r in group))
        last = max([first, *(m for m in used if m <= _month(data.plan_end))])
        if last < _month(data.plan_end):
            end = month_end(date.fromisoformat(last + "-01"))
    if end and end < rule.start_on:
        end = month_end(rule.start_on)
    rule = replace(rule, end_on=None if align else end)
    counts = dict(changed=[], kept=[], stopped=[], old=set(), late=[], typed=[], notes=[], outside=[], later=not ids)
    counts["variable"] = bool(rule.months or any(data.recurrences[i][0].months for i in ids))
    changes = []
    target = None
    for i in ids:
        old, version = data.recurrences[i]
        if (old.end_on or date.max) < rule.start_on:
            continue
        if _month(old.start_on) == first:
            target = i
            values = asdict(rule)
        else:
            values = _cut(old, rule.start_on, today)
            if old.start_on > rule.start_on:
                label = _months_text([_month(old.start_on)])
                price = months_text(old.months) if old.months else f"{old.amount_yen:,}円"
                counts["notes"].append(f"{label}からの {price} も置き換わります。")
        changes.append(Change("recurrences", values, i, version))
    if target is None:
        changes.append(Change("recurrences", asdict(rule)))
    if end and end < date.max:
        counts["limited"] = True
        after = _months_text([_month(month_end(end) + timedelta(days=1))])
        counts["notes"].append(f"{after}から後の使わない月にも、予定が入ります。" if align
                               else f"{after}から後は使わない月なので、変えません。")
    changes.extend(Change("flows", None, r.id, data.flow_metadata[r.id][0]) for r in rows
                   if outside(data, r, today) and data.flow_occurrences[r.id][0] in ids)
    _revise_rows(data, today, groups, rule, target, align, changes, counts)
    return changes, counts


def _revise_rows(data, today, groups, rule, target, align, changes, counts):
    first = _month(rule.start_on)
    owner = next(a for a in data.accounts if a.id == rule.account_id)
    kind, begins, ends = data.item_metadata[rule.item_id]
    lower = max(begins, owner.active_from, today + timedelta(days=1))
    upper = min(ends or date.max, owner.active_to or date.max)
    dates = _payments(data, rule)
    if first not in dates or not lower <= dates[first] <= upper:
        raise FormError("日付は、明日から計画の終わりまでで入力してください。")
    for month, on in dates.items():
        group = groups[month]
        live = [r for r in group if r.visibility == "visible"]
        if not lower <= on <= upper:
            if live and _open(live[0], today):
                counts["outside"].append(month)
            continue
        reserved = next((r for r in group if target and data.flow_occurrences.get(r.id) == (target, month)), None)
        if len(live) > 1:
            _detach_payments(data, (r for r in live if r != reserved), today, changes)
            _skip_month(data, rule, target, month, on, reserved, changes, counts)
            continue
        row = next(iter(live), reserved or next(iter(group), None))
        if row and not _open(row, today):
            if month == first:
                raise FormError("今日までの分と、済んだ月は変更できません。")
            continue
        if reserved and reserved != row:
            if not _open(reserved, today):
                raise FormError("今日までの分と、済んだ月は変更できません。")
            # Free the key before attaching the visible row. Undo runs in reverse.
            changes.append(Change("flows", dict(origin="manual", schedule_id=None, occurrence_key=None, visibility="excluded"),
                                  reserved.id, data.flow_metadata[reserved.id][0]))
        values = dict(origin="recurring", occurrence_key=month)
        if target is not None:
            values["schedule_id"] = target
        if row and month != first and not align and (
                row.forecast_edited or row.visibility != "visible" or row.id not in data.flow_occurrences):
            counts["kept"].append(month)
            if row.visibility == "visible":
                values["forecast_edited"] = 1
            elif row.visibility == "retired":
                values["visibility"] = "excluded"
        else:
            values.update(forecast_on=on, forecast_yen=monthly_amount(rule, int(month[5:])), forecast_edited=0, visibility="visible")
            if not row or row.visibility != "visible" or row.forecast_on != on or row.forecast_yen != monthly_amount(rule, int(month[5:])):
                counts["changed"].append(month)
        if row:
            changes.append(Change("flows", values, row.id, data.flow_metadata[row.id][0]))
        else:
            values.update(month=month, kind=kind, account_id=rule.account_id, item_id=rule.item_id, payday=rule.payday)
            changes.append(Change("flows", values))
    if not rule.months.startswith("="):
        return
    for month, group in groups.items():  # Nothing is paid in the other months any more.
        if month in dates or not first <= month <= _month(min(rule.end_on or date.max, data.plan_end)):
            continue
        if sum(r.visibility == "visible" for r in group) > 1:
            _detach_payments(data, group, today, changes)
            counts.setdefault("multiple", set()).add(month)
            continue
        for row in group:
            if not _open(row, today) or row.visibility != "visible":
                continue
            linked = row.id in data.flow_occurrences
            if (row.forecast_edited or not linked) and not align:
                counts["kept"].append(month)
                continue
            changes.append(Change("flows", dict(visibility="retired" if linked else "excluded", forecast_edited=0),
                                  row.id, data.flow_metadata[row.id][0]))
            counts["stopped"].append(month)


def _below(data, today, end, changes):
    def negative(rows):
        plan = calculate(data.accounts, tuple(rows), data.adjustments, today=today, display_start=today, plan_end=end)
        return {(on, i): cell.balance.yen for on, cells in plan.cells.items() for i, cell in cells.items()
                if on >= today and (cell.balance.yen or 0) < 0}

    flows = {r.id: r for r in data.flows}
    before = negative(flows.values())
    next_id = max(flows, default=0) + 1
    for change in changes:
        if change.table != "flows":
            continue
        if change.values is None:
            del flows[change.row_id]
            continue
        values = {k: v for k, v in change.values.items() if k in Flow.__dataclass_fields__}
        if change.row_id is None:
            flows[next_id] = Flow(id=next_id, **values)
            next_id += 1
        else:
            flows[change.row_id] = replace(flows[change.row_id], **values)
    after = negative(flows.values())
    days = defaultdict(list)
    for on, i in sorted(after.keys() - before.keys()):
        days[i].append(on)
    return [f"{data.account_names[i]}で新しく0円を下回る日は{len(found)}日です。"
            f"最初は{found[0].year}年{found[0].month}月{found[0].day}日、{after[found[0], i]:,}円です。" for i, found in days.items()]
