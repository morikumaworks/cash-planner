"""Display the effects of reversing a saved operation."""

from .recurrences import months_text
from .web_balance import OPERATIONS as BALANCE_OPERATIONS
from .web_edit import CATEGORIES, OPERATIONS
from .web_view import KINDS, yen


TABLE_NAMES = {
    "transfers": "うち移動", "memos": "理由",
    "flows": "予定・実績", "accounts": "口座", "items": "項目",
    "balance_adjustments": "残高合わせ", "recurrences": "定期", "settings": "計画設定",
    "transfer_routes": "移動経路", "subscriptions": "サブスク", "subscription_billing": "サブスクの内訳",
}
FIELDS = {
    "name": "名前", "kind": "種類", "item_id": "項目", "account_id": "口座", "to_account_id": "先口座",
    "forecast_on": "予測日", "forecast_yen": "予測額", "actual_on": "実績日",
    "actual_yen": "実績額", "actual_state": "実績の状態", "visibility": "表示",
    "memo": "メモ", "forecast_edited": "予測の手修正", "opening_on": "期首日", "opening_yen": "期首残高",
    "on_date": "観測日", "observed_yen": "観測額", "delta_yen": "調整額",
    "plan_end_month": "計画末", "start_on": "開始日", "end_on": "終了日",
    "cadence": "頻度", "anchor_on": "基準日", "day_rule": "日付の規則", "weekend": "休みの日のとき",
    "amount_yen": "金額", "payday": "給料日の印", "months": "金額の決め方", "schedule_id": "定期",
    "occurrence_key": "発生キー", "month": "何月の分",
    "from_account_id": "元口座", "priority": "優先順", "lead_days": "期限（日数）",
    "active_from": "開始日", "active_to": "終了日", "floor_yen": "下限",
    "planning": "計画対象", "card_code": "カードの引落", "category": "項目の種類",
    "enabled": "有効", "round_unit_yen": "丸め単位",
    "discrepancy_ack_yen": "承認した差", "position": "並び順",
    "purpose": "用途", "renewal_anchor": "更新基準日", "usage_frequency": "使用頻度",
    "card_item_id": "カード", "subscription_id": "サブスク", "renewal_on": "更新日", "flow_id": "引落行",
}
STATES = {
    "visible": "表示", "excluded": "削除", "retired": "終了",
    "pending": "未確定", "confirmed": "確定", "none": "発生なし",
}


RECURRENCE_OPERATIONS = {
    "new": "毎月の金額の登録", "revise": "毎月の金額の変更", "end": "項目の停止・削除",
    "adopt": "毎月同じ項目のまとめ", "past": "過去の定期回の登録", "horizon": "計画末の変更",
}


GROWN = {"on": "決まりのまま続けた項目", "new": "最後の年が毎月同じだったので、同じ金額で続けた項目",
         "open": "「未定」にした項目", "off": "使わない月（－）にした項目",
         "hand": "手で入れた予定がある月に、決まりの分を入れなかった項目"}


def operation_title(name, inserted):
    family, _, operation = name.partition("-")
    title = {"row": OPERATIONS, "balance": BALANCE_OPERATIONS,
             "transfer": {"confirm": "移動の登録", "settings": "移動設定の変更"},
             "recurrence": RECURRENCE_OPERATIONS,
             "subscription": {"new": "サブスクの追加", "edit": "サブスクの編集",
                              "end": "サブスクの終了", "billing": "カード引落との対応"},
             "master": {"account": "口座の追加" if inserted else "口座の編集",
                        "item": "項目の編集", "order": "口座の並べ替え"}}[family][operation]
    if family == "row" and operation in {"plan", "actual"} and inserted:
        return "予定の登録" if operation == "plan" else "実績の登録"
    if family == "row" and operation == "exclude" and inserted:
        return "使わない月の指定"
    return title


def undo_label(name, changes):
    """What the button takes back. A rule is saved together with its months, so their number would only confuse."""
    title = operation_title(name, changes[0]["before"] is None)
    return title if name.startswith("recurrence-") else f"{title}（{len(changes)}件）"


