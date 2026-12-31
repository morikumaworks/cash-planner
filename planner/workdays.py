"""The days on which banks are closed: weekends, national holidays, and December 31 to January 3.

Worked out from the law as it stands since 2022, without a library or the network. The government announces a year
in the February before, so later years are what the present law says. When the law changes, change _named() only.
"""

from datetime import date
from functools import lru_cache

SPAN = 10  # No payment moves further than this. The longest way from 2020 to 2099 is 6 days.


def _monday(year, month, number):
    return date(year, month, 1 + (7 - date(year, month, 1).weekday()) % 7 + 7 * (number - 1))


def _named(year):
    since = year - 1980  # The equinoxes by the usual formula, which holds until 2099.
    spring, autumn = (int(base + 0.242194 * since - since // 4) for base in (20.8431, 23.2488))
    return {date(year, 1, 1), _monday(year, 1, 2), date(year, 2, 11), date(year, 2, 23), date(year, 3, spring),
            date(year, 4, 29), date(year, 5, 3), date(year, 5, 4), date(year, 5, 5), _monday(year, 7, 3),
            date(year, 8, 11), _monday(year, 9, 3), date(year, 9, autumn), _monday(year, 10, 2),
            date(year, 11, 3), date(year, 11, 23)}


@lru_cache(None)
def holidays(year):
    if not 1980 <= year <= 2099:
        return frozenset()
    named = _named(year)
    days = set(named)
    for day in sorted(named):
        if day.weekday() == 6:  # The next day that is not a holiday itself takes its place.
            while day in days:
                day = date.fromordinal(day.toordinal() + 1)
            days.add(day)
    for day in named:
        between = date.fromordinal(day.toordinal() + 1)
        if date.fromordinal(day.toordinal() + 2) in named and between.weekday() != 6:
            days.add(between)
    return frozenset(days)


def closed(day):
    return day.weekday() >= 5 or (day.month, day.day) in {(12, 31), (1, 1), (1, 2), (1, 3)} or day in holidays(day.year)


def moved(day, way):
    """The day itself, or the nearest open day before ("previous") or after ("next") it. None outside the calendar."""
    step = {"none": 0, "previous": -1, "next": 1}[way]
    while step and closed(day):
        ordinal = day.toordinal() + step
        if not 1 <= ordinal <= date.max.toordinal():
            return None
        day = date.fromordinal(ordinal)
    return day


def around(day, days):
    """The day so many days away, or the end of the calendar."""
    return date.fromordinal(min(max(day.toordinal() + days, 1), date.max.toordinal()))
