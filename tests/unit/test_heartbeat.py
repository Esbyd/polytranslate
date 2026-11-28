"""Service heartbeat, watchdog and the ``healthcheck`` CLI command (Phase 9)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from polytranslate.apps.cli import main
from polytranslate.core import heartbeat as hb


def test_path_rejects_unknown_service(tmp_path: Path) -> None:
    assert hb.heartbeat_path("relay", tmp_path) == tmp_path / "relay"
    with pytest.raises(ValueError, match="unknown service"):
        hb.heartbeat_path("../etc", tmp_path)


def test_beat_round_trip_and_age(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "relay"
    hb.write_beat(path, now=1000.0)
    assert hb.beat_age(path, now=1012.5) == pytest.approx(12.5)
    assert hb.is_alive(path, max_age_s=60, now=1059.0)
    assert not hb.is_alive(path, max_age_s=60, now=1061.0)
    # A clock that went backwards never yields a negative age.
    assert hb.beat_age(path, now=900.0) == 0.0
    assert not list(path.parent.glob(".*.tmp")), "temporary file left behind"


def test_missing_or_garbled_beat_is_not_alive(tmp_path: Path) -> None:
    path = tmp_path / "bot"
    assert hb.beat_age(path) is None
    assert not hb.is_alive(path)
    path.write_text("not-a-number", encoding="ascii")
    assert hb.beat_age(path) is None


async def test_heartbeat_writes_while_running_and_cleans_up(tmp_path: Path) -> None:
    async with hb.heartbeat("janitor", directory=tmp_path, every_s=0.01, watchdog=False) as path:
        await asyncio.sleep(0.05)
        assert hb.is_alive(path, max_age_s=5)
    assert not path.exists()


async def test_heartbeat_rejects_interval_not_below_max_age(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="shorter"):
        async with hb.heartbeat("relay", directory=tmp_path, every_s=60, max_age_s=60):
            pass


async def test_watchdog_exits_when_the_loop_stalls(tmp_path: Path) -> None:
    exited: list[int] = []
    fired = threading.Event()

    def fake_exit(code: int) -> None:
        exited.append(code)
        fired.set()

    async with hb.heartbeat(
        "translator",
        directory=tmp_path,
        every_s=0.02,
        max_age_s=0.1,
        check_s=0.02,
        exit_fn=fake_exit,
    ):
        await asyncio.sleep(0.15)  # the loop keeps beating: no exit
        assert exited == []
        # Block the event loop: the heartbeat task cannot run, the watchdog thread notices.
        assert fired.wait(timeout=2.0)
    assert exited == [hb.EXIT_STALLED]


async def test_watchdog_stays_quiet_on_a_clean_stop(tmp_path: Path) -> None:
    exited: list[int] = []
    async with hb.heartbeat(
        "deliverer",
        directory=tmp_path,
        every_s=0.01,
        max_age_s=0.2,
        check_s=0.01,
        exit_fn=exited.append,
    ):
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)  # longer than max_age: a leftover watchdog would fire now
    assert exited == []


def test_healthcheck_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["healthcheck", "relay", "--dir", str(tmp_path), "--max-age", "60"]
    assert main(args) == 1
    assert "no heartbeat" in capsys.readouterr().out

    hb.write_beat(tmp_path / "relay")
    assert main(args) == 0
    assert "relay: ok" in capsys.readouterr().out

    hb.write_beat(tmp_path / "relay", now=0.0)
    assert main(args) == 1
    assert "stale heartbeat" in capsys.readouterr().out


def test_healthcheck_needs_no_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It runs inside every container every 30 s: it must not load settings or secrets."""

    def boom() -> None:
        raise AssertionError("settings loaded")

    monkeypatch.setattr("polytranslate.apps.cli.get_settings", boom)
    hb.write_beat(tmp_path / "bot")
    assert main(["healthcheck", "bot", "--dir", str(tmp_path)]) == 0


def test_healthcheck_rejects_unknown_service() -> None:
    with pytest.raises(SystemExit):
        main(["healthcheck", "postgres"])
