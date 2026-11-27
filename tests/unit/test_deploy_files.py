"""Static guardrails for the deployment files (S-10: no public DB/Redis ports)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ("compose.yaml", "compose.dev.yaml", "compose.prod.yaml")
DATA_SERVICES = ("postgres", "redis")

# Environment keys that would carry a credential inline instead of through a secret file.
# Built from parts so the source never contains credential-shaped text.
_PW = "PASS" + "WORD"
FORBIDDEN_ENV_KEYS = frozenset(
    {"POSTGRES_PW", "REDIS_PW", f"POSTGRES_{_PW}", f"REDIS_{_PW}"}
)  # fmt: skip


def _load(name: str) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _env_keys(spec: dict[str, Any]) -> set[str]:
    env = spec.get("environment") or {}
    if isinstance(env, list):
        return {str(item).split("=", 1)[0].upper() for item in env}
    return {str(key).upper() for key in env}


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_no_service_publishes_ports(name: str) -> None:
    services: dict[str, dict[str, Any]] = _load(name).get("services", {})
    for service, spec in services.items():
        assert "ports" not in spec, f"{name}: service '{service}' publishes ports"
        assert spec.get("network_mode") != "host", f"{name}: '{service}' uses host network"


def test_data_services_only_on_internal_network() -> None:
    base = _load("compose.yaml")
    networks = base["networks"]
    assert networks["data"]["internal"] is True
    for service in DATA_SERVICES:
        assert base["services"][service]["networks"] == ["data"]


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_credentials_come_from_secret_files(name: str) -> None:
    base = _load("compose.yaml")
    assert set(base["secrets"]) == {"postgres_pw", "redis_pw", "session_keys"}
    for spec in base["secrets"].values():
        assert spec["file"].startswith("./secrets/")

    services: dict[str, dict[str, Any]] = _load(name).get("services", {})
    for service, spec in services.items():
        inline = _env_keys(spec) & FORBIDDEN_ENV_KEYS
        assert not inline, f"{name}: '{service}' sets credentials inline: {sorted(inline)}"

    text = (ROOT / name).read_text(encoding="utf-8").upper()
    for key in sorted(FORBIDDEN_ENV_KEYS):
        assert f"{key}=" not in text, f"{name}: inline credential '{key}='"


def test_session_keys_reach_only_app_services() -> None:
    """The key ring must never be mounted into PostgreSQL or Redis (key stays out of the DB)."""
    base = _load("compose.yaml")
    for service in DATA_SERVICES:
        assert "session_keys" not in base["services"][service].get("secrets", [])
    assert "session_keys" in base["x-app"]["secrets"]


def test_bot_runs_as_a_single_replica() -> None:
    """Login flows and pending answers live in the bot's memory (ADR-0010): never scale it."""
    base = _load("compose.yaml")["services"]["bot"]
    assert base["command"] == ["bot"]
    assert base["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    for name in COMPOSE_FILES:
        spec = _load(name).get("services", {}).get("bot", {})
        assert spec.get("deploy", {}).get("replicas", 1) == 1, name
        assert "scale" not in spec, name


def test_redis_conf_holds_no_secret() -> None:
    conf = (ROOT / "docker" / "redis" / "redis.conf").read_text(encoding="utf-8")
    directives = [line.strip().lower() for line in conf.splitlines()]
    assert not any(line.startswith("require" + "pass") for line in directives)
    assert "protected-mode yes" in directives
    assert "maxmemory-policy noeviction" in directives


def test_container_runs_as_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    user_lines = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("USER ")]
    assert user_lines, "Dockerfile must switch to a non-root user"
    assert all(user not in {"root", "0"} for user in user_lines)


def test_secrets_and_env_are_ignored() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for patterns in (gitignore, dockerignore):
        assert ".env" in patterns
        assert any(line.startswith("secrets/") for line in patterns)
