"""Validate master-data edits and compare the existing calculation before saving."""

from dataclasses import asdict, dataclass, field, replace
from datetime import date
import hashlib
import json
from uuid import uuid4

from . import Account, calculate
from .recurrences import paying, occurrences
from .reconciliation import observation_plan, pending
from .store import Change, name_key
from .web_edit import CATEGORIES, FormError, item_category, active, amount, day_value, flow_label
from .web_view import balance_text, yen

FIELDS = {"snapshot", "key", "step", "confirmed", "name", "active_from", "active_to",
          "floor_yen", "planning", "opening_on", "opening_yen", "category", "review"}


@dataclass
class Review:
    change: Change | None = None
    fields: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    balances: list = field(default_factory=list)
    living: list = field(default_factory=list)
    observations: list = field(default_factory=list)
    floor: tuple | None = None
    closing: str | None = None
    transfer: str | None = None
    negative_floor: bool = False

    @property
    def needs_confirmation(self):
        return self.change and (len(self.fields) != 1 or self.fields[0][0] != "名称")


def form_values(data, today, family, row_id):
    values = dict(snapshot=f"{today}:{data.revision}", key=uuid4().hex)
    if family == "item":
        _, _, end = data.item_metadata[row_id]
        return values | dict(name=data.item_names[row_id], active_to=end or "",
                             category=data.item_categories[row_id])
    account = next((a for a in data.accounts if a.id == row_id), Account(0, today))
    return values | dict(name=data.account_names.get(row_id, ""), active_from=account.active_from,
                         active_to=account.active_to or "", floor_yen=account.floor_yen,
                         planning=str(account.planning), opening_on=account.opening_on or "",
                         opening_yen=account.opening_yen if account.opening_yen is not None else "")


def optional_day(form, name):
    return day_value(form[name]) if form.get(name) else None


def flag(form, name):
    if form.get(name) not in {"0", "1"}:
        raise FormError("選択肢を指定してください。")
    return int(form[name])


def period_blockers(data, family, row_id, start, end, old_start, old_end):
    closing = family == "account" and end is not None and (old_end is None or end < old_end)
    blockers = []

    def outside(on, *, inclusive_closure=False):
        return not active(on, start, end) or (inclusive_closure and closing and on == end)

    for row in data.flows:
        matches = (row_id in (row.account_id, row.to_account_id) if family == "account"
                   else data.flow_item_ids.get(row.id) == row_id)
        if matches:
            for label, on in (("予測", row.forecast_on), ("実績", row.actual_on)):
                if on and outside(on, inclusive_closure=True):
                    blockers.append((f"行 {row.id} {flow_label(data, row)} · {label} {on}（日付か参照先を変更）",
                                     str(row.id)))
    if family == "account":
        for adjustment in data.adjustments:
            if adjustment.account_id == row_id and outside(adjustment.on_date):
                on = adjustment.on_date
                blockers.append((f"調整 {on}（残高合わせで取り消す）", f"balance:{row_id}:{on}"))
    accounts = {a.id: a for a in data.accounts}
    for schedule_id, (rule, _) in paying(data).items():
        if (rule.account_id if family == "account" else rule.item_id) != row_id:
            continue
        if family == "account":
            _, other_start, other_end = data.item_metadata[rule.item_id]
        else:
            other = accounts[rule.account_id]
            other_start, other_end = other.active_from, other.active_to
        lo = max(old_start, other_start)
        hi = min(old_end or date.max, other_end or date.max)
        ranges = []
        if lo < start:
            ranges.append((lo, min(hi, date.fromordinal(start.toordinal() - 1))))
        if end is not None and (closing or end < hi):
            first = end if closing else date.fromordinal(end.toordinal() + 1)
            ranges.append((max(lo, start, first), hi))
        for first, last in ranges:
            # List concrete dates through the plan and identify the first remaining future occurrence.
            for key, on in occurrences(rule, last, since=first):
                later = on > data.plan_end
                prefix = "計画末より後の最初の回 " if later else ""
                blockers.append((f"定期 {schedule_id} · {prefix}{on}（{key}、定期を改訂・終了）",
                                 f"recurrences/{schedule_id}"))
                if later:
                    break
    return blockers


