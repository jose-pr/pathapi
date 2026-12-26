"""A bounded pool for the independent leaves of one tree operation.

`copy(recursive=True)`, `rm(recursive=True)` and `PathSyncer` walk a tree on the
thread that was called, directory by directory, and hand the files of each
directory to the pool. A pool thread never waits for another, so the pool
cannot deadlock however deep the tree is.

The pool is used only while the work waits. A file operation that does not
wait is a few short system calls, and around each one the threads hand the
interpreter lock to one another: that costs far more than the call, so such
tasks run on the calling thread instead (see `Batch.submit`).
"""

from __future__ import annotations

import concurrent.futures as _futures
import contextvars as _contextvars
import threading as _threading
import time as _time
import typing as _ty

__all__ = ["Fanout", "check_workers", "workers_for"]

#: Seconds of wall time above which a task run on the calling thread is
#: taken to wait on something (a server, a disk, a scanner) that other
#: threads could overlap. A local copy of a small file takes a tenth of it.
SLOW_SECONDS = 0.0005
#: Slow tasks in a row that send the next ones to the pool: one alone may be
#: a pause of the process.
SLOW_IN_A_ROW = 2
#: The most batches that start on the pool, without measuring again, after
#: the measurements keep choosing it.
MOST_SKIPPED = 64

#: The fan-out of the `copy()` running on this thread, for the `copy()` of each
#: subdirectory to join (its keywords are those of a child, which an override
#: may not take `max_workers` in).
ACTIVE: "_contextvars.ContextVar[Fanout | None]" = _contextvars.ContextVar(
    "pathapi_fanout", default=None
)


def check_workers(max_workers: object) -> None:
    """`ValueError`/`TypeError` unless `max_workers` is None or an int >= 1."""
    if max_workers is None:
        return
    if isinstance(max_workers, bool) or not isinstance(max_workers, int):
        raise TypeError(
            f"max_workers must be an int or None, got {type(max_workers).__name__}"
        )
    if max_workers < 1:
        raise ValueError(f"max_workers must be at least 1, got {max_workers}")


def workers_for(max_workers: "int | None", *paths: object) -> int:
    """How many threads an operation on `paths` may use: `max_workers`, or 1
    (serial) when it is None or when the class of any path does not declare
    `_threadsafe`."""
    check_workers(max_workers)
    if max_workers is None or max_workers == 1:
        return 1
    if all(getattr(type(path), "_threadsafe", False) for path in paths):
        return max_workers
    return 1


class Fanout:
    """The pool of one operation, and the first error a task raised.

    `lock` serializes the callbacks of the caller (`on_error`, `progress`,
    hooks), which then never run at the same time."""

    def __init__(self, workers: int) -> None:
        self.owner = _threading.get_ident()
        self.lock = _threading.RLock()
        self._error: "BaseException | None" = None
        self._pool = _futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="pathapi-fanout"
        )
        # Only the owner thread uses these, except `_busy` (tasks on the
        # pool not finished yet), which pool threads count down under
        # `_busy_lock`.
        self._pooling = False
        self._slow = 0
        self._chosen = 0
        self._skip = 0
        self._busy = 0
        self._busy_lock = _threading.Lock()

    def __enter__(self) -> "Fanout":
        return self

    def __exit__(self, *exc: object) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)

    def owned(self) -> bool:
        """Whether the calling thread is the one that started the operation,
        the only one that walks directories and submits."""
        return _threading.get_ident() == self.owner

    def batch(self) -> "Batch":
        return Batch(self)

    def fail(self, error: BaseException) -> None:
        """Record `error` as the one that ends the operation, unless one is
        recorded already; tasks not started yet are skipped."""
        with self.lock:
            if self._error is None:
                self._error = error

    def check(self) -> None:
        """Raise the error that ended the operation, if one did."""
        if self._error is not None:
            raise self._error

    @property
    def error(self) -> "BaseException | None":
        return self._error

    def _run(self, function: _ty.Callable[..., object], args: tuple) -> None:
        if self._error is not None:
            return
        try:
            function(*args)
        except BaseException as error:
            self.fail(error)

    def _run_pooled(self, function: _ty.Callable[..., object], args: tuple) -> None:
        try:
            self._run(function, args)
        finally:
            with self._busy_lock:
                self._busy -= 1

    def _submit(self, function: _ty.Callable[..., object], args: tuple):
        with self._busy_lock:
            self._busy += 1
        try:
            return self._pool.submit(self._run_pooled, function, args)
        except BaseException:
            with self._busy_lock:
                self._busy -= 1
            raise

    def _measure_again(self) -> None:
        """At the start of a batch: once the pool is idle, the next tasks
        run on this thread again and are timed, unless the measurements
        chose the pool so often that this batch is skipped."""
        if not self._pooling:
            return
        with self._busy_lock:
            if self._busy:
                return
        if self._skip:
            self._skip -= 1
            return
        self._pooling = False
        self._slow = 0

    def _measured(self, seconds: float) -> None:
        """Count a task run on this thread: `SLOW_IN_A_ROW` slow ones send
        the next tasks to the pool. Each time the measurements choose it
        again, twice as many batches start there before measuring anew."""
        if seconds <= SLOW_SECONDS:
            self._slow = 0
            self._chosen = 0
            return
        self._slow += 1
        if self._slow >= SLOW_IN_A_ROW:
            self._pooling = True
            self._skip = min(2**self._chosen - 1, MOST_SKIPPED)
            self._chosen += 1


class Batch:
    """The tasks of one directory. Leaving the block waits for all of them
    and raises the first error any task of the operation raised."""

    def __init__(self, fan: Fanout) -> None:
        self._fan = fan
        self._futures: "list[_futures.Future]" = []
        fan._measure_again()

    def submit(self, function: _ty.Callable[..., object], *args: object) -> None:
        """Run `function(*args)` on a pool thread when the tasks wait, else
        here and now; either way an error it raises is recorded, not raised
        (`Fanout.check()` and leaving the block raise it)."""
        fan = self._fan
        if fan._pooling:
            self._futures.append(fan._submit(function, args))
            return
        started = _time.perf_counter()
        fan._run(function, args)
        fan._measured(_time.perf_counter() - started)

    def __enter__(self) -> "Batch":
        return self

    def __exit__(self, kind, error, traceback) -> bool:
        if error is not None:
            self._fan.fail(error)
        _futures.wait(self._futures)
        if error is None and self._fan.error is not None:
            raise self._fan.error
        return False
