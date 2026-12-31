"""Plan occurrence changes without writing to the database."""

from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date

from .loading import Recurrence
from .store import Change, NotFoundError, StoreError
from .workdays import SPAN, around, moved


ACTIONS = ("追加", "更新", "終了", "復帰", "維持")


def write_months(mode, amounts):
    if mode in ("", "each") and not amounts:
        return mode
    if mode not in ("+", "=") or not amounts or any(
            type(m) is not int or not 1 <= m <= 12 or type(v) is not int or v < 1 for m, v in amounts.items()):
        raise ValueError
    return mode + ",".join(f"{m}:{v}" for m, v in sorted(amounts.items()))


def read_months(text, cadence="monthly"):
    if text == "":
        return "", {}
    if cadence != "monthly" or not isinstance(text, str):
        raise ValueError
    if text == "each":
        return text, {}
    amounts = {int(m): int(v) for m, v in (pair.split(":") for pair in text[1:].split(","))}
    if write_months(text[0], amounts) != text:
        raise ValueError
    return text[0], amounts


def months_text(text):
    mode, values = read_months(text)
    if not values:
        return "日だけ" if mode else "毎月同じ"
    label = "毎月＋加算" if mode == "+" else "決めた月だけ"
    return label + "（" + "・".join(f"{m}月 {v:,}円" for m, v in values.items()) + "）"


def amount(rule, month):
    if not rule.months:
        return rule.amount_yen
    mode, amounts = read_months(rule.months, rule.cadence)
    return rule.amount_yen + amounts.get(month, 0) if mode == "+" else amounts.get(month)


def month_end(on):
    return on.replace(day=monthrange(on.year, on.month)[1])


def occurrence(rule, year, month):
    """Return the nominal and adjusted dates. The key belongs to the nominal date."""
    last = monthrange(year, month)[1]
    nominal = date(year, month, last if rule.day_rule == "month_end" else min(last, rule.anchor_on.day))
    return nominal, moved(nominal, rule.weekend)


def paying(data):
    return {i: pair for i, pair in data.recurrences.items() if pair[0].months != "each"}


