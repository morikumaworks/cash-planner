"""Try conditions on a copy of the plan. Nothing here can write to the plan itself."""

from calendar import monthrange
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
import sqlite3

from . import Flow, calculate
from .db import _connect, _database_operation, _database_path, _validate, business_day
from .store import ConflictError, NotFoundError, StoreError, append_history, name_key
from .web_outlook import _lowest, shortage_runs

COLUMNS = ("kind", "item_id", "flow_id", "start_on", "end_on", "mode", "value",
           "name", "flow_kind", "account_id", "amount_yen", "cadence")


@dataclass(frozen=True)
class ScenarioChange:
    kind: str
    start_on: date
    end_on: date | None = None
    item_id: int | None = None
    flow_id: int | None = None
    mode: str | None = None
    value: int | None = None
    name: str | None = None
    flow_kind: str | None = None
    account_id: int | None = None
    amount_yen: int | None = None
    cadence: str | None = None


@dataclass(frozen=True)
class Scenario:
    id: int
    name: str
    memo: str | None
    version: int
    changes: tuple[ScenarioChange, ...]


def read_scenarios(connection):
    changes = {}
    for scenario, *row in connection.execute(
        f"SELECT scenario_id, {', '.join(COLUMNS)} FROM scenario_changes ORDER BY scenario_id, position"
    ):
        values = dict(zip(COLUMNS, row))
        for key in ("start_on", "end_on"):
            values[key] = date.fromisoformat(values[key]) if values[key] else None
        changes.setdefault(scenario, []).append(ScenarioChange(**values))
    return [Scenario(id_, name, memo, version, tuple(changes.get(id_, ())))
            for id_, name, memo, version in connection.execute(
                "SELECT id, name, memo, version FROM scenarios ORDER BY position, id")]


def _days(change, last):
    """Dates of an added row. The day of the month falls back to the last day."""
    step = {"once": 0, "monthly": 1, "yearly": 12}[change.cadence]
    first, number = change.start_on, 0
    end = min(last, change.end_on or last)
    while True:
        year, month = divmod(first.year * 12 + first.month - 1 + number * step, 12)
        if year > end.year:
            return
        day = date(year, month + 1, min(first.day, monthrange(year, month + 1)[1]))
        if day > end:
            return
        yield day
        if not step:
            return
        number += 1


def apply(data, changes, today):
    """Return the plan data under the changes and how many rows each change touched."""
    counts = [0] * len(changes)
    flows = []
    for flow in data.flows:
        yen, stopped = flow.forecast_yen, False
        # Only rows that have not happened yet can be different.
        if flow.forecast_on > today and flow.actual_state == "pending" and flow.visibility == "visible":
            for index, change in enumerate(changes):
                if change.kind not in ("amount", "stop") or not (
                    flow.id == change.flow_id if change.flow_id is not None
                    else data.flow_item_ids.get(flow.id) == change.item_id
                ) or flow.forecast_on < change.start_on or (change.end_on and flow.forecast_on > change.end_on):
                    continue
                counts[index] += flow.forecast_on <= data.plan_end
                if change.kind == "stop":
                    stopped = True
                else:
                    yen = change.value if change.mode == "set" else yen + change.value
                    if yen < 0:
                        raise StoreError(f"{flow.forecast_on} の金額が0円より小さくなります。減らす額を見直してください。")
        if not stopped:
            flows.append(flow if yen == flow.forecast_yen else replace(flow, forecast_yen=yen))
    accounts = {account.id: account for account in data.accounts}
    number = min((flow.id for flow in data.flows), default=0)
    number = min(number, 0)
    for index, change in enumerate(changes):
        if change.kind != "add":
            continue
        account = accounts[change.account_id]
        for day in _days(change, data.plan_end):
            if day <= today:
                continue
            if day < account.active_from or (account.active_to and day > account.active_to):
                raise StoreError(f"{day} は「{data.account_names[account.id]}」の有効期間の外です。期間か口座を見直してください。")
            number -= 1
            counts[index] += 1
            flows.append(Flow(number, change.flow_kind, change.account_id, day, change.amount_yen))
    return replace(data, flows=tuple(flows)), counts


