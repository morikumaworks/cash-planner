"""Read reconciliation state from the adopted balances without changing calculation."""

from dataclasses import dataclass

from . import BalanceAdjustment, calculate


@dataclass(frozen=True)
class Discrepancy:
    observation: BalanceAdjustment
    previous: int
    current: int

    @property
    def requires_review(self):
        return self.current != 0 and self.current != self.previous

    @property
    def account_id(self):
        return self.observation.account_id

    @property
    def on_date(self):
        return self.observation.on_date


def observation_plan(data, today, *, start=None, end=None):
    if data.adjustments:
        first = min(a.on_date for a in data.adjustments)
        last = max(a.on_date for a in data.adjustments)
        start = min(start or first, first)
        end = max(end or last, last)
    return calculate(data.accounts, data.flows, data.adjustments, today=today,
                     display_start=start or min(today, data.plan_end),
                     plan_end=end or data.plan_end)


def differences(data, plan):
    result = {}
    for observation in sorted(data.adjustments, key=lambda a: (a.on_date, a.account_id)):
        key = observation.account_id, observation.on_date
        current = plan.cells[observation.on_date][observation.account_id].observation_difference_yen
        if current is None:
            continue
        record = data.observation_records.get(key)
        previous = (record.acknowledged_yen or 0) if record else 0
        result[key] = Discrepancy(observation, previous, current)
    return result


def pending(data, today, plan):
    if not data.adjustments:
        return {}
    if (min(a.on_date for a in data.adjustments) not in plan.cells
            or max(a.on_date for a in data.adjustments) not in plan.cells):
        plan = observation_plan(data, today)
    return {key: entry for key, entry in differences(data, plan).items()
            if entry.requires_review}


def reversal_differences(current, restored, today):
    """Validate the restored calculation and describe changed reconciliation notices."""
    before = differences(current, observation_plan(current, today)) if current.adjustments else {}
    after = differences(restored, observation_plan(restored, today))
    if today <= restored.plan_end:  # Raises OverflowError when a later day cannot be calculated.
        calculate(restored.accounts, restored.flows, restored.adjustments, today=today,
                  display_start=today, plan_end=restored.plan_end)
    changes = []
    for account_id, on in sorted(before.keys() | after.keys()):
        previous, updated = before.get((account_id, on)), after.get((account_id, on))
        if not any(entry and entry.requires_review for entry in (previous, updated)):
            continue
        if previous == updated:
            continue
        name = restored.account_names.get(account_id, current.account_names.get(account_id))
        changes.append((name, on, previous, updated))
    return tuple(changes)