def occurrences(rule, through, *, since=date.min):
    if rule.months == "each" or since > through:
        return
    # A payment that moves off a holiday can cross the requested date range or its calendar year.
    lo, hi = around(since, -SPAN), around(through, SPAN)
    start = max(rule.start_on, lo)
    end = min(rule.end_on or date.max, hi)
    if start > end:
        return
    if rule.cadence == "yearly":
        months = ((year, rule.anchor_on.month) for year in range(start.year, end.year + 1))
    else:
        months = ((ordinal // 12, ordinal % 12 + 1)
                  for ordinal in range(start.year * 12 + start.month - 1, end.year * 12 + end.month))
    for year, month in months:
        if amount(rule, month) is None:
            continue
        nominal, adjusted = occurrence(rule, year, month)
        if start <= nominal <= end and adjusted is not None and since <= adjusted <= through:
            key = f"{year:04d}" if rule.cadence == "yearly" else f"{year:04d}-{month:02d}"
            yield key, adjusted


def key_month(rule, key):
    return "%04d-%02d" % nominal_month(rule, key)


def row_month(data, row):
    return str(row.actual_on or row.forecast_on)[:7] if row.kind == "transfer" else row.month


def payments(data, rule):
    through = around(data.plan_end, SPAN)
    last = str(data.plan_end)[:7]
    return {k: on for k, on in occurrences(rule, through) if key_month(rule, k) <= last}


def outside(data, row, today):
    return (row.id in data.flow_occurrences and row_month(data, row) > str(data.plan_end)[:7]
            and row.actual_state == "pending" and row.forecast_on > today
            and not row.forecast_edited and row.visibility != "excluded")


def active(data, rule, on):
    owner = next(a for a in data.accounts if a.id == rule.account_id)
    _, begins, ends = data.item_metadata[rule.item_id]
    return max(begins, owner.active_from) <= on <= min(ends or date.max, owner.active_to or date.max)


def compatible(rule, start, end):
    return next(occurrences(rule, end or date.max, since=start), None) is not None


@dataclass(frozen=True)
class Effect:
    schedule_id: int | None
    key: str
    row_id: int | None
    action: str
    reason: str
    before_on: date | None
    after_on: date | None
    before_yen: int | None
    after_yen: int | None


@dataclass
class Preview:
    plan_end: date
    changes: list[Change] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    duplicates: list[int] = field(default_factory=list)
    overlaps: list[tuple] = field(default_factory=list)
    past: int = 0
    inactive: int = 0


def preview_changes(data, today, operation, schedule_id=None, rule: Recurrence | None = None,
                    *, selected=()):
    result = Preview(data.plan_end)
    if operation == "new":
        result.changes.append(Change("recurrences", asdict(rule)))
        schedules = {None: rule}
    else:
        if schedule_id not in paying(data):
            raise NotFoundError()
        old, version = data.recurrences[schedule_id]
        rule = rule or old
        if rule.cadence != old.cadence:
            raise StoreError("頻度を変える場合は旧定期を終了して新しく登録してください。")
        changed_rule = {name: value for name, value in asdict(rule).items() if value != getattr(old, name)}
        if changed_rule:
            result.changes.append(Change("recurrences", changed_rule, schedule_id, version))
        schedules = {schedule_id: rule}

    existing = defaultdict(dict)
    accounts = {account.id: account for account in data.accounts}
    for row in data.flows:
        link = data.flow_occurrences.get(row.id)
        if link:
            id_, key = link
            existing[id_][key] = row

    available_exclusions = set()
    additions = []
    for id_, schedule in schedules.items():
        rows = existing[id_]
        wanted = payments(data, schedule)
        account = accounts[schedule.account_id]
        kind, item_start, item_end = data.item_metadata[schedule.item_id]

        valid_from = max(account.active_from, item_start)
        valid_to = min(account.active_to or date.max, item_end or date.max)

        def valid(on):
            return on is not None and valid_from <= on <= valid_to

        def values(key, on):
            return dict(month=key_month(schedule, key), kind=kind, account_id=account.id, item_id=schedule.item_id,
                        forecast_on=on, forecast_yen=amount(schedule, nominal_month(schedule, key)[1]), payday=schedule.payday)

        def record(key, row, action, reason, updated=None):
            updated = updated or {}
            result.effects.append(Effect(
                id_, key, row.id if row else None, action, reason,
                row.forecast_on if row else None, updated.get("forecast_on", row.forecast_on if row else None),
                row.forecast_yen if row else None, updated.get("forecast_yen", row.forecast_yen if row else None),
            ))
            if row is not None and updated:
                result.changes.append(Change("flows", updated, row.id, data.flow_metadata[row.id][0]))

        if operation in {"revise", "end"}:
            for key, row in rows.items():
                on = wanted.get(key)
                if outside(data, row, today):
                    record(key, row, "終了", "定期の期間外")
                    result.changes.append(Change("flows", None, row.id, data.flow_metadata[row.id][0]))
                    continue
                in_schedule = key in wanted
                can_exclude = (operation == "end" and (not in_schedule or row.forecast_on > schedule.end_on)
                               and row.forecast_edited
                               and row.forecast_on > today and row.actual_state == "pending"
                               and row.visibility == "visible")
                if can_exclude:
                    available_exclusions.add(row.id)
                if can_exclude and row.id in selected:
                    record(key, row, "終了", "個別編集した回を選択して削除", {"visibility": "excluded"})
                elif row.visibility == "excluded":
                    record(key, row, "維持", "削除済み")
                elif row.actual_state != "pending":
                    record(key, row, "維持", "実績確定済み")
                elif row.forecast_edited:
                    record(key, row, "維持", "個別編集済み")
                elif row.forecast_on <= today:
                    record(key, row, "維持", "現在の予測日が今日以前")
                elif in_schedule and on is not None and on <= today:
                    record(key, row, "維持", "新しい予測日が今日以前")
                elif not in_schedule or not valid(on):
                    reason = "定期の期間外" if not in_schedule else "口座・項目の有効期間外"
                    if row.visibility == "retired":
                        record(key, row, "維持", "終了済み（" + reason + "）")
                    else:
                        record(key, row, "終了", reason, {"visibility": "retired"})
                elif row.visibility == "retired":
                    record(key, row, "復帰", "対象期間に戻った回", dict(values(key, on), visibility="visible"))
                else:
                    updated = {name: value for name, value in values(key, on).items()
                               if value != (data.flow_item_ids[row.id] if name == "item_id" else getattr(row, name))}
                    if "kind" in updated:
                        updated["month"] = key_month(schedule, key)
                    record(key, row, "更新" if updated else "維持",
                           "定期の設定変更" if updated else "変更なし", updated)

        for key, on in wanted.items():
            if key in rows:
                continue
            if not valid(on):
                if on >= today:
                    result.inactive += 1
                continue
            if on < today:
                result.past += 1
                if operation != "past":
                    continue
            elif operation == "past":
                continue
            created = dict(values(key, on), origin="recurring", occurrence_key=key)
            if id_ is not None:
                created["schedule_id"] = id_
            result.changes.append(Change("flows", created))
            record(key, None, "追加", "過去の未生成回" if on < today else "未生成の発生キー", created)
            additions.append((id_, schedule, key, on))

    if set(selected) - available_exclusions:
        raise StoreError("削除できる個別編集の回を選んでください。")
    if operation in {"new", "revise"}:
        result.duplicates = duplicate_schedules(data, today, schedule_id, rule)
    result.overlaps = find_overlaps(data, result.changes, additions, result.plan_end)
    return result


def duplicate_schedules(data, today, schedule_id, rule):
    def signature(entry):
        return (entry.item_id, entry.account_id, entry.cadence, entry.day_rule, entry.weekend,
                entry.anchor_on.month if entry.cadence == "yearly" else None,
                entry.anchor_on.day if entry.day_rule == "anchor" else None, tuple(amount(entry, m) for m in range(1, 13)))

    return [id_ for id_, (other, _) in paying(data).items()
            if id_ != schedule_id and signature(other) == signature(rule)
            and max(today, rule.start_on, other.start_on)
            <= min(rule.end_on or date.max, other.end_on or date.max)]


def nominal_month(rule, key):
    return int(key[:4]), rule.anchor_on.month if rule.cadence == "yearly" else int(key[5:])


def find_overlaps(data, changes, additions, through):
    """Match the same account, item and month when the compared cadences differ."""
    if not additions:
        return []
    updated = {change.row_id: change.values for change in changes
               if change.table == "flows" and change.row_id is not None}
    by_month = defaultdict(list)

    for row in data.flows:
        link = data.flow_occurrences.get(row.id)
        if not link:
            continue
        id_, key = link
        change = updated.get(row.id, {})
        if change is None:
            continue
        on = change.get("forecast_on", row.actual_on or row.forecast_on)
        if change.get("visibility", row.visibility) != "visible" or on > through or row.actual_state == "none":
            continue
        rule = data.recurrences[id_][0]
        item = change.get("item_id", data.flow_item_ids[row.id])
        account = change.get("account_id", row.account_id)
        month = change.get("month", row.month)
        by_month[account, item, month, rule.cadence].append((id_, row.id, key, on))

    overlaps = []
    for id_, rule, key, on in additions:
        other = "yearly" if rule.cadence == "monthly" else "monthly"
        month = key_month(rule, key)
        matches = by_month[rule.account_id, rule.item_id, month, other]
        by_month[rule.account_id, rule.item_id, month, rule.cadence].append((id_, None, key, on))
        for other_id, row_id, other_key, other_on in matches:
            overlaps.append((id_, key, on, other_id, row_id, other_key, other_on))
    return overlaps


def discrepancies(data, today, pairs, untouched=()):
    """What does not fit the rules. A row in untouched may stay on another day; that a payment is missing counts as ever."""
    errors = Counter()
    expected = {}
    rows = defaultdict(list)
    for row in data.flows:
        link = data.flow_occurrences.get(row.id)
        if link and row.visibility != "retired":
            rows[link].append(row)
    for id_, (rule, _) in paying(data).items():
        if (rule.item_id, rule.account_id) not in pairs:
            continue
        wanted = expected[id_] = payments(data, rule)
        for key, on in wanted.items():
            if on > today and active(data, rule, on) and (id_, key) not in rows:
                errors[id_, key_month(rule, key), "missing"] += 1
    for (id_, key), group in rows.items():
        rule = data.recurrences[id_][0]
        if id_ not in expected or not group:
            continue
        month = key_month(rule, key)
        if len(group) > 1:
            errors[id_, month, "duplicate"] += len(group) - 1
        on = expected[id_].get(key)
        for row in group:
            if (row.id in untouched or row.visibility != "visible" or row.forecast_edited or row.actual_state != "pending"
                    or row.forecast_on <= today):
                continue
            if on is None:
                errors[id_, month, "stale"] += 1
            elif on > today and active(data, rule, on):
                if row.forecast_on != on:
                    errors[id_, month, "date"] += 1
                if row.forecast_yen != amount(rule, int(month[5:])):
                    errors[id_, month, "amount"] += 1
    return errors


def compare(before, after, today, pairs, untouched=()):
    if discrepancies(after, today, pairs, untouched) - discrepancies(before, today, pairs):
        raise StoreError("決まりの払いの照合が合いません。何も変えていません。")