def outcome(data, today):
    """Figures from tomorrow to the end of the plan."""
    start = today + timedelta(days=1)
    if start > data.plan_end:
        return None
    plan = calculate(data.accounts, data.flows, data.adjustments, today=today,
                     display_start=start, plan_end=data.plan_end)
    runs = shortage_runs(data, plan, start)
    lowest = {account.id: _lowest((day, cells[account.id].balance) for day, cells in plan.cells.items())
              for account in data.accounts}
    lowest["total"] = _lowest(plan.living_funds.items())
    legs = [leg for cells in plan.cells.values() for cell in cells.values() for leg in cell.legs]
    return {
        "plan": plan,
        "short": [run for run in runs if run["start"] == runs[0]["start"]] if runs else [],
        "undecided": [data.account_names[account.id] for account in data.accounts
                      if account.planning and lowest[account.id] and lowest[account.id][1].status == "unknown"],
        "lowest": lowest,
        "year_ends": {day.year: balance for day, balance in plan.living_funds.items()
                      if (day.month, day.day) == (12, 31)},
        "income": sum(leg.yen for leg in legs if leg.kind == "income"),
        "expense": -sum(leg.yen for leg in legs if leg.kind == "expense"),
    }


def compare(data, changes, today):
    """The one entry for a comparison: the plan as it is, and under the changes."""
    changed, counts = apply(data, changes, today)
    return {"plan": outcome(data, today), "scenario": outcome(changed, today), "counts": counts}


def _write(path, today, action):
    with _database_operation("試算を保存できません。"):
        with closing(_connect(_database_path(path), "rw")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _validate(connection)
            try:
                return action(connection, business_day() if today is None else today)
            except sqlite3.IntegrityError:
                raise StoreError("入力が無効です。") from None


def _history(connection, today, operation, name, count):
    # The plan keeps its revision, so its last edit can still be undone.
    revision, = connection.execute("SELECT revision FROM settings").fetchone()
    append_history(connection, operation, today, revision, {"scenario": name, "changes": count})


def _locked(connection, id_, version):
    row = connection.execute("SELECT name, version FROM scenarios WHERE id = ?", (id_,)).fetchone()
    if row is None:
        raise NotFoundError()
    if row[1] != version:
        raise ConflictError()
    return row[0]


def last_restore(connection):
    """Tells a list that was opened before a restore from one opened after it."""
    return connection.execute("SELECT coalesce(max(id), 0) FROM edit_history WHERE operation = 'restore'").fetchone()[0]


def save_scenario(path, name, changes, *, memo=None, id_=None, version=None, restored=None, today=None):
    """Create a scenario, or replace the one that was shown."""
    from .loading import read_planner_data

    name = name.strip()
    if not name_key(name) or len(name) > 100 or "\0" in name:
        raise StoreError("試算の名前を100文字以内で入れてください。")

    def action(connection, day):
        if restored is not None and restored != str(last_restore(connection)):
            raise ConflictError()
        apply(read_planner_data(connection), changes, day)  # Refuse what cannot be calculated.
        # Changing the conditions keeps the name, even one that is already used twice.
        old = _locked(connection, id_, version) if id_ is not None else None
        if name != old and any(other != id_ and name_key(name) == name_key(text)
               for other, text in connection.execute("SELECT id, name FROM scenarios")):
            raise StoreError("同じ名前の試算があります。別の名前を入れてください。")
        if id_ is None:
            # The number of a deleted scenario is used again, but no version of it is.
            first, = connection.execute("SELECT coalesce(max(id), 0) + 1 FROM edit_history").fetchone()
            position, = connection.execute("SELECT coalesce(max(position), 0) + 1 FROM scenarios").fetchone()
            target = connection.execute("INSERT INTO scenarios (name, memo, position, version) VALUES (?, ?, ?, ?)",
                                        (name, memo, position, first)).lastrowid
        else:
            target = id_
            connection.execute("UPDATE scenarios SET name = ?, memo = ?, version = version + 1 WHERE id = ?",
                               (name, memo, id_))
            connection.execute("DELETE FROM scenario_changes WHERE scenario_id = ?", (id_,))
        connection.executemany(
            f"""INSERT INTO scenario_changes (scenario_id, position, {', '.join(COLUMNS)})
                VALUES (?, ?, {', '.join('?' for _ in COLUMNS)})""",
            [(target, position, *(value.isoformat() if isinstance(value, date) else value
                                  for value in (getattr(change, column) for column in COLUMNS)))
             for position, change in enumerate(changes, 1)])
        _history(connection, day, "scenario-save", name, len(changes))
        return target

    return _write(path, today, action)


def delete_scenario(path, id_, version, *, today=None):
    def action(connection, day):
        name = _locked(connection, id_, version)
        connection.execute("DELETE FROM scenario_changes WHERE scenario_id = ?", (id_,))
        connection.execute("DELETE FROM scenarios WHERE id = ?", (id_,))
        _history(connection, day, "scenario-delete", name, 0)

    _write(path, today, action)
