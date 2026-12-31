"""Load calculation inputs and display names in one read-only snapshot."""

from calendar import monthrange
from dataclasses import dataclass, field, replace
from datetime import date

from . import Account, BalanceAdjustment, Flow, years
from .db import DEFAULT_DB, _SEED_ID, _version, open_readonly


@dataclass(frozen=True)
class Route:
    """Stored transfer route, including its priority and lead time."""
    from_account_id: int
    to_account_id: int
    priority: int
    lead_days: int
    enabled: int = 1


@dataclass(frozen=True)
class ObservationRecord:
    id: int
    version: int
    acknowledged_yen: int | None


@dataclass(frozen=True)
class Recurrence:
    item_id: int
    account_id: int
    start_on: date
    end_on: date | None
    cadence: str
    anchor_on: date
    day_rule: str
    weekend: str
    amount_yen: int
    payday: int
    months: str = ""


@dataclass(frozen=True)
class Subscription:
    id: int
    name: str
    purpose: str
    amount_yen: int
    renewal_anchor: date
    cadence: str
    usage_frequency: str
    card_item_id: int
    active_from: date
    active_to: date | None
    version: int


@dataclass(frozen=True)
class Billing:
    id: int
    subscription_id: int
    renewal_on: date
    flow_id: int
    amount_yen: int
    version: int


@dataclass(frozen=True)
class PlannerData:
    accounts: tuple[Account, ...]
    flows: tuple[Flow, ...]
    adjustments: tuple[BalanceAdjustment, ...]
    routes: tuple[Route, ...]
    account_names: dict[int, str]
    item_names: dict[int, str]
    flow_item_ids: dict[int, int]
    plan_end: date
    rounding_yen: int
    fictional: bool = False
    revision: int = 0
    flow_metadata: dict[int, tuple[int, str | None]] = field(default_factory=dict)
    item_metadata: dict[int, tuple[str, date, date | None]] = field(default_factory=dict)
    item_categories: dict[int, str] = field(default_factory=dict)
    item_settings: dict[int, tuple[str | None, int]] = field(default_factory=dict)
    account_versions: dict[int, int] = field(default_factory=dict)
    observation_records: dict[tuple[int, date], ObservationRecord] = field(default_factory=dict)
    recurrences: dict[int, tuple[Recurrence, int]] = field(default_factory=dict)
    flow_occurrences: dict[int, tuple[int, str]] = field(default_factory=dict)
    account_positions: dict[int, int] = field(default_factory=dict)
    subscriptions: dict[int, Subscription] = field(default_factory=dict)
    billing: tuple[Billing, ...] = ()
    route_metadata: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)
    made_end: date | None = None  # Rows are there up to this day, if that is more than what is shown.


def _optional_date(value):
    return date.fromisoformat(value) if value is not None else None


def load_planner_data(path=DEFAULT_DB, *, today=None) -> PlannerData:
    """Read all history needed for opening balances and saved settings."""
    with open_readonly(path, today=today) as connection:
        data = read_planner_data(connection)
    return data if today is None else shown(data, path, today)


def shown(data, path, today):
    """Only as many years as the user wants to see, and never one that was not added yet: it would look empty."""
    return replace(data, made_end=data.plan_end,
                   plan_end=min(data.plan_end, years.shown_end(years.read(path)[0], today)))


def whole(data):
    """All years that are there. What is decided for the months to come holds for those not shown as well."""
    return replace(data, plan_end=data.made_end or data.plan_end)


