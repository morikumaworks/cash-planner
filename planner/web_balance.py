"""Balance editor operations on the same versioned snapshot as row edits."""

from dataclasses import replace
from datetime import date, timedelta
from uuid import uuid4

from . import BalanceAdjustment, calculate, _yen
from .store import Change
from .web_edit import FormError, active, amount, day_value, flow_label, integer


OPERATIONS = {
    "adjust": "差を調整として保存",
    "ack": "差を残して承認",
    "cancel_adjustment": "調整を取り消す",
    "opening": "期首を設定",
}


def balance_context(data, today, mode, target, values):
    accounts = [
        (account.id, data.account_names[account.id])
        for account in data.accounts
        if mode != "opening" or account.opening_on is None
    ]
    if values is None:
        _, _, selection = target.partition(":")
        account_id, _, day = selection.partition(":")
        account = next((a for a in data.accounts if str(a.id) == account_id), None)
        default_day = today
        if account and account.active_to is not None:
            last_on = account.active_to
            if mode == "opening" and last_on > account.active_from:
                last_on -= timedelta(days=1)
            default_day = min(today, last_on)
        values = dict(snapshot=f"{today}:{data.revision}", key=uuid4().hex,
                      account_id=account_id, observed_on=day or str(default_day))
        if account_id and day:
            for observation in data.adjustments:
                if (str(observation.account_id), str(observation.on_date)) == (account_id, day):
                    values["observed_yen"] = str(observation.observed_yen)
                    break
    try:
        key = int(values.get("account_id", "")), day_value(values.get("observed_on", ""))
    except ValueError:
        key = None
    return dict(mode=mode, today=today, balance_accounts=accounts, values=values,
                can_cancel=mode == "balance" and key in data.observation_records,
                account_names=data.account_names, item_names=data.item_names, kinds={})


def balance_changes(data, today, mode, form):
    operation = form.get("op")
    allowed = {"opening"} if mode == "opening" else {"adjust", "ack", "cancel_adjustment"}
    if operation not in allowed:
        raise FormError("操作を選んでください。")
    on = day_value(form.get("observed_on", ""))
    if on > today:
        raise FormError("観測日は今日以前にしてください。")
    account_id = integer(form.get("account_id", ""), "口座を選んでください。", signed=True)
    account = next((a for a in data.accounts if a.id == account_id), None)
    if account is None or not active(on, account.active_from, account.active_to):
        raise FormError("観測日が口座の有効期間外です。")
    key = account_id, on
    record = data.observation_records.get(key)
    name = data.account_names[account_id]
    if operation == "cancel_adjustment":
        if record is None:
            raise FormError("この口座・日付に取り消す調整がありません。")
        change = Change("balance_adjustments", None, record.id, record.version)
        return change, [(name, on, "観測と調整を削除", None)], {}

    observed = amount(form.get("observed_yen", ""), signed=True)
    if mode == "opening":
        if account.opening_on is not None:
            raise FormError("この口座には期首が設定されています。")
        if on == date.max or not active(on + timedelta(days=1), account.active_from, account.active_to):
            raise FormError("観測日の翌日が口座の有効期間外です。")
        opening = on + timedelta(days=1)
        change = Change("accounts", dict(opening_on=opening, opening_yen=observed), account_id,
                        data.account_versions[account_id])
        return change, [(name, opening, "日初の期首残高", observed)], {"opening_observed_on": on}

    previous = max((a.on_date for a in data.adjustments
                    if a.account_id == account_id and a.on_date < on), default=None)
    if account.opening_on is None or on < account.opening_on:
        raise FormError("指定した日の計算残高が不明です。期首を設定してください。")
    start = max(account.opening_on, previous + timedelta(days=1)) if previous else account.opening_on
    try:
        plan = calculate(data.accounts, data.flows, data.adjustments, today=today,
                         display_start=start, plan_end=on)
        cell = plan.cells[on][account_id]
        old_delta = cell.adjustment.delta_yen if cell.adjustment else 0
        baseline = _yen(cell.balance.yen - old_delta, "balance before adjustment")
        delta = _yen(observed - baseline, "adjustment") if operation == "adjust" else old_delta
        difference = _yen(baseline + delta - observed, "observation difference")
    except OverflowError:
        raise FormError("残高または差が計算できる範囲を超えます。") from None

    change = Change("balance_adjustments",
                    dict(account_id=account_id, on_date=on, observed_yen=observed, delta_yen=delta,
                         discrepancy_ack_yen=difference if operation == "ack" else None),
                    record.id if record else None, record.version if record else None)
    flows = {flow.id: flow for flow in data.flows}
    provisional = [(day, flow_label(data, flows[leg.flow_id]), leg.yen)
                   for day, cells in plan.cells.items() for leg in cells[account_id].legs
                   if leg.category == "provisional"]
    return change, [(name, on, "日末の実残高", observed)], dict(
        calculated=cell.balance.yen, baseline=baseline, difference=observed - baseline,
        remaining=difference, delta=delta, provisional=provisional)


def apply_balance_change(data, change):
    if change.table == "accounts":
        return replace(data, accounts=tuple(
            replace(account, **change.values) if account.id == change.row_id else account
            for account in data.accounts
        ))
    adjustments = tuple(
        adjustment for adjustment in data.adjustments
        if data.observation_records[adjustment.account_id, adjustment.on_date].id != change.row_id
    )
    if change.values is not None:
        values = change.values
        adjustments += (BalanceAdjustment(values["account_id"], values["on_date"],
                                           values["observed_yen"], values["delta_yen"]),)
    return replace(data, adjustments=adjustments)
