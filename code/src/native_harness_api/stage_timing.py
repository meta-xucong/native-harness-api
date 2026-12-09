"""Opt-in, local timings for tasks and resident startup before admission."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import sys
from threading import Lock
import time


_scope = ContextVar('timing_scope', default=None)
_output_lock = Lock()


def trace_enabled():
    return _scope.get() is not None


@contextmanager
def trace_task(task_id, *, enabled):
    # A null task ID describes the Node preparing before it knows the next offer.
    token = _scope.set((task_id,) if enabled else None)
    try:
        yield
    finally:
        _scope.reset(token)


def _emit(task_id, stage, event, **fields):
    try:
        record = {'type': 'native_stage_timing', 'task_id': task_id, 'stage': stage,
                  'event': event, 'time_utc': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                  **fields}
        line = json.dumps(record, separators=(',', ':')) + '\n'
        with _output_lock:
            sys.stderr.write(line)
            sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        # Diagnostics must not affect the execution or its recorded outcome.
        pass


def begin_stage(stage, **fields):
    scope = _scope.get()
    if scope is None:
        return None
    task_id, = scope
    _emit(task_id, stage, 'begin', **fields)
    return task_id, stage, time.monotonic_ns(), fields


def end_stage(timing, *, raised=False, **outcome):
    if timing is not None:
        task_id, stage, started, fields = timing
        elapsed_ms = round((time.monotonic_ns() - started) / 1_000_000, 3)
        _emit(task_id, stage, 'end', elapsed_ms=elapsed_ms, raised=raised, **fields, **outcome)


def record_stage(stage, *, elapsed_ms):
    scope = _scope.get()
    if scope is not None:
        task_id, = scope
        _emit(task_id, stage, 'end', elapsed_ms=round(elapsed_ms, 3), raised=False)


@contextmanager
def timed_stage(stage, **fields):
    timing = begin_stage(stage, **fields)
    raised = True
    try:
        yield
        raised = False
    finally:
        end_stage(timing, raised=raised)