def review_edit(data, today, family, row_id, form):
    names = data.account_names if family == "account" else data.item_names
    old_name = names.get(row_id)
    name = form.get("name", "")
    if name != old_name:
        name = name.strip()
        limit = 40 if family == "account" else 200
        if not name_key(name) or len(name) > limit or "\n" in name:
            raise FormError(f"名称は1〜{limit}文字の1行で入力してください。")
    end = optional_day(form, "active_to")
    if family == "item":
        kind, start, old_end = data.item_metadata[row_id]
        old_card, version = data.item_settings[row_id]
        category = item_category(kind, form.get("category", data.item_categories[row_id]))
        old = dict(name=data.item_names[row_id], active_to=old_end, card_code=old_card, category=data.item_categories[row_id])
        values = dict(name=name, active_to=end, category=category,
                      card_code=(old_card or "manual-" + form["key"]) if category == "card" else None)
        labels = dict(name="名称", active_to="終了日", card_code="カードの引落", category="項目の種類")
    else:
        account = next((a for a in data.accounts if a.id == row_id), None)
        if name != old_name and any(id_ != row_id and name_key(name) == name_key(other)
                                         for id_, other in names.items()):
            raise FormError("同じ名称の口座が登録済みです。")
        start = day_value(form.get("active_from", ""))
        opening_on = optional_day(form, "opening_on")
        opening_amount = form.get("opening_yen", "").strip()
        if bool(opening_on) != bool(opening_amount):
            raise FormError("期首の日付と金額は両方入力するか、両方空欄にしてください。")
        values = dict(name=name, active_from=start, active_to=end,
                      floor_yen=amount(form.get("floor_yen", ""), signed=True), planning=flag(form, "planning"),
                      opening_on=opening_on, opening_yen=amount(opening_amount, signed=True) if opening_on else None)
        old = ({field: data.account_names[row_id] if field == "name" else getattr(account, field)
                for field in values} if account else {})
        labels = dict(name="名称", active_from="開始日", active_to="終了日", floor_yen="下限",
                      planning="計画対象", opening_on="期首日", opening_yen="期首金額")
        old_end = account.active_to if account else None
        version = data.account_versions.get(row_id)
    if end is not None and end < start:
        raise FormError("終了日は開始日以降にしてください。")
    changed = {key: value for key, value in values.items() if not old or old[key] != value}
    review = Review()
    if not changed:
        return review
    if row_id is not None and (start > old.get("active_from", start)
                                or (end is not None and (old_end is None or end < old_end))):
        review.blockers = period_blockers(data, family, row_id, start, end,
                                          old.get("active_from", start), old_end)

    if family == "account" and opening_on and not active(opening_on, start, end):
        review.blockers.append((f"期首日 {opening_on}（口座の有効期間内に変更）", None))
    if family == "account" and row_id is not None and opening_on and (
        account.opening_on is None or opening_on > account.opening_on
    ):
        for row in data.flows:
            on = row.actual_on or row.forecast_on
            yen = row.actual_yen if row.actual_on else row.forecast_yen
            if (row.visibility == "visible" and yen and row_id in (row.account_id, row.to_account_id)
                    and (account.opening_on or date.min) <= on < opening_on):
                review.blockers.append((f"期首より前の計上行 {on} · {flow_label(data, row)}", str(row.id)))
        for account_id, on in data.observation_records:
            if account_id == row_id and (account.opening_on or date.min) <= on < opening_on:
                review.blockers.append((f"期首より前の調整 {on}", f"balance:{row_id}:{on}"))
    review.fields = [(labels[key], CATEGORIES[old[key]], CATEGORIES[value]) if key == "category" else
                     (labels[key], old.get(key), value) if key != "card_code" else
                     (labels[key], "あり" if old.get(key) else "なし", "あり" if value else "なし")
                     for key, value in changed.items()]
    if review.blockers:
        return review

    stored = changed if row_id is not None else dict(changed, code="manual-" + form["key"])
    review.change = Change("accounts" if family == "account" else "items", stored, row_id, version)
    if family == "account" and review.needs_confirmation:
        review.negative_floor = values["floor_yen"] < 0
        # A temporary ID avoids colliding with existing references during calculation.
        proposed_id = min(data.account_names, default=0) - 1 if row_id is None else row_id
        updated = Account(proposed_id, **{key: val for key, val in values.items() if key != "name"})
        accounts = (data.accounts + (updated,) if account is None else
                    tuple(updated if a.id == row_id else a for a in data.accounts))
        compare_account(data, replace(data, accounts=accounts), today, account, updated, changed, review)
    return review


