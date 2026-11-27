"""Temporary media storage and the TTL janitor (Phase 8, DEC-04, NFR-015)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from polytranslate.media.janitor import Janitor, JanitorConfig
from polytranslate.media.storage import PART_SUFFIX, MediaStorage, MediaTooLargeError


async def stream(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def files_under(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# ------------------------------------------------------------------ storage
def test_relative_path_is_user_and_media_id() -> None:
    assert MediaStorage.relative_path(7, 42) == "7/42"
    with pytest.raises(ValueError, match="positive"):
        MediaStorage.relative_path(0, 1)
    with pytest.raises(ValueError, match="positive"):
        MediaStorage.relative_path(1, -1)


@pytest.mark.parametrize("relative", ["../escape", "7/../../escape", ".", ""])
def test_paths_outside_the_root_are_refused(tmp_path: Path, relative: str) -> None:
    storage = MediaStorage(tmp_path / "media")
    with pytest.raises(ValueError, match="outside"):
        storage.resolve(relative)


async def test_write_stores_the_whole_file(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    size = await storage.write("7/42", stream(b"abc", b"defg"), max_bytes=100)
    assert size == 7
    assert (tmp_path / "7" / "42").read_bytes() == b"abcdefg"
    assert files_under(tmp_path) == ["7/42"]  # no .part file left behind


async def test_write_replaces_an_existing_file(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    await storage.write("7/42", stream(b"old content"), max_bytes=100)
    assert await storage.write("7/42", stream(b"new"), max_bytes=100) == 3
    assert (tmp_path / "7" / "42").read_bytes() == b"new"


async def test_write_over_the_limit_leaves_nothing(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    with pytest.raises(MediaTooLargeError):
        await storage.write("7/42", stream(b"12345", b"67890"), max_bytes=8)
    assert files_under(tmp_path) == []


async def test_failing_stream_leaves_nothing(tmp_path: Path) -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"part"
        raise ConnectionError("network gone")

    storage = MediaStorage(tmp_path)
    with pytest.raises(ConnectionError):
        await storage.write("7/42", broken(), max_bytes=100)
    assert files_under(tmp_path) == []


async def test_write_closes_the_stream(tmp_path: Path) -> None:
    closed: list[bool] = []

    async def chunks() -> AsyncIterator[bytes]:
        try:
            yield b"a" * 10
            yield b"b" * 10
        finally:
            closed.append(True)

    storage = MediaStorage(tmp_path)
    with pytest.raises(MediaTooLargeError):
        await storage.write("7/42", chunks(), max_bytes=12)
    assert closed == [True]  # the download is not left running


async def test_remove_reports_a_missing_file(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    await storage.write("7/42", stream(b"x"), max_bytes=10)
    assert await storage.remove("7/42") is True
    assert await storage.remove("7/42") is False


def _age(path: Path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_sweep_removes_only_old_files(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    (tmp_path / "7").mkdir()
    old_file = tmp_path / "7" / "1"
    fresh_file = tmp_path / "7" / "2"
    stale_part = tmp_path / "7" / f"3.abcd{PART_SUFFIX}"
    for path in (old_file, fresh_file, stale_part):
        path.write_bytes(b"x")
    _age(old_file, 7200)
    _age(stale_part, 7200)

    assert storage.sweep(older_than_s=3600) == 2
    assert files_under(tmp_path) == ["7/2"]
    assert (tmp_path / "7").is_dir()  # still holds a file


def test_sweep_removes_old_empty_folders(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    old_dir = tmp_path / "7"
    fresh_dir = tmp_path / "8"
    old_dir.mkdir()
    fresh_dir.mkdir()
    _age(old_dir, 7200)
    assert storage.sweep(older_than_s=3600) == 0
    assert not old_dir.exists()
    assert fresh_dir.is_dir()  # may be about to receive a download
    assert tmp_path.is_dir()  # the root is never removed


def test_sweep_without_a_volume_is_a_no_op(tmp_path: Path) -> None:
    assert MediaStorage(tmp_path / "missing").sweep(older_than_s=1) == 0


# ------------------------------------------------------------------ janitor
class FakeJanitorStore:
    def __init__(self) -> None:
        self.expired: list[tuple[int, str]] = []
        self.forgotten: list[int] = []
        self.pending_expired = 0
        self.old_messages = 0
        self.old_jobs = 0
        self.fail: set[str] = set()
        self.calls: list[str] = []

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise ConnectionError("database away")

    async def expired_files(self, limit: int) -> list[tuple[int, str]]:
        self._step("expired_files")
        rows, self.expired = self.expired[:limit], self.expired[limit:]
        return rows

    async def forget_file(self, media_id: int) -> None:
        self._step("forget_file")
        self.forgotten.append(media_id)

    async def expire_pending(self, ttl_s: int) -> int:
        self._step("expire_pending")
        count, self.pending_expired = self.pending_expired, 0
        return count

    async def delete_old_messages(self, retention_days: int, limit: int) -> int:
        self._step("delete_old_messages")
        count = min(limit, self.old_messages)
        self.old_messages -= count
        return count

    async def delete_old_jobs(self, retention_days: int, limit: int) -> int:
        self._step("delete_old_jobs")
        count = min(limit, self.old_jobs)
        self.old_jobs -= count
        return count


@pytest.mark.parametrize(
    "kwargs",
    [
        {"media_ttl_s": 0},
        {"retention_days": 0},
        {"every_s": 0},
        {"batch": 0},
        {"max_batches": 0},
    ],
)
def test_janitor_config_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="positive"):
        JanitorConfig(**kwargs)


async def test_expired_files_are_removed_and_forgotten(tmp_path: Path) -> None:
    storage = MediaStorage(tmp_path)
    await storage.write("7/1", stream(b"x"), max_bytes=10)
    store = FakeJanitorStore()
    store.expired = [(1, "7/1"), (2, "7/2")]  # the second file is already gone

    report = await Janitor(store, storage).run_once()

    assert report.files_removed == 1
    assert report.files_missing == 1
    assert store.forgotten == [1, 2]
    assert files_under(tmp_path) == []
    assert report.errors == []


async def test_a_path_outside_the_volume_is_only_cleared(tmp_path: Path) -> None:
    outside = tmp_path / "keep"
    outside.write_bytes(b"x")
    store = FakeJanitorStore()
    store.expired = [(1, "../keep")]

    report = await Janitor(store, MediaStorage(tmp_path / "media")).run_once()

    assert outside.exists()
    assert report.files_missing == 1
    assert store.forgotten == [1]


async def test_rows_are_deleted_in_bounded_batches(tmp_path: Path) -> None:
    store = FakeJanitorStore()
    store.old_messages = 25
    store.old_jobs = 4
    store.pending_expired = 3
    config = JanitorConfig(batch=10, max_batches=2)

    report = await Janitor(store, MediaStorage(tmp_path), config).run_once()

    assert report.messages_deleted == 20  # two batches this round, the rest next round
    assert store.old_messages == 5
    assert report.jobs_deleted == 4
    assert report.media_expired == 3

    second = await Janitor(store, MediaStorage(tmp_path), config).run_once()
    assert second.messages_deleted == 5


async def test_expired_files_are_batched(tmp_path: Path) -> None:
    store = FakeJanitorStore()
    store.expired = [(i, f"7/{i}") for i in range(1, 6)]
    config = JanitorConfig(batch=2, max_batches=10)

    report = await Janitor(store, MediaStorage(tmp_path), config).run_once()

    assert report.files_missing == 5
    assert store.calls.count("expired_files") == 3  # 2 + 2 + 1


async def test_orphans_older_than_twice_the_ttl_are_swept(tmp_path: Path) -> None:
    (tmp_path / "7").mkdir()
    orphan = tmp_path / "7" / "9"
    recent = tmp_path / "7" / "10"
    orphan.write_bytes(b"x")
    recent.write_bytes(b"x")
    _age(orphan, 3 * 3600)
    _age(recent, 1.5 * 3600)  # past the TTL but not twice: step 1 owns it

    report = await Janitor(
        FakeJanitorStore(), MediaStorage(tmp_path), JanitorConfig(media_ttl_s=3600)
    ).run_once()

    assert report.orphans_removed == 1
    assert files_under(tmp_path) == ["7/10"]


async def test_a_failing_step_does_not_stop_the_others(tmp_path: Path) -> None:
    store = FakeJanitorStore()
    store.fail = {"expired_files", "delete_old_messages"}
    store.old_jobs = 2

    report = await Janitor(store, MediaStorage(tmp_path)).run_once()

    assert report.errors == ["files", "messages"]
    assert report.jobs_deleted == 2
    assert "expire_pending" in store.calls


async def test_run_repeats_until_stopped(tmp_path: Path) -> None:
    store = FakeJanitorStore()
    stop = asyncio.Event()
    janitor = Janitor(store, MediaStorage(tmp_path), JanitorConfig(every_s=0.01))
    task = asyncio.create_task(janitor.run(stop))
    for _ in range(200):
        if store.calls.count("expire_pending") >= 2:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 2.0)
    assert store.calls.count("expire_pending") >= 2
