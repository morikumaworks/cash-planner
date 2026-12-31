"""How many years the pages show. It is kept beside the database, so the database keeps its form."""

from datetime import date
import json
import os
from pathlib import Path

DEFAULT, MOST = 3, 10


def shown_end(years, today):
    """The last day shown: in the second half of a year one year more."""
    return date(min(today.year + years - (today.month <= 6), date.max.year), 12, 31)


def _file(db):
    db = Path(db)
    return db.with_name(db.name + ".view.json")


def read(db):
    """The number of years, and up to when the user has seen what was added. Without a usable file the usual ones."""
    try:
        with open(_file(db), encoding="utf-8") as file:
            values = json.loads(file.read(1000))
        years, seen = values["years"], values["seen"]
        if type(years) is int and 1 <= years <= MOST and type(seen) is str:
            return years, seen
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return DEFAULT, ""


def _months_file(db):
    return Path(db).with_name(Path(db).name + ".months.json")  # Keep month data separate from the short display settings file.


def months_seen(db):
    """The rows whose month the user has said is right, as [id, month, day]."""
    try:
        with open(_months_file(db), encoding="utf-8") as file:
            return {(str(id_), str(month), str(day)) for id_, month, day in json.load(file)}
    except (OSError, ValueError, TypeError, RecursionError):
        return set()


def write_months_seen(db, rows):
    _write(_months_file(db), sorted(rows))


def write(db, *, years=None, seen=None):
    old = read(db)
    values = dict(years=old[0] if years is None else years, seen=old[1] if seen is None else seen)
    _write(_file(db), values)


def _write(target, values):
    temporary = target.with_name(target.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(values, file)
    os.replace(temporary, target)
