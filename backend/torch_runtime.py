"""Keep PyTorch's first clock calibration on one CPU, then restore scheduling.

Some multi-core machines have unsynchronised TSC counters. PyTorch's native
library initialiser aborts (not a catchable Python exception) if that calibration
migrates across CPUs. This changes only import-time affinity, not inference.
"""
import importlib
import os
from pathlib import Path
import threading

_lock = threading.Lock()
_torch = None


def load_torch():
    global _torch
    with _lock:
        if _torch is not None:
            return _torch
        original = None
        before = set()
        try:
            if hasattr(os, 'sched_getaffinity'):
                original = os.sched_getaffinity(0)
                before = {int(p.name) for p in Path('/proc/self/task').iterdir()}
                os.sched_setaffinity(0, {min(original)})
        except OSError:
            original = None
        try:
            module = importlib.import_module('torch')
        finally:
            if original is not None:
                # Library-created threads inherit the temporary mask too.
                for task in Path('/proc/self/task').iterdir():
                    tid = int(task.name)
                    if tid not in before:
                        try:
                            if os.sched_getaffinity(tid) == {min(original)}:
                                os.sched_setaffinity(tid, original)
                        except ProcessLookupError:
                            pass
                os.sched_setaffinity(0, original)
        _torch = module
        return module