def read_planner_data(connection) -> PlannerData:
    """Load calculation inputs from the caller's transaction."""
    schema_version = _version(connection)
    stage3 = schema_version >= 3
    position = "coalesce(position, id)" if stage3 else "id"
    account_rows = connection.execute(
        f"""SELECT id, name, active_from, active_to, floor_yen, planning, opening_on, opening_yen, version, {position}
            FROM accounts ORDER BY {position}, id"""
    ).fetchall()
    accounts = tuple(
        Account(id_, date.fromisoformat(start), _optional_date(end), floor, planning,
                _optional_date(opening), yen)
        for id_, _, start, end, floor, planning, opening, yen, *_ in account_rows
    )

    month = "month" if schema_version >= 9 else "NULL"
    flow_rows = connection.execute(
        f"""SELECT id, item_id, kind, account_id, forecast_on, forecast_yen, to_account_id,
                  actual_state, actual_on, actual_yen, payday, visibility, origin, forecast_edited, {month}, version, memo,
                  schedule_id, occurrence_key
           FROM flows ORDER BY id"""
    ).fetchall()
    flows = tuple(
        Flow(id_, kind, account, date.fromisoformat(forecast), amount, destination,
             state, _optional_date(actual), actual_yen, payday, visibility, origin, forecast_edited, month)
        for (id_, _, kind, account, forecast, amount, destination, state,
             actual, actual_yen, payday, visibility, origin, forecast_edited, month, *_rest) in flow_rows
    )
    adjustment_rows = connection.execute(
        """SELECT account_id, on_date, observed_yen, delta_yen, id, version, discrepancy_ack_yen
           FROM balance_adjustments ORDER BY account_id, on_date"""
    ).fetchall()
    adjustments = tuple(
        BalanceAdjustment(account, date.fromisoformat(on), observed, delta)
        for account, on, observed, delta, *_ in adjustment_rows
    )
    route_rows = connection.execute(
        """SELECT from_account_id, to_account_id, priority, lead_days, enabled, id, version
           FROM transfer_routes ORDER BY to_account_id, priority"""
    ).fetchall()
    routes = tuple(Route(*row[:5]) for row in route_rows)
    month, rounding_yen, revision = connection.execute(
        "SELECT plan_end_month, round_unit_yen, revision FROM settings WHERE id = 1"
    ).fetchone()
    first = date.fromisoformat(f"{month}-01")
    application_id, = connection.execute("PRAGMA application_id").fetchone()
    category = "category" if schema_version >= 5 else "CASE WHEN card_code IS NULL THEN 'other' ELSE 'card' END"
    items = connection.execute(
        f"SELECT id, name, kind, active_from, active_to, card_code, version, {category} FROM items ORDER BY id"
    ).fetchall()
    months = "months" if schema_version >= 8 else "''"
    recurrences = connection.execute(
        f"""SELECT id, item_id, account_id, start_on, end_on, cadence, anchor_on,
                   day_rule, weekend, amount_yen, payday, {months}, version FROM recurrences ORDER BY id"""
    )
    subscriptions = {}
    billing = ()
    if stage3:
        for id_, name, purpose, amount, anchor, cadence, usage, card, start, end, version in connection.execute(
            """SELECT id, name, purpose, amount_yen, renewal_anchor, cadence, usage_frequency,
                      card_item_id, active_from, active_to, version FROM subscriptions ORDER BY id"""
        ):
            subscriptions[id_] = Subscription(id_, name, purpose, amount, date.fromisoformat(anchor),
                                              cadence, usage, card, date.fromisoformat(start),
                                              _optional_date(end), version)
        billing = tuple(
            Billing(id_, sub, date.fromisoformat(on), flow, amount, version)
            for id_, sub, on, flow, amount, version in connection.execute(
                """SELECT id, subscription_id, renewal_on, flow_id, amount_yen, version
                   FROM subscription_billing ORDER BY subscription_id, renewal_on"""
            )
        )
    return PlannerData(
        accounts, flows, adjustments, routes,
        {row[0]: row[1] for row in account_rows},
        {row[0]: row[1] for row in items},
        {row[0]: row[1] for row in flow_rows if row[1] is not None},
        first.replace(day=monthrange(first.year, first.month)[1]),
        rounding_yen,
        fictional=application_id == _SEED_ID,
        revision=revision,
        route_metadata={tuple(row[:2]): tuple(row[5:]) for row in route_rows},
        flow_metadata={row[0]: (row[-4], row[-3]) for row in flow_rows},
        flow_occurrences={row[0]: (row[-2], row[-1]) for row in flow_rows if row[-2] is not None},
        recurrences={
            id_: (Recurrence(item, account, date.fromisoformat(start), _optional_date(end),
                             cadence, date.fromisoformat(anchor), rule, weekend, yen, payday, months), version)
            for id_, item, account, start, end, cadence, anchor, rule, weekend, yen, payday, months, version
            in recurrences
        },
        account_versions={row[0]: row[-2] for row in account_rows},
        account_positions={row[0]: row[-1] for row in account_rows},
        subscriptions=subscriptions,
        billing=billing,
        observation_records={
            (adjustment.account_id, adjustment.on_date): ObservationRecord(*row[4:])
            for adjustment, row in zip(adjustments, adjustment_rows)
        },
        item_metadata={id_: (kind, date.fromisoformat(start), _optional_date(end))
                       for id_, _, kind, start, end, _, _, _ in items},
        item_settings={row[0]: (row[5], row[6]) for row in items},
        item_categories={row[0]: row[7] for row in items},
    )
