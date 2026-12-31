"""Daily entry sheet and stateless transfer previews."""

from dataclasses import replace
from datetime import timedelta

from . import Flow, calculate
from .loading import load_planner_data
from .store import ConflictError, StoreError, UndoUnavailable, latest_undo, save_operation, undo_operation
from .web_balance import apply_balance_change, balance_changes
from .web_edit import FormError, amount, build_changes, check_calculable, day_value, eligible, snapshot_values
from .web_items import _each, unset_items
from .recurrences import occurrence
from .web_undo import undo_label
from .workdays import SPAN, around, closed


def past(data, today):
    return [f for f in data.flows if eligible(f, min(today - timedelta(days=1), data.plan_end))]


def sheet(data, today, path, flows=None, notice=""):
    start = min([today, data.plan_end] + [a.active_from for a in data.accounts]).replace(day=1)
    rows = data.flows if flows is None else flows
    plan = calculate(data.accounts, rows, data.adjustments, today=today, display_start=start, plan_end=data.plan_end)
    balances, periods, opened = {}, [], {}
    unknown = False
    for day, cells in plan.cells.items():
        values = balances[str(day)] = {}
        for account, cell in cells.items():
            b = cell.balance
            values[str(account)] = str(b.yen) if b.status == "known" else "不明" if b.status == "unknown" else ""
            if day < today:
                continue
            unknown |= b.status == "unknown"
            if b.status != "known" or b.yen >= 0:
                opened.pop(account, None)
                continue
            if account not in opened:
                opened[account] = dict(account=str(account), start=str(day), short="0")
                periods.append(opened[account])
            period = opened[account]
            period.update(end=str(day), short=str(max(int(period["short"]), -b.yen)))
    unset, count = unset_items(data, today)
    undo = ""
    try:
        name, _, changes = latest_undo(path, expected_revision=data.revision)
        undo = undo_label(name, changes)
    except UndoUnavailable:
        pass
    return dict(snapshot=f"{today}:{data.revision}", today=str(today), last=str(data.plan_end),
                notice=notice, undo=undo, unset=unset, unset_count=count,
                accounts=[[str(a.id), data.account_names[a.id]] for a in data.accounts],
                items=[[str(i), name, data.item_metadata[i][0]] for i, name in data.item_names.items()],
                balances=balances, periods=periods, unknown=unknown, past=[str(f.id) for f in past(data, today)],
                adjustments=[str(a.on_date) for a in data.adjustments],
                flows=[dict(id=str(f.id), kind=f.kind, day=str(f.actual_on or f.forecast_on),
                            yen=str(f.actual_yen if f.actual_on else f.forecast_yen),
                            account_id=str(f.account_id), to_account_id=str(f.to_account_id),
                            item_id=str(data.flow_item_ids.get(f.id)), done=f.actual_state != "pending",
                            month="" if f.kind == "transfer" or f.month == str(f.actual_on or f.forecast_on)[:7] else f.month)
                       for f in rows if f.visibility == "visible" and (f.actual_on or f.forecast_on) <= data.plan_end])


