from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from polytranslate.core.config import (
    SECRETS_DIR_ENV,
    Environment,
    LogFormat,
    Settings,
    get_settings,
)
from polytranslate.security.keyring import KeyRing, generate_key
from tests.conftest import DEV_PG, SettingsFactory

STRONG = "A" * 24
KEYS = KeyRing({1: generate_key()}).serialize().get_secret_value().strip()


def test_defaults(make_settings: SettingsFactory) -> None:
    settings = make_settings()
    assert settings.environment is Environment.DEV
    assert settings.log_format is LogFormat.JSON
    assert settings.postgres_host == "postgres"
    assert settings.admin_ids == ()


def test_db_credentials_are_required() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, _secrets_dir=None)
    missing = {err["loc"][0] for err in info.value.errors()}
    assert {"postgres_pw", "redis_pw"} <= missing


def test_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PW", "p")
    monkeypatch.setenv("REDIS_PW", "r")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("ADMIN_IDS", "11, 22;33")
    monkeypatch.setenv("TELEGRAM_API_ID", "")  # empty values are ignored
    settings = get_settings()
    assert settings.log_level == "DEBUG"
    assert settings.admin_ids == (11, 22, 33)
    assert settings.telegram_api_id is None
    assert get_settings() is settings


def test_reads_dotenv_file() -> None:
    lines = ["POSTGRES_PW" + "=from-file", "REDIS_PW" + "=r", ""]
    Path(".env").write_text("\n".join(lines), encoding="utf-8")
    assert get_settings().postgres_pw.get_secret_value() == "from-file"


def test_reads_secret_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "postgres_pw").write_text("pg-from-secret-file\n", encoding="utf-8")
    (secrets / "redis_pw").write_text("redis-from-secret-file", encoding="utf-8")
    monkeypatch.setenv(SECRETS_DIR_ENV, str(secrets))
    settings = get_settings()
    assert settings.postgres_pw.get_secret_value() == "pg-from-secret-file"
    assert settings.redis_pw.get_secret_value() == "redis-from-secret-file"


def test_environment_overrides_secret_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "postgres_pw").write_text("from-file", encoding="utf-8")
    (secrets / "redis_pw").write_text("from-file", encoding="utf-8")
    monkeypatch.setenv(SECRETS_DIR_ENV, str(secrets))
    monkeypatch.setenv("POSTGRES_PW", "from-env")
    assert get_settings().postgres_pw.get_secret_value() == "from-env"


def test_rejects_invalid_admin_ids(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError):
        make_settings(admin_ids="1,abc")
    with pytest.raises(ValidationError):
        make_settings(admin_ids="-5")


def test_telegram_credentials_must_come_together(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        make_settings(telegram_api_id=12345)
    settings = make_settings(telegram_api_id=12345, telegram_api_hash="abc")
    assert settings.telegram_api_id == 12345


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"postgres_pw": "short"}, "POSTGRES_PW is too weak"),
        ({"redis_pw": "change-me-please-now-123"}, "REDIS_PW is too weak"),
        ({"log_level": "DEBUG"}, "DEBUG is not allowed"),
        ({"log_format": "console"}, "LOG_FORMAT must be 'json'"),
    ],
)
def test_prod_guards(
    make_settings: SettingsFactory, overrides: dict[str, str], message: str
) -> None:
    values = {
        "environment": "prod",
        "postgres_pw": STRONG,
        "redis_pw": STRONG,
        "session_keys": KEYS,
    }
    values.update(overrides)
    with pytest.raises(ValidationError, match=message):
        make_settings(**values)


def test_prod_requires_session_keys(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="SESSION_KEYS is required"):
        make_settings(environment="prod", postgres_pw=STRONG, redis_pw=STRONG)


def test_prod_accepts_strong_config(make_settings: SettingsFactory) -> None:
    # Phase 5: prod refuses the offline "mock" engine, so a real one must be configured.
    settings = make_settings(
        environment="prod",
        postgres_pw=STRONG,
        redis_pw=STRONG,
        session_keys=KEYS,
        translation_providers="libretranslate",
        libretranslate_url="http://libretranslate:5000",
    )
    assert settings.environment is Environment.PROD
    assert settings.key_ring().active_version == 1
    assert settings.translation_providers == ("libretranslate",)


def test_prod_refuses_default_mock_engine(make_settings: SettingsFactory) -> None:
    with pytest.raises(ValidationError, match="must not contain 'mock' in prod"):
        make_settings(environment="prod", postgres_pw=STRONG, redis_pw=STRONG, session_keys=KEYS)


def test_invalid_session_keys_fail_without_echo(make_settings: SettingsFactory) -> None:
    bad = "1:" + "QUJD" * 4  # valid base64, wrong length
    with pytest.raises(ValidationError, match="SESSION_KEYS is invalid") as info:
        make_settings(session_keys=bad)
    assert "QUJD" not in str(info.value)


def test_session_keys_from_secret_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "postgres_pw").write_text("p", encoding="utf-8")
    (secrets / "redis_pw").write_text("r", encoding="utf-8")
    (secrets / "session_keys").write_text(KEYS + "\n", encoding="utf-8")
    monkeypatch.setenv(SECRETS_DIR_ENV, str(secrets))
    settings = get_settings()
    assert settings.key_ring().versions == (1,)
    assert settings.safe_summary()["session_key_versions"] == [1]
    assert KEYS.split(":", 1)[1] not in repr(settings) + str(settings.safe_summary())


def test_secrets_never_in_repr_or_summary(make_settings: SettingsFactory) -> None:
    settings = make_settings(bot_token="123456:TOPSECRETVALUE")
    rendered = repr(settings) + str(settings) + str(settings.safe_summary())
    assert DEV_PG not in rendered
    assert "TOPSECRETVALUE" not in rendered
    assert settings.safe_summary()["bot_token_configured"] is True


def test_dsn_is_secret_and_quoted(make_settings: SettingsFactory) -> None:
    settings = make_settings(postgres_pw="p@ss:w/rd", redis_pw="r@1")
    dsn = settings.postgres_dsn()
    assert "p@ss" not in repr(dsn)
    expected_pg = "postgresql://polytranslate:" + "p%40ss%3Aw%2Frd" + "@postgres:5432/polytranslate"
    assert dsn.get_secret_value() == expected_pg
    assert (
        settings.postgres_dsn("postgresql+asyncpg")
        .get_secret_value()
        .startswith("postgresql+asyncpg://")
    )
    expected_redis = "redis://:" + "r%401" + "@redis:6379/0"
    assert settings.redis_url().get_secret_value() == expected_redis


def test_settings_are_immutable(make_settings: SettingsFactory) -> None:
    settings = make_settings()
    with pytest.raises(ValidationError):
        settings.log_level = "ERROR"  # type: ignore[misc]