def balance_label(balance):
    return yen(balance.yen) if balance.yen is not None else balance_text(balance)


def balance_ranges(rows):
    ranges = []
    for on, before, after in rows:
        if before == after:
            continue
        difference = after.yen - before.yen if before.yen is not None and after.yen is not None else None
        values = balance_label(before), balance_label(after), difference
        if ranges and ranges[-1][1].toordinal() + 1 == on.toordinal() and ranges[-1][2:] == values:
            first, _, *_ = ranges[-1]
            ranges[-1] = (first, on, *values)
        else:
            ranges.append((on, on, *values))
    return ranges


def compare_account(data, proposed, today, old, updated, changed, review):
    closing = updated.active_to if "active_to" in changed else None
    openings = [on for on in (old.opening_on if old else None, updated.opening_on) if on is not None]
    start = min(today, data.plan_end, closing or date.max, *openings)
    if "planning" in changed or "active_from" in changed:
        # Include the dates of actual records without expanding a period with no history into daily cells.
        start = min(start, min((on for row in data.flows for on in (row.forecast_on, row.actual_on)
                                if on is not None), default=start))
    end = max(data.plan_end, closing or date.min, *openings)
    if closing and closing != date.max:
        end = max(end, date.fromordinal(closing.toordinal() + 1))
    before = observation_plan(data, today, start=start, end=end)
    after = observation_plan(proposed, today, start=start, end=end)
    if "opening_on" in changed or "opening_yen" in changed:
        review.balances = balance_ranges(
            (on, before.cells[on][old.id].balance, cells[updated.id].balance)
            for on, cells in after.cells.items()
        ) if old else []
        for account_id, on in sorted(data.observation_records, key=lambda key: (key[1], key[0])):
            if account_id == updated.id:
                a = before.cells[on][account_id].observation_difference_yen
                b = after.cells[on][account_id].observation_difference_yen
                if a != b:
                    review.observations.append((on, a, b))
    if "planning" in changed or "active_to" in changed or "active_from" in changed:
        review.living = balance_ranges((on, before.living_funds[on], balance)
                                       for on, balance in after.living_funds.items())
    if "floor_yen" in changed:
        old_days = set(before.below_floor[old.id]) if old else set()
        new_days = set(after.below_floor[updated.id])
        review.floor = len(old_days), len(new_days), len(new_days - old_days), len(old_days - new_days)

    if closing is not None:
        balance = after.cells[closing][updated.id].balance
        review.closing = balance_label(balance)
        if old and balance.yen and closing > updated.active_from:
            # Use a date before closure so the hand-entered transfer can coexist with the closing guard.
            on = min(data.plan_end, date.fromordinal(closing.toordinal() - 1))
            other = next((a.id for a in data.accounts if a.id != old.id and active(on, a.active_from, a.active_to)), None)
            if other is not None and active(on, updated.active_from, updated.active_to) and abs(balance.yen) < 2**63:
                source, destination = (old.id, other) if balance.yen > 0 else (other, old.id)
                review.transfer = f"transfer:{source}:{destination}:{on}:{abs(balance.yen)}"
        if balance.yen and not review.transfer:
            review.transfer = "transfer"


def fingerprint(review):
    return hashlib.sha256(json.dumps(asdict(review), default=str, separators=(",", ":")).encode()).hexdigest()


def closed_balances(data, today):
    closed = [a for a in data.accounts if a.active_to is not None and a.active_to < today]
    if not closed:
        return {}
    plan = calculate(data.accounts, data.flows, data.adjustments, today=today,
                     display_start=min(a.active_to for a in closed),
                     plan_end=max(a.active_to for a in closed))
    return {a.id: balance_label(plan.cells[a.active_to][a.id].balance) for a in closed}
