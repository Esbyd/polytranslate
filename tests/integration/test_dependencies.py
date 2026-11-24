"""Real connectivity checks. Run inside the compose network:

    docker compose -f compose.yaml -f compose.dev.yaml run --rm -e PT_INTEGRATION=1 tools \
        pytest -m integration
"""

from __future__ import annotations

import os

import pytest

from polytranslate.apps import cli
from polytranslate.core.config import DEFAULT_SECRETS_DIR, SECRETS_DIR_ENV

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("PT_INTEGRATION") != "1", reason="PT_INTEGRATION != 1"),
]


def test_doctor_against_real_services(monkeypatch: pytest.MonkeyPatch) -> None:
    # The autouse fixture hides secrets; restore the real secrets directory here.
    monkeypatch.setenv(SECRETS_DIR_ENV, os.environ.get("PT_REAL_SECRETS_DIR", DEFAULT_SECRETS_DIR))
    for name in ("POSTGRES_HOST", "REDIS_HOST"):
        monkeypatch.setenv(name, name.split("_")[0].lower())
    assert cli.main(["doctor", "--wait", "30"]) == 0
