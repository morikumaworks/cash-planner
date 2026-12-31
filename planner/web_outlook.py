"""Answer when, where, and how much money runs short, from the daily calculation."""

from datetime import date, timedelta

from . import Balance
from .web_edit import eligible
from .web_view import balance_text


def day_label(day, today):
    year = f"{day.year}年" if day.year != today.year else ""
    return f"{year}{day.month}月{day.day}日（{'月火水木金土日'[day.weekday()]}）"


def shortage_runs(data, plan, today):
    """Group the consecutive days below the floor of each account that is planned."""
    runs = []
    for account in data.accounts:
        run = None
        for day in plan.below_floor[account.id] if account.planning else ():
            if day < today:
                continue
            short = account.floor_yen - plan.cells[day][account.id].balance.yen
            if run is None or day != run["end"] + timedelta(days=1):
                run = dict(name=data.account_names[account.id], start=day, end=day,
                           first_yen=short, worst_yen=short, worst_on=day)
                runs.append(run)
            run["end"] = day
            if short > run["worst_yen"]:
                run.update(worst_yen=short, worst_on=day)
    # The sort is stable, so accounts keep their own order within a day.
    return sorted(runs, key=lambda run: run["start"])


def _lowest(balances):
    """Return (day, balance) of the first lowest day, ignoring days without an account."""
    days = [(day, balance) for day, balance in balances if balance.status in {"known", "unknown"}]
    if any(balance.status == "unknown" for _, balance in days):
        return None, Balance("unknown")
    return min(days, key=lambda entry: entry[1].yen, default=None)


def read_period(values, first, today, plan_end):
    """Return the inclusive period to look at, or the reason it cannot be used."""
    default = min(today, plan_end), plan_end
    if not values:
        return default, None
    try:
        start, end = (date.fromisoformat(values.get(key, "")) for key in ("from", "to"))
    except ValueError:
        return default, "開始日と終了日を、両方とも日付で入れてください。"
    if start > end:
        return default, "開始日が終了日より後です。開始日を終了日以前にしてください。"
    if start < first or end > plan_end:
        return default, f"調べられるのは {first} から {plan_end} までです。"
    return (start, end), None


def build_outlook_view(data, plan, today, period):
    active = [account for account in data.accounts
              if account.active_from <= data.plan_end and (account.active_to is None or account.active_to >= today)]
    context = {"day_label": lambda day: day_label(day, today),
               "ended": today > data.plan_end,
               "planned": any(account.planning for account in active),
               "uncounted": [data.account_names[account.id] for account in active if not account.planning],
               "pending_count": sum(eligible(flow, min(today, data.plan_end)) for flow in data.flows)}

    start, end = period
    days = [day for day in plan.cells if start <= day <= end]
    lowest = [(data.account_names[account.id],
               _lowest((day, plan.cells[day][account.id].balance) for day in days)) for account in data.accounts]
    lowest.append(("生活資金合計", _lowest((day, plan.living_funds[day]) for day in days)))
    context["lowest"] = [(name, balance_text(found[1]), found[0]) for name, found in lowest if found]
    if context["ended"]:
        return context

    runs = shortage_runs(data, plan, today)
    later = [run for run in runs if run["start"] > today]
    context.update(
        runs=runs,
        short_now=[run for run in runs if run["start"] == today],
        short_next=[run for run in later if run["start"] == later[0]["start"]],
        undecided=[data.account_names[account.id] for account in active if account.planning and any(
            cells[account.id].balance.status == "unknown" for day, cells in plan.cells.items() if day >= today)],
        balances=[(account.id, data.account_names[account.id], balance_text(cell.balance),
                   today in plan.below_floor[account.id], account.planning)
                  for account in data.accounts
                  if (cell := plan.cells[today][account.id]).balance.status != "outside"],
        living_today=balance_text(plan.living_funds[today]),
    )
    return context
