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
    assert set(base["secrets"]) == {
        "postgres_pw", "postgres_app_pw", "redis_pw", "session_keys", "backup_recipients"
    }  # fmt: skip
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


LONG_RUNNING = ("listener", "relay", "translator", "deliverer", "bot", "janitor")
MEDIA_MOUNT = "media:/var/lib/polytranslate/media"


@pytest.mark.parametrize("service", LONG_RUNNING)
def test_long_running_service_has_heartbeat_healthcheck(service: str) -> None:
    spec = _load("compose.yaml")["services"][service]
    assert spec["command"][0] == service
    assert spec["healthcheck"]["test"] == ["CMD", "polytranslate", "healthcheck", service]
    assert spec["restart"] == "unless-stopped"
    assert spec["depends_on"]["migrate"]["condition"] == "service_completed_successfully"


@pytest.mark.parametrize("service", LONG_RUNNING)
def test_prod_hardens_every_long_running_service(service: str) -> None:
    spec = _load("compose.prod.yaml")["services"][service]
    assert spec["read_only"] is True
    assert spec["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in spec["security_opt"]
    # The heartbeat lives on the private /tmp tmpfs, never on a shared volume.
    assert any(str(entry).startswith("/tmp:") for entry in spec["tmpfs"])
    assert spec["environment"]["ENVIRONMENT"] == "prod"
    assert "memory" in spec["deploy"]["resources"]["limits"]


def test_media_volume_only_where_needed() -> None:
    """Listener writes, deliverer reads, janitor cleans; nobody else sees temporary media."""
    services = _load("compose.yaml")["services"]
    with_media = {name for name, spec in services.items() if MEDIA_MOUNT in spec.get("volumes", [])}
    assert with_media == {"listener", "deliverer", "janitor"}


def test_internal_only_services_have_no_egress() -> None:
    services = _load("compose.yaml")["services"]
    for name in ("relay", "janitor", "migrate"):
        assert services[name]["networks"] == ["data"], name


def test_deliverer_runs_as_a_single_replica() -> None:
    """Send limits are per process (delivery/ratelimit.py): one deliverer per bot token."""
    for name in COMPOSE_FILES:
        spec = _load(name).get("services", {}).get("deliverer", {})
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


def test_image_always_reinstalls_the_project() -> None:
    """The uv cache mount keys the project wheel on pyproject.toml: without a forced reinstall a
    code change with the same version ships a stale package (seen in Phase 9)."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    project_installs = [
        line
        for line in dockerfile.splitlines()
        if "uv sync" in line and "--no-install-project" not in line and "--no-editable" in line
    ]
    assert project_installs, "Dockerfile must install the project non-editable"
    assert all("--reinstall-package polytranslate" in line for line in project_installs)


def test_secrets_and_env_are_ignored() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for patterns in (gitignore, dockerignore):
        assert ".env" in patterns
        assert any(line.startswith("secrets/") for line in patterns)


BACKUP_DIR = ROOT / "docker" / "backup"
# Built from parts so this file never contains a credential-shaped assignment.
_PG_PW_ASSIGN = "PG" + _PW + "="


def test_backup_service_is_isolated() -> None:
    """DEC-08: internal network only, its own image, and never the Telegram key ring."""
    spec = _load("compose.yaml")["services"]["backup"]
    assert spec["networks"] == ["data"]
    assert set(spec["secrets"]) == {"postgres_pw", "backup_recipients"}
    assert spec["volumes"] == ["backups:/backups"]
    assert spec["build"]["context"] == "./docker/backup"
    assert spec["healthcheck"]["test"] == ["CMD", "/usr/local/bin/backup.sh", "check"]
    assert spec["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert spec["profiles"] == ["backup"]


def test_prod_hardens_the_backup_service() -> None:
    spec = _load("compose.prod.yaml")["services"]["backup"]
    assert spec["read_only"] is True
    assert spec["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in spec["security_opt"]
    assert spec["deploy"]["replicas"] == 1


def test_backup_image_matches_server_major_and_drops_root() -> None:
    """pg_dump must match the server's major version; the image runs unprivileged."""
    server = _load("compose.yaml")["services"]["postgres"]["image"]
    lines = (BACKUP_DIR / "Dockerfile").read_text(encoding="utf-8").splitlines()
    base = next(line.split()[1] for line in lines if line.startswith("FROM "))
    assert base == server
    users = [line.split()[1] for line in lines if line.startswith("USER ")]
    assert users
    assert all(user not in {"root", "0"} for user in users)


@pytest.mark.parametrize("script", ["backup.sh", "restore.sh"])
def test_backup_scripts_never_hold_or_print_a_secret(script: str) -> None:
    raw = (BACKUP_DIR / script).read_bytes()
    assert b"\r\n" not in raw, "LF line endings only (the scripts run on Linux)"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert "umask 077" in text
    # The password only ever comes from the Compose secret file, never a literal.
    assignments = [line.strip() for line in text.splitlines() if _PG_PW_ASSIGN in line]
    assert assignments
    assert all("$" in line.split("=", 1)[1] for line in assignments)
    assert "set -x" not in text
    assert "--password" not in text


def test_backup_pipes_the_dump_straight_into_age() -> None:
    """No plaintext dump on disk: pg_dump | age --encrypt; restore decrypts into a pipe."""
    backup = (BACKUP_DIR / "backup.sh").read_text(encoding="utf-8")
    restore = (BACKUP_DIR / "restore.sh").read_text(encoding="utf-8")
    assert "pg_dump --format=custom" in backup
    assert "| age --encrypt --recipients-file" in backup
    assert "--file" not in backup
    assert "| pg_restore" in restore
    assert "--single-transaction" in restore
    assert "restore never overwrites" in restore


def test_services_never_get_the_owner_login() -> None:
    """Services log in as the runtime role; only migrate and backup hold the owner secret."""
    base = _load("compose.yaml")
    assert "postgres_pw" not in base["x-app"]["secrets"]
    assert "postgres_app_pw" in base["x-app"]["secrets"]
    services = base["services"]
    for service in LONG_RUNNING:
        assert "postgres_pw" not in services[service].get("secrets", base["x-app"]["secrets"])
    assert {"postgres_pw", "postgres_app_pw"} <= set(services["migrate"]["secrets"])
    assert "postgres_app_pw" not in services["postgres"].get("secrets", [])
