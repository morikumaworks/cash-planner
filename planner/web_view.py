"""Build presentation data from the calculation."""

from collections import defaultdict
from datetime import date

from . import Balance, MonthlyCashFlow, Plan, _yen
from .loading import PlannerData


CATEGORY = {"provisional": "仮", "none": "なし"}
ENTRY_STATES = {**CATEGORY, "actual": "実績", "forecast": "予測"}
KINDS = {"income": "収入", "expense": "支出", "transfer": "資金移動"}
def yen(value):
    return f"{value:,}円"


def balance_text(balance):
    if balance.status == "known":
        return f"{balance.yen:,}"
    return {"outside": "期間外", "unknown": "残高不明", "no_targets": "対象なし"}[balance.status]


def _summary(name, summary, income, expense, empty="outside"):
    absent = Balance(empty)
    return {
        "name": name,
        "range": (summary.first_on, summary.last_on) if summary else None,
        "ending": balance_text(summary.ending_balance if summary else absent),
        "minimum": balance_text(summary.minimum if summary else absent),
        "minimum_on": summary.minimum_on if summary else None,
        "cash": MonthlyCashFlow(_yen(income, "monthly income"),
                                _yen(expense, "monthly expense"),
                                _yen(income - expense, "monthly net")),
    }


def build_month_view(
    data: PlannerData, plan: Plan, month: date, today: date, days="moving",
):
    """Aggregate adopted legs for display without recalculating balances."""
    names = data.account_names
    flows = {flow.id: flow for flow in data.flows}
    below = {account_id: set(days) for account_id, days in plan.below_floor.items()}
    totals = {account.id: {"income": 0, "expense": 0} for account in data.accounts}
    visible_accounts = [account for account in data.accounts if month in plan.account_months[account.id]]
    visible = [account.id for account in visible_accounts]
    rows = []
    previous = {}
    gap = None
    for day, cells in plan.cells.items():
        if day.year != month.year or day.month != month.month:
            continue
        entries = {kind: [] for kind in KINDS}
        for account_id, cell in cells.items():
            for leg in cell.legs:
                flow = flows[leg.flow_id]
                # Both transfer legs share one flow ID, even when the adopted amount is zero.
                if flow.account_id != account_id:
                    continue
                amount = abs(leg.yen)
                if leg.kind == "transfer":
                    label = f"{names[account_id]} → {names[flow.to_account_id]}"
                else:
                    item_id = data.flow_item_ids.get(flow.id)
                    label = f"{data.item_names.get(item_id, KINDS[leg.kind])}（{names[account_id]}）"
                    if flow.month != str(day)[:7]:
                        label += f" {int(flow.month[5:])}月分"
                    totals[account_id][leg.kind] += amount
                entries[leg.kind].append({
                    "id": flow.id, "label": label, "amount": amount, "category": CATEGORY.get(leg.category),
                    "state": ENTRY_STATES[leg.category],
                })
        boundary = day.toordinal() == today.toordinal() + 1
        moving = any(entries.values()) or any(cell.adjustment is not None for cell in cells.values())
        if days != "all" and day != today and not moving:
            if gap is None:
                gap = {"start": day, "end": day, "boundary": boundary}
                rows.append(gap)
            else:
                gap["end"] = day
            continue

        gap = None
        balances = []
        for account_id in visible:
            cell = cells[account_id]
            changed = previous.get(account_id) != cell.balance
            balances.append((balance_text(cell.balance), day in below[account_id],
                             cell.adjustment, cell.observation_difference_yen, changed))
            previous[account_id] = cell.balance
        rows.append({
            "day": day,
            "weekday": "月火水木金土日"[day.weekday()],
            "weekend": day.weekday() >= 5,
            "today": day == today,
            "boundary": boundary,
            "balances": balances,
            "entries": entries,
            "income": sum(entry["amount"] for entry in entries["income"]),
            "expense": sum(entry["amount"] for entry in entries["expense"]),
        })

    summaries = [
        _summary(names[account.id], plan.account_months[account.id].get(month), **totals[account.id])
        for account in data.accounts if account.id in visible
    ]
    living_cash = {
        kind: sum(totals[account.id][kind] for account in data.accounts if account.planning)
        for kind in ("income", "expense")
    }
    summaries.append(_summary("生活資金合計", plan.living_funds_months.get(month),
                              **living_cash, empty="no_targets"))
    return {
        "rows": rows,
        "daily_accounts": visible_accounts,
        "daily_hidden": len(names) - len(visible),
        "summaries": summaries,
    }


def default_account(accounts, plan, today):
    """The account that runs short first, or else the first one that is planned."""
    short = {account.id: min((day for day in plan.below_floor[account.id] if day >= today), default=None)
             for account in accounts if account.planning}
    first = min((id_ for id_ in short if short[id_]), key=short.get, default=None)
    if first is not None:
        return first
    return next((account.id for account in accounts if account.planning),
                accounts[0].id if accounts else None)


def build_minimum_view(data: PlannerData, plan: Plan, today: date):
    current_month = today.replace(day=1)
    months = [month for month in plan.monthly_cash_flow if month >= current_month]
    visible = [account for account in data.accounts
               if any(month in plan.account_months[account.id] for month in months)]
    provisional_accounts = {
        account_id
        for day, cells in plan.cells.items() if current_month <= day <= today
        for account_id, cell in cells.items()
        if any(leg.category == "provisional" for leg in cell.legs)
    }

    years = defaultdict(list)
    for month in months:
        years[month.year].append(month)

    def values(summaries, below_days, absent, provisional):
        below_months = {day.replace(day=1) for day in below_days}
        return [
            (
                balance_text(summaries[month].minimum if month in summaries else Balance(absent)),
                month in below_months, month == current_month and provisional,
            )
            for month in months
        ]

    rows = []
    for account in visible:
        account_id = account.id
        rows.append((data.account_names[account_id], values(
            plan.account_months[account_id], plan.below_floor[account_id], "outside", account_id in provisional_accounts,
        )))
    rows.append(("生活資金合計", values(
        plan.living_funds_months, (), "no_targets",
        any(account.planning and account.id in provisional_accounts for account in visible),
    )))
    return {"minimum_years": years, "minimum_rows": rows,
            "minimum_hidden": len(data.accounts) - len(visible)}
