"""Build SVG geometry from the daily closing balances."""

from calendar import monthrange
from datetime import date


def chart_end(today, plan_end, span):
    if span == "all":
        return plan_end
    year, month = divmod(today.year * 12 + today.month - 1 + int(span), 12)
    if year > plan_end.year:
        return plan_end
    return min(plan_end, date(year, month + 1, min(today.day, monthrange(year, month + 1)[1])))


def _axis_label(value):
    if abs(value) >= 10**16:
        return f"{value / 10**16:,.2f}京円"
    if abs(value) >= 10**12:
        return f"{value / 10**12:,.2f}兆円"
    return f"{value:,}円"


def _axis_values(low, high):
    values = sorted({low, 0, high})
    for _ in range(2):
        start, end = max(zip(values, values[1:]), key=lambda pair: pair[1] - pair[0])
        gap = end - start
        if gap < 2:
            break
        # Prefer a round number in the middle half of the widest remaining gap.
        midpoint = (start + end) // 2
        unit = 10 ** (len(str(gap)) - 1)
        while unit > 1:
            rounded = ((midpoint + unit // 2) // unit) * unit
            if start < rounded < end and 2 * abs(2 * rounded - start - end) <= gap:
                midpoint = rounded
                break
            unit //= 10
        values.append(midpoint)
        values.sort()
    return values[::-1]


def _days(today, end):
    return [date.fromordinal(day) for day in range(today.toordinal(), end.toordinal() + 1)]


def build_chart(plan, account, today, end):
    if account is None or end < today:
        return None
    days = _days(today, end)
    return _draw(days, [plan.cells[day][account.id].balance.yen for day in days], account.floor_yen)


def build_total_chart(plan, today, end):
    """Draw the planned accounts together; only single accounts have a floor."""
    days = _days(today, end)
    if not any(plan.living_funds[day].status != "no_targets" for day in days):
        return None
    return _draw(days, [plan.living_funds[day].yen for day in days], None)


def _draw(days, registered, floor):
    today, end = days[0], days[-1]
    first = today.toordinal()
    count = (end - today).days + 1
    # Give each closing balance one day of horizontal space, including the final day.
    width = max(1080, (end.year - today.year) * 660 + (end.month - today.month) * 55 + 180)
    left, right, top, bottom = 128, width - 48, 18, 166
    values = [0] + [value for value in registered if value is not None]
    if floor is not None:
        values.append(floor)
    low, high = min(values), max(values)
    if low == high:
        low, high = -2, 2

    def x(offset):
        return round(left + (right - left) * offset / count, 2)

    def y(value):
        return round(bottom - (bottom - top) * (value - low) / (high - low), 2)

    def steps(series):
        commands = []
        previous = None
        for offset, value in enumerate(series):
            if value is not None:
                if previous is None:
                    commands.append(f"M{x(offset)},{y(value)}")
                elif value != previous:
                    commands.append(f"V{y(value)}")
                if offset + 1 == count or series[offset + 1] != value:
                    commands.append(f"H{x(offset + 1)}")
            previous = value
        return " ".join(commands)

    shortage_runs = []
    start = None
    for offset, value in enumerate(registered + [None]):
        below = floor is not None and value is not None and value < floor
        if below and start is None:
            start = offset
        elif not below and start is not None:
            shortage_runs.append((x(start), x(offset)))
            start = None

    ticks = []
    for offset, day in enumerate(days):
        if offset == 0:
            ticks.append((x(0), f"今日 {day.month}/{day.day}"))
        elif day.day == 1:
            ticks.append((x(offset), f"{day.month}/1"))

    axis = []
    axis_values = _axis_values(low, high)
    label_y = top - 14
    for index, value in enumerate(axis_values):
        tick_y = y(value)
        # Zero may be adjacent to an extremum. Keep the label baselines separated.
        label_y = min(max(tick_y, label_y + 14), bottom - 14 * (len(axis_values) - index - 1))
        axis.append((tick_y, label_y + 4, _axis_label(value)))
    return {
        "end": end, "width": width, "left": left, "right": right, "top": top,
        "bottom": bottom, "axis": axis, "zero": y(0), "floor": None if floor is None else y(floor),
        "floor_yen": floor, "ticks": ticks, "shortage_runs": shortage_runs,
        "registered": steps(registered),
    }
