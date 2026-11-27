"""What a worker did with one outbox job; also the Taskiq task result (ADR-0003)."""

from __future__ import annotations

import enum


class JobOutcome(enum.StrEnum):
    DONE = "done"
    RETRY = "retry"
    FAILED = "failed"
    MISSING = "missing"  # no such job row
    ALREADY_FINISHED = "already_finished"
