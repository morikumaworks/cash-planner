"""Group forecasts and actuals by payment month, transfers by date."""

from collections import defaultdict
from datetime import date


def monthly_variance(data):
    groups = defaultdict(lambda: [0, 0, {}])
    positions = {account.id: index for index, account in enumerate(data.accounts)}
    for flow in data.flows:
        if flow.visibility != "visible" or flow.actual_state not in {"confirmed", "none"}:
            continue
        if flow.kind == "transfer":
            key = (1, positions[flow.account_id], positions[flow.to_account_id])
            label = f"{data.account_names[flow.account_id]} → {data.account_names[flow.to_account_id]}"
        else:
            item = data.flow_item_ids[flow.id]
            key = (0, item)
            label = f"{data.item_names[item]}（{'収入' if flow.kind == 'income' else '支出'}）"
        forecast_month = flow.forecast_on.replace(day=1)
        actual_month = flow.actual_on.replace(day=1)
        if flow.kind != "transfer":
            forecast_month = actual_month = date.fromisoformat(flow.month + "-01")
        for index, (month, amount) in enumerate(((forecast_month, flow.forecast_yen),
                                                 (actual_month, flow.actual_yen))):
            group = groups[month, key, label]
            group[index] += amount
            if flow.forecast_on.replace(day=1) != flow.actual_on.replace(day=1):
                group[2][flow.id] = (flow.forecast_on, flow.actual_on)

    months = defaultdict(list)
    for (month, _, label), (forecast, actual, flows) in sorted(groups.items()):
        months[month].append((label, forecast, actual, actual - forecast, flows))
    return dict(reversed(months.items()))
