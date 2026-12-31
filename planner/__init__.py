"""Pure daily balance calculation for the planning snapshot."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Literal

__all__ = [
    "Account", "Flow", "BalanceAdjustment", "AdoptedLeg", "Balance", "Cell",
    "MonthSummary", "MonthlyCashFlow", "Plan", "calculate",
]

Kind = Literal["income", "expense", "transfer"]
Origin = Literal["manual", "recurring", "proposal"]
Category = Literal["actual", "provisional", "forecast", "none"]
BalanceStatus = Literal["known", "unknown", "outside", "no_targets"]


@dataclass(frozen=True)
class Account:
    id: int
    active_from: date
    active_to: date | None = None
    floor_yen: int = 0
    planning: int = 1
    opening_on: date | None = None
    opening_yen: int | None = None


@dataclass(frozen=True)
class Flow:
    id: int
    kind: Kind
    account_id: int
    forecast_on: date
    forecast_yen: int
    to_account_id: int | None = None
    actual_state: Literal["pending", "confirmed", "none"] = "pending"
    actual_on: date | None = None
    actual_yen: int | None = None
    payday: int = 0
    visibility: Literal["visible", "excluded", "retired"] = "visible"
    origin: Origin = "manual"
    forecast_edited: int = 0
    month: str | None = None


@dataclass(frozen=True)
class BalanceAdjustment:
    account_id: int
    on_date: date
    observed_yen: int
    delta_yen: int


@dataclass(frozen=True)
class AdoptedLeg:
    flow_id: int
    yen: int
    category: Category
    kind: Kind
    origin: Origin
    payday: int


@dataclass(frozen=True)
class Balance:
    status: BalanceStatus
    yen: int | None = None


@dataclass(frozen=True)
class Cell:
    balance: Balance
    legs: tuple[AdoptedLeg, ...] = ()
    adjustment: BalanceAdjustment | None = None
    observation_difference_yen: int | None = None


@dataclass(frozen=True)
class MonthSummary:
    first_on: date
    last_on: date
    ending_balance: Balance
    minimum: Balance
    minimum_on: date | None


@dataclass(frozen=True)
class MonthlyCashFlow:
    income_yen: int
    expense_yen: int
    net_yen: int


@dataclass(frozen=True)
class Plan:
    cells: dict[date, dict[int, Cell]]
    living_funds: dict[date, Balance]
    account_months: dict[int, dict[date, MonthSummary]]
    living_funds_months: dict[date, MonthSummary]
    below_floor: dict[int, tuple[date, ...]]
    monthly_cash_flow: dict[date, MonthlyCashFlow]


def _day(value: date, field: str) -> None:
    if type(value) is not date:
        raise ValueError(f"{field} must be a date")


def _yen(value: int, field: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be integer yen")
    if not -(2**63) <= value < 2**63:
        raise OverflowError(f"{field} exceeds signed 64-bit yen")
    return value


def _flag(value: int, field: str) -> None:
    if type(value) is not int or value not in (0, 1):
        raise ValueError(f"{field} must be 0 or 1")


def _active(account: Account, day: date) -> bool:
    return account.active_from <= day and (
        account.active_to is None or day <= account.active_to
    )


def _account_index(accounts: Iterable[Account]) -> dict[int, Account]:
    index = {}
    for account in accounts:
        if type(account.id) is not int or account.id in index:
            raise ValueError("account id must be a unique integer")
        _day(account.active_from, "active_from")
        if account.active_to is not None:
            _day(account.active_to, "active_to")
            if account.active_to < account.active_from:
                raise ValueError("active_to precedes active_from")
        _flag(account.planning, "planning")
        _yen(account.floor_yen, "floor_yen")
        if (account.opening_on is None) != (account.opening_yen is None):
            raise ValueError("opening_on and opening_yen must be set together")
        if account.opening_on is not None:
            _day(account.opening_on, "opening_on")
            _yen(account.opening_yen, "opening_yen")
            if not _active(account, account.opening_on):
                raise ValueError("opening_on is outside the account active period")
        index[account.id] = account
    return dict(sorted(index.items()))


def _require_active(accounts: dict[int, Account], account_id: int, day: date,
                    field: str) -> None:
    if type(account_id) is not int or account_id not in accounts:
        raise ValueError(f"{field} references an unknown account")
    if not _active(accounts[account_id], day):
        raise ValueError(f"{field} is outside the account active period")


def _index_legs(flows: Iterable[Flow], accounts: dict[int, Account],
                today: date, plan_end: date) -> dict[tuple[date, int], list[AdoptedLeg]]:
    index = defaultdict(list)
    seen_ids = set()
    for flow in flows:
        if type(flow.id) is not int or flow.id in seen_ids:
            raise ValueError("flow id must be a unique integer")
        seen_ids.add(flow.id)
        if flow.kind not in ("income", "expense", "transfer"):
            raise ValueError("invalid flow kind")
        transfer = flow.kind == "transfer"
        if transfer:
            if flow.to_account_id is None or flow.to_account_id == flow.account_id:
                raise ValueError("transfer requires a different destination account")
            account_ids = (flow.account_id, flow.to_account_id)
        else:
            if flow.to_account_id is not None:
                raise ValueError("income and expense cannot have a destination account")
            account_ids = (flow.account_id,)

        if flow.origin not in ("manual", "recurring", "proposal"):
            raise ValueError("invalid flow origin")
        if flow.origin == "proposal" and not transfer:
            raise ValueError("proposal origin requires a transfer")
        _flag(flow.payday, "payday")
        _flag(flow.forecast_edited, "forecast_edited")
        if flow.payday and flow.kind != "income":
            raise ValueError("payday requires income")

        _day(flow.forecast_on, "forecast_on")
        if _yen(flow.forecast_yen, "forecast_yen") < int(transfer):
            raise ValueError("forecast_yen must be nonnegative and positive for transfers")
        if flow.actual_state == "pending":
            if flow.actual_on is not None or flow.actual_yen is not None:
                raise ValueError("pending requires empty actual_on and actual_yen")
            day, yen = flow.forecast_on, flow.forecast_yen
            category = "provisional" if day <= today else "forecast"
        elif flow.actual_state in ("confirmed", "none"):
            _day(flow.actual_on, "actual_on")
            if flow.actual_on > today:
                raise ValueError("actual_on cannot be after today")
            day, yen = flow.actual_on, _yen(flow.actual_yen, "actual_yen")
            if flow.actual_state == "confirmed":
                if yen <= 0:
                    raise ValueError("confirmed requires positive actual_yen")
                category = "actual"
            else:
                if yen != 0:
                    raise ValueError("none requires zero actual_yen")
                category = "none"
        else:
            raise ValueError("invalid actual_state")

        for account_id in account_ids:
            _require_active(accounts, account_id, flow.forecast_on, "forecast_on")
            if flow.actual_on is not None:
                _require_active(accounts, account_id, flow.actual_on, "actual_on")
        if flow.visibility not in ("visible", "excluded", "retired"):
            raise ValueError("invalid visibility")
        if flow.visibility != "visible" and flow.actual_state != "pending":
            raise ValueError("hidden flows must be pending")
        if flow.visibility == "retired" and (flow.origin != "recurring" or flow.forecast_edited):
            raise ValueError("retired requires an unedited recurring flow")
        if flow.visibility != "visible" or day > plan_end:
            continue

        for account_id in account_ids:
            signed_yen = -yen if account_id == flow.account_id and flow.kind != "income" else yen
            index[day, account_id].append(
                AdoptedLeg(flow.id, signed_yen, category, flow.kind, flow.origin, flow.payday)
            )
    for legs in index.values():
        legs.sort(key=lambda leg: leg.flow_id)
    return index


def _summarize(months: dict[date, list[tuple[date, Balance]]]) -> dict[date, MonthSummary]:
    summaries = {}
    for month, days in months.items():
        if any(balance.status == "unknown" for _, balance in days):
            minimum_on, minimum = None, Balance("unknown")
        else:
            minimum_on, minimum = min(days, key=lambda entry: entry[1].yen)
        last_on, ending_balance = days[-1]
        summaries[month] = MonthSummary(days[0][0], last_on, ending_balance, minimum, minimum_on)
    return summaries


def calculate(
    accounts: Iterable[Account],
    flows: Iterable[Flow],
    adjustments: Iterable[BalanceAdjustment],
    *,
    today: date,
    display_start: date,
    plan_end: date,
) -> Plan:
    """Return daily balances and summaries for the inclusive display range."""
    _day(today, "today")
    _day(display_start, "display_start")
    _day(plan_end, "plan_end")
    if display_start > plan_end:
        raise ValueError("display_start cannot be after plan_end")

    account_index = _account_index(accounts)
    legs_by_cell = _index_legs(flows, account_index, today, plan_end)
    adjustments_by_cell = {}
    for adjustment in adjustments:
        day = adjustment.on_date
        _day(day, "adjustment date")
        _require_active(account_index, adjustment.account_id, day, "adjustment date")
        if day > today:
            raise ValueError("adjustment date cannot be after today")
        key = day, adjustment.account_id
        if key in adjustments_by_cell:
            raise ValueError("only one adjustment is allowed per account and date")
        _yen(adjustment.observed_yen, "observed_yen")
        _yen(adjustment.delta_yen, "delta_yen")
        adjustments_by_cell[key] = adjustment

    cells = {}
    living_funds = {}
    account_days = {account_id: defaultdict(list) for account_id in account_index}
    living_days = defaultdict(list)
    below_floor = {account_id: [] for account_id in account_index}
    cash_flow = {}
    previous = {}
    first = min(
        (account.opening_on for account in account_index.values() if account.opening_on is not None),
        default=display_start,
    )
    for ordinal in range(min(first, display_start).toordinal(), plan_end.toordinal() + 1):
        day = date.fromordinal(ordinal)
        month = day.replace(day=1)
        display = day >= display_start
        day_cells = {}
        living = []
        income = expense = 0
        for account_id, account in account_index.items():
            legs = tuple(legs_by_cell.get((day, account_id), ()))
            adjustment = adjustments_by_cell.get((day, account_id))
            difference = None
            if not _active(account, day):
                balance = Balance("outside")
            elif account.opening_on is None or day < account.opening_on:
                balance = Balance("unknown")
            else:
                opening = account.opening_yen if day == account.opening_on else previous[account_id]
                closing = opening + sum(leg.yen for leg in legs)
                if adjustment is not None:
                    closing += adjustment.delta_yen
                    difference = _yen(closing - adjustment.observed_yen, "observation difference")
                previous[account_id] = _yen(closing, "closing balance")
                balance = Balance("known", closing)
                if display and closing < account.floor_yen:
                    below_floor[account_id].append(day)

            if display:
                day_cells[account_id] = Cell(balance, legs, adjustment, difference)
                if balance.status != "outside":
                    account_days[account_id][month].append((day, balance))
                    if account.planning:
                        living.append(balance)
                income += sum(leg.yen for leg in legs if leg.kind == "income")
                expense -= sum(leg.yen for leg in legs if leg.kind == "expense")

        if display:
            cells[day] = day_cells
            if not living:
                total = Balance("no_targets")
            elif any(balance.status == "unknown" for balance in living):
                total = Balance("unknown")
            else:
                total = Balance("known", _yen(sum(balance.yen for balance in living), "living funds"))
            living_funds[day] = total
            if living:
                living_days[month].append((day, total))
            prior_income, prior_expense = cash_flow.get(month, (0, 0))
            cash_flow[month] = (prior_income + income, prior_expense + expense)

    return Plan(
        cells,
        living_funds,
        {account_id: _summarize(days) for account_id, days in account_days.items()},
        _summarize(living_days),
        {account_id: tuple(days) for account_id, days in below_floor.items()},
        {
            month: MonthlyCashFlow(
                _yen(income, "monthly income"),
                _yen(expense, "monthly expense"),
                _yen(income - expense, "monthly net"),
            )
            for month, (income, expense) in cash_flow.items()
        },
    )
