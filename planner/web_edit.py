"""Row form validation and the changes handed to the versioned store."""

from dataclasses import fields, replace
from datetime import date
import re
from uuid import uuid4

from . import Flow
from .reconciliation import differences, observation_plan, pending
from .store import Change, ConflictError, NotFoundError
from .web_view import KINDS


CATEGORIES = {
    "other": "未分類", "salary": "給与", "bonus": "賞与", "side": "副業",
    "extra": "臨時", "loan": "ローン", "saving": "積立", "card": "カード",
}


def item_category(kind, category):
    if (category not in CATEGORIES
            or kind == "income" and category in {"loan", "saving", "card"}
            or kind == "expense" and category in {"salary", "bonus", "side"}):
        raise FormError("収入・支出に合う項目の種類を選んでください。")
    return category


OPERATIONS = {
    "plan": "予定の変更", "actual": "実績の入力・訂正",
    "as_planned": "予測どおり確定", "none": "なし（発生しなかった）",
    "clear": "確定を外す", "exclude": "予定の削除", "restore": "復帰",
    "bulk": "残りを予定どおりにした", "item": "項目の追加", "payday": "給料日の印の変更",  # Payday marks occur only in stored history.
}
FIELDS = frozenset({
    "snapshot", "key", "version", "kind", "item_id", "account_id", "to_account_id",
    "forecast_on", "forecast_yen", "actual_on", "actual_yen", "memo", "name", "category", "payday",
    "op", "confirmed", "step", "selected", "observed_on", "observed_yen",
})


class FormError(ValueError):
    """An input error with static, user-facing text."""


