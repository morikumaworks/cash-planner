"""Local filesystem operations and Japanese business time."""

from contextlib import contextmanager
from datetime import timedelta, timezone
import os

TOKYO = timezone(timedelta(hours=9))
WINDOWS = os.name == "nt"


def private_file(fd):
    if not WINDOWS:
        os.fchmod(fd, 0o600)


def broad_permissions(mode):
    return not WINDOWS and bool(mode & 0o077)


def sync_directory(directory):
    if WINDOWS:
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def backup_lock(directory):
    if WINDOWS:
        import msvcrt

        # A stable lock file lets all processes lock the same byte past EOF.
        with (directory / ".backup.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
