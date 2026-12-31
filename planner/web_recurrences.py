"""Form parsing and display context for recurring income and expenses."""

from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from hashlib import sha256
from uuid import uuid4

from .loading import Recurrence
from .recurrences import ACTIONS, compatible, nominal_month, occurrence, preview_changes
from .web_edit import FormError, amount, day_value, integer


CADENCES = {"monthly": "毎月", "yearly": "毎年"}
DAY_RULES = {"anchor": "基準日", "month_end": "月末日"}
WEEKENDS = {"none": "調整なし", "previous": "前の営業日", "next": "後の営業日"}
FIELDS = frozenset({
    "snapshot", "key", "step", "confirmed", "fingerprint", "account_id", "item_id",
    "start_on", "end_on", "cadence", "anchor_on", "day_rule", "weekend", "amount_yen",
    "payday", "selected", "separate",
})


def parse_rule(form, old=None):
    start = day_value(form.get("start_on", ""))
    end = day_value(form["end_on"]) if form.get("end_on") else None
    cadence = form.get("cadence", old.cadence if old else "")
    day_rule, weekend = form.get("day_rule"), form.get("weekend")
    payday = form.get("payday", "0")
    if cadence not in CADENCES or day_rule not in DAY_RULES or weekend not in WEEKENDS or payday not in {"0", "1"}:
        raise FormError("頻度・日付の規則・休みの日のとき・給料日の印を確認してください。")
    if end is not None and end < start:
        raise FormError("終了日は開始日以降にしてください。")
    return Recurrence(
        integer(form.get("item_id", ""), "項目を選んでください。", signed=True),
        integer(form.get("account_id", ""), "口座を選んでください。", signed=True),
        start, end, cadence, day_value(form.get("anchor_on", "")), day_rule, weekend,
        old.amount_yen if old and old.months.startswith("=") else amount(form.get("amount_yen", ""), positive=True),
        int(payday), old.months if old else "",
    )


def build_preview(data, today, operation, schedule_id, form):
    old = data.recurrences[schedule_id][0] if schedule_id is not None else None
    rule = None
    selections = form.get("selected", [])
    selected = {integer(row_id, "個別回の指定が無効です。", signed=True) for row_id in selections}
    if (operation != "end" and selected) or len(selections) != len(selected):
        raise FormError("個別回の選択が無効です。")
    if operation == "end":
        end = day_value(form.get("end_on", ""))
        if end < old.start_on:
            raise FormError("終了日は開始日以降にしてください。")
        if old.end_on is not None and end > old.end_on:
            raise FormError("終了日を延ばす場合は定期の改訂を使ってください。")
        rule = replace(old, end_on=end)
    elif operation in {"new", "revise"}:
        rule = parse_rule(form, old)
        if old and (rule.end_on is not None and (old.end_on is None or rule.end_on < old.end_on)):
            raise FormError("終了日の設定・短縮は「定期を終了」から行ってください。")
        account = next((account for account in data.accounts if account.id == rule.account_id), None)
        item = data.item_metadata.get(rule.item_id)
        if account is None or item is None:
            raise FormError("口座と項目を選んでください。")
        if rule.payday and item[0] != "income":
            raise FormError("給料日の印は収入の項目にのみ付けられます。")
        start = max(account.active_from, item[1])
        # The schedule's end applies before weekday adjustment. Master periods apply after it.
        end = min(account.active_to or date.max, item[2] or date.max)
        if not compatible(rule, start, end):
            raise FormError("口座・項目がともに有効な発生日がありません。")

    return preview_changes(data, today, operation, schedule_id, rule, selected=selected)


def requires_separate(preview, form):
    return bool(preview.duplicates or preview.overlaps) and form.get("separate") != "1"


def fingerprint(preview, affected):
    # Bind both the writes and the displayed impact to the confirmation.
    return sha256(repr((preview, affected)).encode("utf-8")).hexdigest()


def form_context(data, today, operation, schedule_id, form):
    old = data.recurrences[schedule_id][0] if schedule_id is not None else None
    if form is None:
        form = dict(snapshot=f"{today}:{data.revision}", key=uuid4().hex)
        if operation in {"new", "revise"}:
            rule = old or Recurrence(0, 0, today, None, "monthly", today, "anchor", "none", 0, 0)
            form.update({name: str(value) if value is not None else "" for name, value in asdict(rule).items()})
            if old is None:
                form.update(account_id="", item_id="", amount_yen="")
        elif operation == "end":
            form["end_on"] = str(old.end_on or max(today, old.start_on))
    accounts, items = [], []
    if operation in {"new", "revise"}:
        try:
            rule = parse_rule(form | {"item_id": "0", "account_id": "0", "amount_yen": "1"}, old)
        except FormError:
            pass
        else:
            accounts = [(a.id, data.account_names[a.id]) for a in data.accounts
                        if compatible(rule, a.active_from, a.active_to)]
            items = [(id_, data.item_names[id_], meta[0]) for id_, meta in data.item_metadata.items()
                     if compatible(rule, *meta[1:])]
    edited = []
    if operation == "end":
        try:
            end = day_value(form.get("end_on", ""))
        except FormError:
            end = None
        if end:
            for row in data.flows:
                id_, key = data.flow_occurrences.get(row.id, (None, None))
                if id_ != schedule_id or not row.forecast_edited:
                    continue
                nominal, _ = occurrence(old, *nominal_month(old, key))
                if nominal > end or row.forecast_on > end:
                    allowed = row.forecast_on > today and row.visibility == "visible" and row.actual_state == "pending"
                    edited.append((key, row, allowed))
    return dict(form=form, old=old, accounts=accounts, items=items, edited=edited,
                cadences=CADENCES, day_rules=DAY_RULES, weekends=WEEKENDS, actions=ACTIONS)


def effect_counts(effects):
    counts = {action: Counter() for action in ACTIONS}
    for entry in effects:
        counts[entry.action][entry.reason] += 1
    return counts
