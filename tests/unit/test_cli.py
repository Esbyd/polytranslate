from __future__ import annotations

import json
from pathlib import Path

import pytest

from polytranslate.apps import cli
from polytranslate.core.config import SECRETS_DIR_ENV, Settings
from polytranslate.security.keyring import KeyRing


def test_config_check_prints_safe_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PW", "very-hidden-pg")
    monkeypatch.setenv("REDIS_PW", "very-hidden-redis")
    assert cli.main(["config-check"]) == 0
    out, err = capsys.readouterr()
    summary = json.loads(out)
    assert summary["environment"] == "dev"
    assert "very-hidden" not in out + err


def test_invalid_config_does_not_echo_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("POSTGRES_PW", "weakpg")
    monkeypatch.setenv("REDIS_PW", "weakredis")
    assert cli.main(["config-check"]) == 2
    _, err = capsys.readouterr()
    assert "invalid configuration" in err
    assert "weakpg" not in err
    assert "weakredis" not in err


def test_doctor_reports_success_and_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POSTGRES_PW", "p")
    monkeypatch.setenv("REDIS_PW", "hiddenredis")

    async def ok(_settings: Settings, _timeout: float) -> None:
        return None

    async def broken(settings: Settings, _timeout: float) -> None:
        raise ConnectionRefusedError(f"{settings.redis_url().get_secret_value()} refused")

    monkeypatch.setattr(cli, "_check_postgres", ok)
    monkeypatch.setattr(cli, "_check_redis", ok)
    assert cli.main(["doctor"]) == 0

    monkeypatch.setattr(cli, "_check_redis", broken)
    assert cli.main(["doctor", "--wait", "0"]) == 1
    _, err = capsys.readouterr()
    assert "doctor_failed" in err
    assert "hiddenredis" not in err


def test_gen_secrets_creates_and_never_overwrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "secrets"
    assert cli.main(["gen-secrets", "--dir", str(target)]) == 0
    first = {name: (target / name).read_text(encoding="utf-8") for name in cli.SECRET_FILES}
    assert all(len(value) >= 40 for value in first.values())
    assert first["postgres_pw"] != first["redis_pw"]

    (target / "redis_pw").write_text("kept-by-user", encoding="utf-8")
    assert cli.main(["gen-secrets", "--dir", str(target)]) == 0
    assert (target / "postgres_pw").read_text(encoding="utf-8") == first["postgres_pw"]
    assert (target / "redis_pw").read_text(encoding="utf-8") == "kept-by-user"

    out = capsys.readouterr().out
    assert "kept (already exists)" in out
    assert first["postgres_pw"] not in out
    assert KeyRing.parse(first["session_keys"]).versions == (1,)


def test_gen_secrets_refuses_a_folder_docker_left_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Docker creates an empty folder when a `secrets:` file is missing (seen in Phase 3).
    target = tmp_path / "secrets"
    (target / "session_keys").mkdir(parents=True)
    assert cli.main(["gen-secrets", "--dir", str(target)]) == 2
    err = capsys.readouterr().err
    assert "session_keys" in err
    assert "is a folder, not a file" in err
    # Nothing is written while the path is blocked.
    assert not (target / "postgres_pw").exists()
    assert not (target / "redis_pw").exists()

    assert cli.main(["add-session-key", "--dir", str(target)]) == 2
    assert "is a folder, not a file" in capsys.readouterr().err

    (target / "session_keys").rmdir()
    assert cli.main(["gen-secrets", "--dir", str(target)]) == 0
    assert (target / "session_keys").is_file()


def test_add_session_key_rotates_and_keeps_old_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "secrets"
    assert cli.main(["add-session-key", "--dir", str(target)]) == 2
    assert "gen-secrets" in capsys.readouterr().err

    cli.generate_secrets(target)
    before = KeyRing.parse((target / "session_keys").read_text(encoding="utf-8"))
    assert cli.main(["add-session-key", "--dir", str(target)]) == 0
    after = KeyRing.parse((target / "session_keys").read_text(encoding="utf-8"))
    assert after.versions == (1, 2)
    assert after.key(1) == before.key(1)
    out = capsys.readouterr().out
    assert "version 2" in out
    assert after.serialize().get_secret_value().split("\n")[1] not in out
    assert not list(target.glob(".*.tmp"))


def test_config_check_reports_key_versions_not_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "secrets"
    cli.generate_secrets(target)
    monkeypatch.setenv(SECRETS_DIR_ENV, str(target))
    assert cli.main(["config-check"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["session_key_versions"] == [1]
    key_text = (target / "session_keys").read_text(encoding="utf-8").strip().split(":", 1)[1]
    assert key_text not in out
