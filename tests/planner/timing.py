"""Measure the application, not what earlier tests left in memory."""

import gc


def quiet(test):
    """Collect earlier applications before measuring this one."""
    gc.collect()
    gc.freeze()
    test.addCleanup(gc.unfreeze)