def _display_fields(old, new, lookup):

    def display(field, value):
        if value is None:
            return "—"
        if field.endswith("_yen"):
            return yen(value)
        if field in {"account_id", "from_account_id", "to_account_id"}:
            return lookup("accounts", value)
        if field == "subscription_id":
            return lookup("subscriptions", value)
        if field == "cadence":
            return {"monthly": "月間", "yearly": "年間"}[value]
        if field in {"item_id", "card_item_id"}:
            return lookup("items", value)
        if field == "kind":
            return KINDS[value]
        if field == "category":
            return CATEGORIES[value]
        if field == "card_code":
            return "あり"
        if field in {"enabled", "planning"}:
            return "有効" if value else "無効"
        if field in {"forecast_edited", "payday"}:
            return "あり" if value else "なし"
        if field in {"actual_state", "visibility"}:
            return STATES[value]
        if field == "flow_id":
            return lookup("flows", value)
        if field == "schedule_id":
            return "関連あり"
        if field == "day_rule":
            return {"anchor": "基準日", "month_end": "月末"}[value]
        if field == "weekend":
            return {"none": "そのままの日", "previous": "前の営業日", "next": "後の営業日"}[value]
        if field == "months":
            return {"": "毎回同じ", "each": "毎回違う（日だけ決める）"}.get(value) or months_text(value)
        return value

    return [(label, display(field, old.get(field)), display(field, new.get(field)))
            for field, label in FIELDS.items()
            if old.get(field) != new.get(field)
            and (field != "card_code" or bool(old.get(field)) != bool(new.get(field)))]


def undo_context(preview):
    data = preview.current_data

    def lookup(table, key):
        if table == "flows":
            return next((flow.actual_on or flow.forecast_on for flow in data.flows if flow.id == key), "削除済み")
        if table == "subscriptions":
            return data.subscriptions[key].name
        names = data.account_names if table == "accounts" else data.item_names
        return names[key] if key in names else returning[table, key]

    # What was deleted together with its item gets the name from the item that comes back with it.
    returning = {(table, row_id): restored["name"] for table, row_id, _, restored in preview.rows
                 if table in ("accounts", "items") and restored}
    rows = []
    for table, row_id, current, restored in preview.rows:
        action = "変更前に戻す"
        if restored is None:
            action = "追加分を削除"
        elif current is None:
            action = "削除した行を復元"
        old = current or {}
        new = restored or {}
        fields = _display_fields(old, new, lookup)
        rows.append((TABLE_NAMES[table], row_id, action, fields))
    return dict(undo=preview,
                undo_title=operation_title(preview.operation, preview.rows[0][3] is None),
                undo_rows=rows)


def history_context(saved_at, operation, payload):
    titles = {"undo": "取消",
              "restore": "控えからの復元",
              "horizon-grow": "年の追加", "scenario-save": "試算の保存", "scenario-delete": "試算の削除"}
    rows = []
    if "source" in payload:
        rows.append(("戻した控え", payload["source"], []))
    elif "note" in payload:
        for key, title in GROWN.items():
            if names := payload["note"].get(key):
                rows.append((title, f"{len(names)}件", [(name, "", None) for name in names]))
        rows.append(("追加した資金移動", f"{payload['note'].get('moves', 0)}件", []))
    elif "scenario" in payload:
        rows.append(("試算", payload["scenario"] + "・条件" + str(payload["changes"]) + "件", []))
    else:
        def lookup(table, key):
            return payload["names"][table].get(str(key)) or "削除済み"

        for entry in payload["rows"]:
            old, new = entry["before"] or {}, entry["after"] or {}
            target = new or old
            names = [target.get("name")]
            for field, table in (("item_id", "items"), ("subscription_id", "subscriptions"),
                                 ("account_id", "accounts"), ("from_account_id", "accounts"),
                                 ("to_account_id", "accounts"), ("card_item_id", "items")):
                if target.get(field) is not None:
                    names.append(lookup(table, target[field]))
            action = "追加" if not old else "削除" if not new else "変更"
            rows.append((TABLE_NAMES[entry["table"]], "・".join(filter(None, [*names, action])),
                         _display_fields(old, new, lookup)))
    if operation in titles:
        title = titles[operation]
    else:
        try:
            title = operation_title(operation, payload["rows"][0]["before"] is None)
        except KeyError:
            title = "保存"
    return saved_at[:19].replace("T", " "), title, rows
