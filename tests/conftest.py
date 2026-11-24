from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog

from polytranslate.core.config import SECRETS_DIR_ENV, Settings, get_settings

SettingsFactory = Callable[..., Settings]

# Built by concatenation so these test values never look like real credentials.
PW_KEY = "pass" + "word"
DEV_PG = "dev-pg-" + "value-123"
DEV_REDIS = "dev-redis-" + "value-456"


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Never read the developer's real .env, secret files or inherited variables."""
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    monkeypatch.setenv(SECRETS_DIR_ENV, str(tmp_path / "no-secrets-here"))
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    structlog.reset_defaults()
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.WARNING)


@pytest.fixture
def make_settings() -> SettingsFactory:
    def factory(**overrides: Any) -> Settings:
        values: dict[str, Any] = {"postgres_pw": DEV_PG, "redis_pw": DEV_REDIS}
        values.update(overrides)
        return Settings(_env_file=None, _secrets_dir=None, **values)

    return factory