def day_value(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise FormError("日付を入力してください。")


def integer(value, message, *, signed=False):
    pattern = r"-?[0-9]{1,19}" if signed else r"[0-9]{1,19}"
    if not re.fullmatch(pattern, value) or not -(2**63) <= int(value) < 2**63:
        raise FormError(message)
    return int(value)


# Only the full-width forms that a Japanese keyboard types. NFKC would also turn "1²" into 12.
PLAIN = {ord(wide): plain for wide, plain in zip("０１２３４５６７８９，－　", "0123456789,- ")}


def plain_number(value):
    value = value.translate(PLAIN).strip()
    if re.fullmatch(r"-?[0-9]{1,3}(?:,[0-9]{3})+", value):
        value = value.replace(",", "")
    return value


def amount(value, *, positive=False, signed=False):
    yen = integer(plain_number(value), "金額は整数で入力してください。" if signed else
                  "金額は0以上の整数で入力してください。", signed=signed)
    if positive and yen == 0:
        raise FormError("金額は1円以上で入力してください。発生しない予定は「削除」か「なし」を選んでください。")
    return yen


def snapshot_values(form):
    day, _, revision = form.get("snapshot", "").partition(":")
    if not re.fullmatch(r"[0-9a-f]{32}", form.get("key", "")):
        raise FormError("受付キーが無効です。フォームを開き直してください。")
    return day_value(day), integer(revision, "表示時の版が無効です。")


def active(on, start, end):
    return start <= on and (end is None or on <= end)


def flow_label(data, flow):
    source = data.account_names[flow.account_id]
    if flow.kind == "transfer":
        return f"{source} → {data.account_names[flow.to_account_id]}"
    return f"{data.item_names[data.flow_item_ids[flow.id]]}（{source}）"


def context_for(data, today, mode, flow, values=None, preferred_day=None):
    if values is None:
        on = preferred_day or min(today, data.plan_end)
        values = {
            "snapshot": f"{today}:{data.revision}", "key": uuid4().hex,
            "forecast_on": str(on), "actual_on": str(min(on, today)),
            "kind": "expense",
        }
        if flow:
            version, memo = data.flow_metadata[flow.id]
            values.update(
                kind=flow.kind, version=version, memo=memo or "", payday=flow.payday,
                forecast_on=str(flow.forecast_on), forecast_yen=flow.forecast_yen,
                actual_on=str(flow.actual_on or min(flow.forecast_on, today)),
                actual_yen=flow.actual_yen if flow.actual_yen is not None else flow.forecast_yen,
                account_id=flow.account_id, to_account_id=flow.to_account_id,
                item_id=data.flow_item_ids.get(flow.id),
            )
            values = {key: str(value) if value is not None else "" for key, value in values.items()}
    try:
        on = day_value(values.get("forecast_on", ""))
    except FormError:
        on = None
    accounts = [(a.id, data.account_names[a.id], a.active_from, a.active_to)
                for a in data.accounts]
    items = [(id_, data.item_names[id_], kind, start, end)
             for id_, (kind, start, end) in data.item_metadata.items()]
    listed = []
    if mode in {"bulk", "excluded"}:
        listed = [(row, flow_label(data, row), f"{row.id}:{data.flow_metadata[row.id][0]}")
                  for row in data.flows if (
                      row.visibility != "visible" and row.forecast_yen  # 0 yen says "month not used", see web_items.
                      if mode == "excluded" else eligible(row, min(today, data.plan_end))
                  )]
        listed.sort(key=lambda entry: (entry[0].forecast_on, entry[0].id))
    return dict(mode=mode, flow=flow, values=values, accounts=accounts, items=items,
                option_day=str(on) if on else "", today=today, plan_end=data.plan_end,
                listed=listed, item_names=data.item_names, account_names=data.account_names,
                flow_item_id=data.flow_item_ids.get(flow.id) if flow else None,
                kinds=KINDS, operations=OPERATIONS,
                schedule_id=data.flow_occurrences.get(flow.id, (None, None))[0] if flow else None)


def eligible(flow, today):
    return (flow.visibility == "visible" and flow.actual_state == "pending"
            and flow.forecast_on <= today and flow.forecast_yen > 0)


def forecast_fields(data, flow):
    return dict(
        account_id=flow.account_id, to_account_id=flow.to_account_id,
        item_id=data.flow_item_ids.get(flow.id), forecast_on=flow.forecast_on,
        forecast_yen=flow.forecast_yen,
    )


def build_changes(data, today, mode, flow, form):
    """Return store changes and confirmation rows from a single read snapshot."""
    operation = form.get("op")
    if operation not in OPERATIONS:
        raise FormError("操作を選んでください。")
    if mode == "item" and operation == "item":
        name, kind = form.get("name", "").strip(), form.get("kind")
        if not name or len(name) > 200 or kind not in {"income", "expense"}:
            raise FormError("名前（200文字以内）と種類を入力してください。")
        # Item creation has no period input, so the item can also be used for historical rows.
        values = dict(name=name, code="manual-" + form["key"], kind=kind, active_from=date.min)
        category = item_category(kind, form.get("category", "other"))
        values["category"] = category
        if category == "card":
            values["card_code"] = values["code"]
        return [Change("items", values)], [(name, KINDS[kind], CATEGORIES[category], None)]

    def payday_value():
        value = form.get("payday", str(flow.payday if flow else 0))
        if value not in {"0", "1"}:
            raise FormError("給料日の印を選んでください。")
        return int(value)

    def actual_values(on, yen, state="confirmed"):
        if on > today:
            raise FormError("実績の日付は今日以前にしてください。")
        return dict(actual_on=on, actual_yen=yen, actual_state=state)

    if mode == "bulk" and operation == "bulk":
        selected = form.get("selected", [])
        if not selected or len(selected) != len(set(selected)):
            raise FormError("確定する「仮」の行を選んでください。")
        by_id = {row.id: row for row in data.flows}
        changes, summary = [], []
        for selection in selected:
            row_id, _, version = selection.partition(":")
            row = by_id.get(integer(row_id, "行の指定が無効です。", signed=True))
            if row is None or version != str(data.flow_metadata[row.id][0]) or not eligible(row, min(today, data.plan_end)):
                raise ConflictError()
            changes.append(Change("flows", actual_values(row.forecast_on, row.forecast_yen),
                                  row.id, int(version)))
            summary.append((flow_label(data, row), row.forecast_on, "", row.forecast_yen))
        return changes, summary

    if mode not in {"new", "row"}:
        raise FormError("操作が無効です。")
    version = None
    if flow:
        version = data.flow_metadata[flow.id][0]
        if form.get("version") != str(version):
            raise ConflictError()
        if flow.visibility != "visible":
            if operation == "restore":
                if flow.forecast_on > data.plan_end:
                    raise FormError("この行の予測日は計画末より後にあります。")
                values = {"visibility": "visible"}
                if flow.visibility == "retired":
                    values["forecast_edited"] = 1
                return [Change("flows", values, flow.id, version)], [
                    (flow_label(data, flow), flow.forecast_on, "", flow.forecast_yen)]
            raise FormError("終了・削除した行は復帰してから編集してください。")
        if operation in {"plan", "exclude"} and flow.actual_state != "pending":
            raise FormError("予定の変更・削除の前に確定を外してください。")

    def validated_refs(kind, on):
        account = integer(form.get("account_id", ""), "口座を選んでください。", signed=True)
        accounts = {a.id: a for a in data.accounts}
        destination = item = None
        if kind == "transfer":
            destination = integer(form.get("to_account_id", ""), "先口座を選んでください。", signed=True)
            if destination == account:
                raise FormError("元口座と先口座は別々に指定してください。")
        else:
            item = integer(form.get("item_id", ""), "項目を選んでください。", signed=True)
            meta = data.item_metadata.get(item)
            if meta is None or meta[0] != kind or not active(on, *meta[1:]):
                raise FormError("種類と日付に合う有効期間内の項目を選んでください。")
        for id_ in (account, destination) if destination is not None else (account,):
            a = accounts.get(id_)
            if a is None or not active(on, a.active_from, a.active_to):
                raise FormError("指定した日付に有効な口座を選んでください。有効期間内の日付を指定してください。")
        return dict(account_id=account, to_account_id=destination, item_id=item)

    def in_plan(on):
        if on > data.plan_end:
            raise FormError("日付は計画末までの範囲で入力してください。")
        return on

    previous = None
    if flow:
        previous = (flow_label(data, flow), flow.actual_on or flow.forecast_on,
                    "変更前", flow.actual_yen if flow.actual_on else flow.forecast_yen)
    if operation == "plan" or (flow is None and operation == "actual"):
        kind = flow.kind if flow else form.get("kind")
        if kind not in KINDS:
            raise FormError("種類を選んでください。")
        field = "forecast" if operation == "plan" else "actual"
        on = in_plan(day_value(form.get("forecast_on", "")))
        yen = amount(form.get("forecast_yen", ""), positive=kind == "transfer" or field == "actual")
        refs = validated_refs(kind, on)
        memo = form.get("memo", "")
        if len(memo) > 2000:
            raise FormError("メモは2000文字以内で入力してください。")
        values = dict(**refs, forecast_on=on, forecast_yen=yen, memo=memo)
        if kind == "income" and (not flow or flow.origin != "recurring"):
            values["payday"] = payday_value()
        if flow:
            if any(values[name] != value for name, value in forecast_fields(data, flow).items()):
                values["forecast_edited"] = 1
            else:
                old_memo = data.flow_metadata[flow.id][1] or ""
                if (memo == old_memo.replace("\r\n", "\n").replace("\r", "\n")
                        and values.get("payday", flow.payday) == flow.payday):
                    return [], []
        else:
            values["kind"] = kind
            values["month"] = None if kind == "transfer" else str(on)[:7]
        if field == "actual":
            values.update(actual_values(on, yen))
            if kind != "transfer":
                values["forecast_yen"] = 0
        source = data.account_names[refs["account_id"]]
        label = (f'{source} → {data.account_names[refs["to_account_id"]]}'
                 if kind == "transfer" else f'{data.item_names[refs["item_id"]]}（{source}）')
        state = ("実績" if field == "actual" else "仮" if on <= today else "予定")
    elif flow:
        label = flow_label(data, flow)
        on, yen = flow.forecast_on, flow.forecast_yen
        if operation == "as_planned" and eligible(flow, min(today, data.plan_end)):
            values = actual_values(on, yen)
            state = "実績"
        elif operation in {"actual", "none"}:
            on = in_plan(day_value(form.get("actual_on", "")))
            yen = amount(form.get("actual_yen", ""), positive=True) if operation == "actual" else 0
            values = actual_values(on, yen, "confirmed" if operation == "actual" else "none")
            state = "実績" if operation == "actual" else "なし"
            accounts = {a.id: a for a in data.accounts}
            for account in (flow.account_id, flow.to_account_id):
                if account is None:
                    continue
                a = accounts[account]
                if not active(on, a.active_from, a.active_to):
                    raise FormError("実績の日付が口座の有効期間外です。")
            item_id = data.flow_item_ids.get(flow.id)
            if item_id is not None and not active(on, *data.item_metadata[item_id][1:]):
                raise FormError("実績の日付が項目の有効期間外です。")
        elif operation == "clear" and flow.actual_state != "pending":
            values = dict(actual_state="pending", actual_on=None, actual_yen=None)
            state = "仮" if on <= today else "予定"
        elif operation == "exclude" and flow.actual_state == "pending":
            values = {"visibility": "excluded"}
            state = "削除（計上なし）"
        else:
            raise FormError("この行の状態ではその操作はできません。")
    else:
        raise FormError("新規登録の操作を選んでください。")

    summary = [(label, on, state, yen)]
    if previous:
        summary.insert(0, previous)
    return [Change("flows", values, flow.id if flow else None, version)], summary


def require_flow(mode, flow):
    if mode == "row" and flow is None:
        raise NotFoundError()


_FLOW_FIELDS = frozenset(field.name for field in fields(Flow))


def check_calculable(data, today, changes, *, proposed=None, resolved_observation=None, plan_end=None):
    """Check the proposed views and return changed, outstanding observation differences."""
    affected_days = [min(today, plan_end or data.plan_end)]
    if proposed is None:
        if plan_end is None and not any(change.table == "flows" for change in changes):
            return ()
        flows = {flow.id: flow for flow in data.flows}
        next_id = max(flows, default=0) + 1
        for change in changes:
            if change.table != "flows":
                continue
            if change.values is None:
                old = flows.pop(change.row_id)
                affected_days.append(old.actual_on or old.forecast_on)
                continue
            values = {key: value for key, value in change.values.items() if key in _FLOW_FIELDS}
            if change.row_id is None:
                row = Flow(id=next_id, **values)
                flows[next_id] = row
                next_id += 1
            else:
                old = flows[change.row_id]
                affected_days.append(old.actual_on or old.forecast_on)
                row = flows[change.row_id] = replace(old, **values)
            affected_days.append(row.actual_on or row.forecast_on)
        proposed = replace(data, flows=tuple(flows.values()), plan_end=plan_end or data.plan_end)
    try:
        plan = observation_plan(proposed, today,
                                start=min(affected_days).replace(day=1), end=proposed.plan_end)
        waiting = pending(proposed, today, plan)
        waiting.pop(resolved_observation, None)
        if not waiting:
            return ()
        before = differences(data, observation_plan(data, today))
        return tuple(replace(entry, previous=before[key].current) if key in before else entry
                     for key, entry in waiting.items()
                     if key not in before or before[key].current != entry.current)
    except OverflowError:
        raise FormError("この変更後の残高・合計が計算できる範囲を超えます。金額を確認してください。") from None


def plan_impacts(data, row_id, before, *, forecast_edit):
    flow = next((row for row in data.flows if row.id == row_id), None)
    if flow is None:
        return ()
    changed_forecast = False
    if before and forecast_edit:
        previous = before | {"forecast_on": date.fromisoformat(before["forecast_on"])}
        changed_forecast = any(value != previous[name] for name, value in forecast_fields(data, flow).items())
    return tuple(message for applies, message in (
        (changed_forecast and flow.origin == "recurring" and not before["forecast_edited"],
         "この回は今後の定期の変更の対象外になります。"),
        (changed_forecast and flow.origin == "proposal", "登録した移動を変更しました。"),
    ) if applies)


def can_save_plan_directly(today, flow, changes, cell_defaults=None):
    if len(changes) != 1 or changes[0].table != "flows":
        return False
    values = changes[0].values
    if flow is None:
        return (cell_defaults is None or values["forecast_on"] > today
                or (values["kind"], values["forecast_on"].isoformat()) == cell_defaults)
    if flow.actual_state != "pending" or (flow.forecast_on <= today) != (values["forecast_on"] <= today):
        return False
    return flow.kind != "transfer" or (
        values["account_id"] == flow.account_id and values["to_account_id"] == flow.to_account_id
    )
