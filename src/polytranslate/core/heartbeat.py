"""Liveness heartbeat and watchdog for the long-running services (Phase 9, SRS section 12).

While a service's event loop runs, a task writes the current time to ``<dir>/<name>`` every few
seconds. Two things read that beat:

* ``polytranslate healthcheck <name>``, the Compose healthcheck: unhealthy when the file is
  missing or older than ``max_age_s``. It shows in ``docker compose ps`` and in monitoring.
* A watchdog thread inside the service. Plain Docker restarts a container that *exits*, not one
  that is merely unhealthy. So when the loop has not beaten for ``max_age_s`` (blocked or
  deadlocked), the watchdog ends the process with :data:`EXIT_STALLED` and the
  ``restart: unless-stopped`` policy starts it again.

The file holds only a timestamp. It lives on the container's private ``/tmp`` (a tmpfs in prod),
never on a shared volume.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Final

from polytranslate.core.logging import get_logger

DEFAULT_DIR: Final = Path("/tmp/polytranslate-health")  # noqa: S108 - private per container
DEFAULT_EVERY_S: Final = 10.0
DEFAULT_MAX_AGE_S: Final = 60.0
DEFAULT_CHECK_S: Final = 5.0
EXIT_STALLED: Final = 70  # EX_SOFTWARE: the event loop stopped making progress
NAMES: Final = frozenset({"listener", "relay", "translator", "deliverer", "bot", "janitor"})

log = get_logger("polytranslate.heartbeat")


def heartbeat_path(name: str, directory: Path = DEFAULT_DIR) -> Path:
    if name not in NAMES:
        raise ValueError(f"unknown service name: {name}")
    return directory / name


def write_beat(path: Path, now: float | None = None) -> None:
    """Writes the timestamp atomically, so a reader never sees a half-written file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(f"{time.time() if now is None else now:.3f}", encoding="ascii")
    tmp.replace(path)


def beat_age(path: Path, now: float | None = None) -> float | None:
    """Seconds since the last beat, or ``None`` when there is no readable beat."""
    try:
        stamp = float(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return max(0.0, (time.time() if now is None else now) - stamp)


def is_alive(path: Path, max_age_s: float = DEFAULT_MAX_AGE_S, now: float | None = None) -> bool:
    age = beat_age(path, now)
    return age is not None and age <= max_age_s


class _Watchdog:
    """Ends the process when the event loop has not beaten for ``max_age_s``."""

    def __init__(
        self, name: str, *, max_age_s: float, check_s: float, exit_fn: Callable[[int], object]
    ) -> None:
        self._name = name
        self._max_age_s = max_age_s
        self._check_s = check_s
        self._exit_fn = exit_fn
        self._last = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"watchdog-{name}", daemon=True)

    def beat(self) -> None:
        self._last = time.monotonic()  # a float store is atomic; no lock needed

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self._check_s + 1.0)

    def _run(self) -> None:
        while not self._stop.wait(self._check_s):
            stalled = time.monotonic() - self._last
            if stalled > self._max_age_s:
                log.critical("service_stalled", service=self._name, stalled_s=round(stalled, 1))
                self._exit_fn(EXIT_STALLED)
                return


async def _beat_forever(path: Path, every_s: float, on_beat: Callable[[], None]) -> None:
    while True:
        on_beat()
        with contextlib.suppress(OSError):  # a full /tmp must not crash the service itself
            write_beat(path)
        await asyncio.sleep(every_s)


@contextlib.asynccontextmanager
async def heartbeat(
    name: str,
    *,
    directory: Path = DEFAULT_DIR,
    every_s: float = DEFAULT_EVERY_S,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    check_s: float = DEFAULT_CHECK_S,
    watchdog: bool = True,
    exit_fn: Callable[[int], object] = os._exit,
) -> AsyncIterator[Path]:
    """Beats while the body runs; the file is removed on a clean stop.

    ``exit_fn`` defaults to :func:`os._exit`: a stalled loop cannot run ``finally`` blocks or
    shutdown hooks anyway, and Docker's restart policy brings the service back.
    """
    if every_s >= max_age_s:
        raise ValueError("every_s must be shorter than max_age_s")
    path = heartbeat_path(name, directory)
    dog = (
        _Watchdog(name, max_age_s=max_age_s, check_s=check_s, exit_fn=exit_fn) if watchdog else None
    )
    task = asyncio.create_task(
        _beat_forever(path, every_s, dog.beat if dog else lambda: None), name=f"heartbeat-{name}"
    )
    if dog is not None:
        dog.start()
    try:
        yield path
    finally:
        if dog is not None:
            dog.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