def update(payload, data, today, path, fixed_day, backup):
    invalid = FormError("入力内容を確認してください。")
    if not isinstance(payload, dict):
        raise invalid
    action = payload.get("action")
    moves = payload.get("moves", [])
    if not isinstance(moves, list) or any(not isinstance(m, dict) for m in moves):
        raise invalid
    if any(not isinstance(m.get("id"), str) or not m["id"] for m in moves):
        raise invalid
    if any(not isinstance(v, str) for m in moves for v in m.values()):
        raise invalid
    if any(not isinstance(v, str) for k, v in payload.items() if k not in ("ids", "moves")):
        raise invalid
    if moves and action not in ("preview", "save"):
        raise invalid
    day, revision = snapshot_values(payload)
    args = dict(path=path, today=fixed_day, expected_day=day, expected_revision=revision,
                request_key=payload["key"], before_write=backup)
    by_id = {str(f.id): f for f in data.flows}
    notices = []

    def current():
        if day != today or revision != data.revision:
            raise ConflictError()

    def row(m, op, trial=False):
        key = m.get("id", "")
        f = by_id.get(key)
        if key and not f and not (trial and key.startswith("new-")):
            raise invalid
        kind = f.kind if f else m.get("kind", "transfer")
        on, yen = m.get("day", ""), m.get("yen", "")
        if trial:
            if kind != "transfer" or (f and f.forecast_on <= today):
                raise invalid
            if day_value(on) < today:
                raise FormError("移動は今日以降にしてください。")
        elif op == "plan" and kind == "transfer" and (f or day_value(on) != today):
            raise FormError("先の移動は試してから保存してください。")
        elif f and op == "actual" and f.actual_state == "pending" and f.forecast_on > today:
            raise FormError("先の予定は予定として変更してください。")
        elif op == "plan" and not trial and (f.forecast_on if f else day_value(on)) < today:
            raise FormError("過ぎた日は実績を入力してください。")
        form = dict(op=op, kind=kind, forecast_on=on, forecast_yen=yen, actual_on=on, actual_yen=yen)
        if f:
            version, memo = data.flow_metadata[f.id]
            form.update(version=str(version), memo=memo or "", item_id=str(data.flow_item_ids.get(f.id)),
                        account_id=str(f.account_id), to_account_id=str(f.to_account_id))
        if not f or trial:
            for field in ("account_id", "to_account_id", "item_id"):
                form[field] = m.get(field, "")
        plan = data
        if "each_month" in m or "month" in m or (f and (f.id in data.flow_occurrences or f.forecast_on > data.plan_end)):
            plan = replace(data, plan_end=around(data.plan_end, SPAN))
        return build_changes(plan, today, "row" if f else "new", f, form)[0]

    def transfers():
        if len({m["id"] for m in moves}) != len(moves):
            raise invalid
        return [(m, change) for m in moves for change in row(m, "plan", True)]

    if action == "preview":
        current()
        changes = transfers()
        check_calculable(data, today, [c for _, c in changes])
        rows = by_id.copy()
        next_id = max((f.id for f in data.flows), default=0)
        aliases = {}
        for m, change in changes:
            fields = {k: v for k, v in change.values.items() if k in Flow.__dataclass_fields__}
            if change.row_id is None:
                next_id += 1
                aliases[str(next_id)] = m["id"]
                rows[str(next_id)] = Flow(id=next_id, **fields)
            else:
                rows[m["id"]] = replace(rows[m["id"]], **fields)
        old = sheet(data, today, path)
        new = sheet(data, today, path, tuple(rows.values()))
        for f in new["flows"]:
            f["id"] = aliases.get(f["id"], f["id"])
        new.update(before=old["balances"], moves=[m for m, _ in changes],
                   gone=[p for p in old["periods"] if p not in new["periods"]],
                   added=[p for p in new["periods"] if p not in old["periods"]])
        return new

    def prepare():
        try:
            return validated()
        except FormError as error:
            raise StoreError(str(error)) from None

    def validated():
        current()
        options = {}
        if action == "save":
            changes = [c for _, c in transfers()]
        elif action == "bulk":
            selected = past(data, today)
            if payload.get("ids") != [str(f.id) for f in selected]:
                raise FormError("表示した過ぎた日の予定を確認してください。")
            form = dict(op="bulk", selected=[f"{f.id}:{data.flow_metadata[f.id][0]}" for f in selected])
            changes = build_changes(data, today, "bulk", None, form)[0]
        elif action == "adjust":
            # The balances here already contain every row up to today. The bank may not have moved some of them yet.
            key, waiting = payload.get("account_id", ""), 0
            for f in data.flows:
                if not eligible(f, today) or key not in (str(f.account_id), str(f.to_account_id)):
                    continue
                answer = payload.get(f"paid-{f.id}")
                if answer not in ("yes", "no"):
                    raise FormError("今日までの予定が、銀行の残高にもう入っているかを選んでください。")
                if answer == "no":
                    into = f.kind == "income" or key == str(f.to_account_id)
                    waiting += f.forecast_yen if into else -f.forecast_yen
            observed = amount(payload.get("yen", ""), signed=True) + waiting
            form = dict(op="adjust", observed_on=str(today), observed_yen=str(observed), account_id=key)
            change, _, details = balance_changes(data, today, "balance", form)
            changes = [change]
            options.update(proposed=apply_balance_change(data, change),
                           resolved_observation=(change.values["account_id"], today))
            if waiting:
                notices.append(f"まだ動いていない予定（{waiting:+,}円）も入れて、今日の残高を {observed:,}円 と出しています。")
            notices.append(f'合わせた差 {change.values["observed_yen"] - details["calculated"]:+,}円')
        else:
            changes = row(payload, action)
            f = by_id.get(payload.get("id"))
            if f and f.kind != "transfer" and action in ("plan", "actual"):
                on = str(day_value(payload["day"]))
                if on[:7] not in (f.month, str(f.actual_on or f.forecast_on)[:7]):
                    notices.append(f"{int(f.month[5:])}月分のままです。" + (
                        "" if f.id in data.flow_occurrences else "変更するときは、「収入・支出」でその月を押します。"))
            if (action == "plan" and not payload.get("id") and "each_month" not in payload
                    and payload.get("kind") in ("income", "expense") and closed(day_value(payload["day"]))):
                notices.append("休みの日です。入力した日付のまま保存しました。")
            if "each_month" in payload or "month" in payload:
                month = payload.get("month", payload.get("each_month"))
                first = day_value(month + "-01")
                if (action not in ("plan", "actual") or payload.get("id") or first > data.plan_end
                        or payload.get("kind") not in ("income", "expense")):
                    raise invalid
                change, = changes
                values = change.values
                each = _each(data, values["item_id"], values["account_id"])
                if "each_month" in payload and not each:
                    raise invalid
                values["month"] = month
                if each:
                    suggested = occurrence(each[1], first.year, first.month)[1]
                    values["forecast_edited"] = int(values["forecast_on"] != suggested)
        if not changes:
            raise FormError("変更がありません。")
        for entry in check_calculable(data, today, changes, **options):
            notices.append(f"{data.account_names[entry.account_id]} {entry.on_date} の残高のずれ {entry.current:+,}円")
        return changes

    if action == "undo":
        undo_operation(**args)
        notices.append("元に戻しました。")
    elif action in ("save", "adjust", "bulk", "actual", "plan", "as_planned", "exclude"):
        operation = {"save": "row-plan", "adjust": "balance-adjust"}.get(action, "row-" + action)
        save_operation(operation, prepare, request_payload=["table", payload], **args)
        notices.insert(0, "保存しました。")
    else:
        raise invalid
    return sheet(load_planner_data(path, today=today), today, path, notice=" ".join(notices))
