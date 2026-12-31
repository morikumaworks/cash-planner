"""Subscription views and versioned edits for explicit card billing assignments."""

from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date

from .loading import Recurrence
from .recurrences import occurrences
from .store import Change
from .web_edit import FormError, active, amount, day_value, flow_label, integer

LABELS = {
    "name": "名称", "purpose": "用途", "amount_yen": "金額（円）",
    "renewal_anchor": "更新基準日", "cadence": "更新頻度", "usage_frequency": "使用頻度",
    "card_item_id": "カード", "active_from": "開始日", "active_to": "終了日",
}
CADENCES = {"yearly": "年間", "monthly": "月間"}
FIELDS = {"snapshot", "key", "step", "confirmed", "renewal_on", "flow_id", *LABELS}
TITLES = {"new": "サブスクの追加", "edit": "サブスクの編集",
          "end": "サブスクの終了", "billing": "カード引落との対応"}


def renewals(subscription, since, through=date.max):
    rule = Recurrence(subscription.card_item_id, 0, subscription.active_from, subscription.active_to,
                      subscription.cadence, subscription.renewal_anchor, "anchor", "none",
                      subscription.amount_yen, 0)
    return occurrences(rule, through, since=since)


def next_renewal(subscription, today):
    return next((on for _, on in renewals(subscription, today)), None)


def card_options(data):
    return {item: data.item_names[item] for item, (card, _) in data.item_settings.items() if card}


def billing_details(data, *, flow_ids=None):
    groups = defaultdict(list)
    for row in data.billing:
        groups[row.flow_id].append(row)
    if not groups and flow_ids is None:
        return {}
    details = {}
    for flow in data.flows:
        if flow_ids is None:
            if flow.id not in groups:
                continue
        elif flow.id not in flow_ids or not data.item_settings.get(data.flow_item_ids.get(flow.id), (None,))[0]:
            continue
        rows = groups.get(flow.id, ())
        total = sum(row.amount_yen for row in rows)
        adopted = flow.forecast_yen if flow.actual_state == "pending" else flow.actual_yen
        details[flow.id] = dict(rows=rows, total=total, adopted=adopted, excess=total > adopted,
                                on=flow.actual_on or flow.forecast_on)
    return details


def list_context(data, today):
    details = billing_details(data)
    by_subscription = defaultdict(dict)
    for row in data.billing:
        by_subscription[row.subscription_id][row.renewal_on] = row
    groups = {kind: [] for kind in CADENCES}
    totals = dict.fromkeys(CADENCES, 0)
    for sub in data.subscriptions.values():
        next_on = next_renewal(sub, today)
        assigned = by_subscription[sub.id]
        groups[sub.cadence].append((sub, next_on, assigned))
        if active(today, sub.active_from, sub.active_to):
            totals[sub.cadence] += sub.amount_yen
    return dict(subscription_groups=groups, billing_details=details,
                subscription_totals=totals, annualized=totals["yearly"] + 12 * totals["monthly"])


def form_values(sub, mode, today, *, renewal_on=None, existing=None):
    if mode == "billing":
        return dict(renewal_on=str(renewal_on or ""), flow_id=str(existing.flow_id) if existing else "")
    if mode == "end":
        return {"active_to": str(sub.active_to or max(today, sub.active_from))}
    if sub is None:
        return dict(cadence="monthly", renewal_anchor=str(today), active_from=str(today))
    return {key: str(value) if value is not None else ""
            for key, value in asdict(sub).items() if key in LABELS}


def card_flows(data, sub):
    card = data.item_settings[sub.card_item_id][0]
    return {
        flow.id: flow for flow in data.flows
        if flow.visibility == "visible"
        and data.item_settings.get(data.flow_item_ids.get(flow.id), (None,))[0] == card
    }


def billing_changes(data, sub, form, *, selected=None):
    on = day_value(form.get("renewal_on", ""))
    if selected is not None and on != selected:
        raise FormError("選択した更新日と一致しません。")
    if not next(renewals(sub, on, on), None):
        raise FormError("有効期間内の更新日を指定してください。")
    old = next((row for row in data.billing if row.subscription_id == sub.id and row.renewal_on == on), None)
    raw_flow = form.get("flow_id", "")
    if not raw_flow:
        if old is None:
            return [], []
        return [Change("subscription_billing", None, old.id, old.version)], [("更新日", on), ("対応", "解除")]
    flow_id = integer(raw_flow, "引落行が無効です。", signed=True)
    flow = card_flows(data, sub).get(flow_id)
    if flow is None:
        raise FormError("同じカードの表示中の引落行を選択してください。")
    if old and old.flow_id == flow_id:
        return [], []
    assigned = old.amount_yen if old else sub.amount_yen
    values = dict(subscription_id=sub.id, renewal_on=on, flow_id=flow_id, amount_yen=assigned)
    change = Change("subscription_billing", values, old.id, old.version) if old else Change(
        "subscription_billing", values)
    return [change], [("更新日", on), ("引落日", flow.actual_on or flow.forecast_on),
                      ("引落行", flow_label(data, flow)), ("内訳額（円）", assigned)]


def subscription_changes(data, sub, mode, form, *, selected=None):
    if mode == "billing":
        return billing_changes(data, sub, form, selected=selected)
    end_text = form.get("active_to", "")
    end = day_value(end_text) if end_text else None
    if mode == "end":
        if end is None:
            raise FormError("終了日を入力してください。")
        values = {"active_to": end}
        start = sub.active_from
    else:
        name = form.get("name", "").strip()
        purpose = form.get("purpose", "").strip()
        usage = form.get("usage_frequency", "").strip()
        if not name or any(len(value) > 200 or "\n" in value or "\r" in value or "\x00" in value
                           for value in (name, purpose, usage)):
            raise FormError("名称は必須です。名称・用途・使用頻度は各200文字までの1行で入力してください。")
        start = day_value(form.get("active_from", ""))
        card = integer(form.get("card_item_id", ""), "カードを選択してください。", signed=True)
        cadence = form.get("cadence")
        if cadence not in CADENCES or card not in card_options(data):
            raise FormError("更新頻度とカードの引落項目を選択してください。")
        values = dict(name=name, purpose=purpose, amount_yen=amount(form.get("amount_yen", ""), positive=True),
                      renewal_anchor=day_value(form.get("renewal_anchor", "")), cadence=cadence,
                      usage_frequency=usage, card_item_id=card, active_from=start, active_to=end)
    if end is not None and end < start:
        raise FormError("終了日は開始日以降にしてください。")
    if sub:
        values = {key: val for key, val in values.items() if getattr(sub, key) != val}
        if not values:
            return [], []
        updated = replace(sub, **values)
        for row in data.billing:
            if row.subscription_id == sub.id and (
                data.item_settings[updated.card_item_id][0] != data.item_settings[sub.card_item_id][0]
                or not next(renewals(updated, row.renewal_on, row.renewal_on), None)
            ):
                raise FormError(f"更新日 {row.renewal_on} の対応を先に見直してください。")
    change = Change("subscriptions", values, sub.id, sub.version) if sub else Change("subscriptions", values)
    labels = card_options(data)

    def display(key, value):
        if key == "card_item_id":
            return labels[value]
        if key == "cadence":
            return CADENCES[value]
        return value if value is not None else "—"

    return [change], [(LABELS[key], display(key, value)) for key, value in values.items()]
