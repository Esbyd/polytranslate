"""Typed runtime configuration (pydantic-settings).

Sources, highest priority first: explicit init kwargs, environment variables, a local
``.env`` file, then secret files in the secrets directory (``/run/secrets`` inside Docker,
overridable with ``PT_SECRETS_DIR``). Database and Redis credentials are expected as secret
files (``postgres_pw`` / ``redis_pw``), never in ``.env`` or compose files.

Secrets are held as :class:`~pydantic.SecretStr` so they never appear in ``repr``/logs.
See docs/adr/0004-configuration-and-secrets.md.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Final, Literal, Self
from urllib.parse import quote

from pydantic import Field, PositiveInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from polytranslate.core.errors import KeyRingError
from polytranslate.security.keyring import KeyRing

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

SECRETS_DIR_ENV: Final = "PT_SECRETS_DIR"
DEFAULT_SECRETS_DIR: Final = "/run/secrets"

_MIN_PROD_SECRET_LEN: Final = 16
_ROLE_NAME: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_WEAK_SECRETS: Final = frozenset({"password", "postgres", "redis", "secret", "changeme", "admin"})
# Paid engines are added only after the product owner allows paid usage (SRS appendix B).
KNOWN_PROVIDERS: Final = frozenset({"mock", "libretranslate", "ollama"})


class Environment(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


class Settings(BaseSettings):
    """Process-wide settings. Construct via :func:`get_settings`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        # Never echo raw inputs (which may be secrets) in str(ValidationError).
        hide_input_in_errors=True,
    )

    # --- runtime ---------------------------------------------------------
    environment: Environment = Environment.DEV
    service_name: str = "polytranslate"
    log_level: LogLevel = "INFO"
    log_format: LogFormat = LogFormat.JSON

    # --- PostgreSQL (internal Docker network only) -----------------------
    postgres_host: str = "postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "polytranslate"
    postgres_user: str = "polytranslate"
    # Owner login (superuser in the official image): `migrate`, backups and operators only.
    # Long-running services get the runtime login below and never see this secret (Phase 9).
    postgres_pw: SecretStr | None = None
    # Runtime login (db/login_role.py): NOSUPERUSER, NOINHERIT, NOBYPASSRLS, may only SET ROLE
    # to the RLS-bound application role. Created and kept in sync by `migrate upgrade`.
    postgres_app_user: str = "polytranslate_runtime"
    postgres_app_pw: SecretStr | None = None

    # --- Redis (internal Docker network only, AUTH mandatory) ------------
    redis_host: str = "redis"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_db: int = Field(default=0, ge=0, le=15)
    redis_pw: SecretStr

    # --- session encryption key ring (secret file, ADR-0008) -------------
    session_keys: SecretStr | None = None

    # --- Telegram (required from Phase 3) ---------------------------------
    telegram_api_id: PositiveInt | None = None
    telegram_api_hash: SecretStr | None = None
    bot_token: SecretStr | None = None
    admin_ids: Annotated[tuple[PositiveInt, ...], NoDecode] = ()

    # --- translation gateway (Phase 5, ADR-0012) ----------------------------
    # Engines in fallback order. "mock" is offline and refused in prod.
    translation_providers: Annotated[tuple[str, ...], NoDecode] = ("mock",)
    libretranslate_url: str | None = None  # e.g. http://libretranslate:5000 (self-hosted)
    libretranslate_api_key: SecretStr | None = None
    # Copy prices from the provider's official price page; never guessed (Phase 0 report, 9).
    libretranslate_usd_per_m_chars: Decimal = Field(default=Decimal(0), ge=0)
    # Self-hosted Ollama OpenAI-like local inference endpoint (e.g. http://ollama:11434).
    ollama_url: str | None = None
    ollama_model: str | None = None
    ollama_max_chars: PositiveInt = 6000
    ollama_num_ctx: PositiveInt = 8192
    translation_timeout_s: float = Field(default=30.0, gt=0, le=300)
    translation_max_input_chars: PositiveInt = 20_000
    translation_cache_ttl_s: int = Field(default=7 * 24 * 3600, ge=0)
    shared_cache_enabled: bool = True  # admin switch for the public-channel cache (P0-07)
    translation_worker_concurrency: int = Field(default=8, ge=1, le=256)

    # --- delivery through the bot (Phase 6, NFR-010, NFR-020) ----------------
    # Telegram allows about 20 messages per minute in one group and 30 per second in total;
    # the defaults stay a little below. The limits hold per deliverer process.
    delivery_per_chat_per_minute: int = Field(default=18, ge=1, le=20)
    delivery_global_per_second: int = Field(default=25, ge=1, le=30)
    delivery_max_wait_s: float = Field(default=30.0, ge=0, le=300)
    delivery_worker_concurrency: int = Field(default=8, ge=1, le=256)
    topic_name_template: str = "{title}"  # FR-021: {title} and {username} only

    # --- media (Phase 8, FR-036, C-11, DEC-04) --------------------------------
    # Larger media is not reposted; the translated caption still goes out. The Bot API
    # accepts at most 50 MB per upload, so a higher value is capped there.
    media_max_bytes: int = Field(default=50_000_000, ge=1, le=50_000_000)
    # Shared volume of the listener (writes), the deliverer (reads) and the janitor (deletes).
    media_dir: Path = Path("/var/lib/polytranslate/media")
    # A downloaded file is kept at most this long (DEC-04, S-12); then the janitor removes it.
    media_ttl_s: int = Field(default=24 * 3600, ge=60, le=30 * 24 * 3600)
    media_download_attempts: int = Field(default=3, ge=1, le=10)
    # --- retention and cleanup (NFR-015, DEC-04) --------------------------------
    message_retention_days: int = Field(default=30, ge=1, le=3650)
    cleanup_every_s: float = Field(default=300.0, ge=10, le=86_400)
    # --- monitoring and admin alerts (Phase 9, SRS section 12) ----------------
    # The bot checks pipeline health this often and messages ADMIN_IDS on a problem.
    monitor_every_s: float = Field(default=60.0, ge=10, le=3600)
    alert_cooldown_s: float = Field(default=3600.0, ge=60, le=7 * 86_400)
    alert_backlog_s: float = Field(default=300.0, ge=30, le=86_400)
    # --- default usage limits per user, UTC day / month (DEC-05, P0-03) ------
    quota_daily_count: int | None = Field(default=None, ge=0)
    quota_monthly_count: int | None = Field(default=None, ge=0)
    quota_daily_usd: Decimal | None = Field(default=None, ge=0)
    quota_monthly_usd: Decimal | None = Field(default=None, ge=0)
    quota_warn_ratio: Decimal = Field(default=Decimal("0.8"), gt=0, le=1)
    # --- global cost ceiling across every user combined (Phase 9, S-11) ------
    # Independent of each user's own limit; stops many users who each stay under their own
    # cap but together still overspend. None: no global cap of that kind (risk accepted).
    quota_global_daily_usd: Decimal | None = Field(default=None, ge=0)
    quota_global_monthly_usd: Decimal | None = Field(default=None, ge=0)
    # Operator-flipped stop: blocks every new translation without touching the database or
    # redeploying. For an incident (a runaway provider bill) while the cause is found.
    quota_kill_switch: bool = False

    @field_validator("translation_providers", mode="before")
    @classmethod
    def _parse_providers(cls, value: object) -> object:
        if isinstance(value, str):
            parts = (part.strip().lower() for part in value.replace(";", ",").split(","))
            return tuple(part for part in parts if part)
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("admin_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: object) -> object:
        if isinstance(value, str):
            parts = (part.strip() for part in value.replace(";", ",").split(","))
            return tuple(part for part in parts if part)
        if isinstance(value, int):
            return (value,)
        return value

    @field_validator("postgres_app_user")
    @classmethod
    def _check_role_name(cls, value: str) -> str:
        if not _ROLE_NAME.fullmatch(value):
            raise ValueError("must be a lower-case PostgreSQL identifier (a-z, 0-9, _)")
        return value

    def _check_postgres_logins(self) -> None:
        if self.postgres_pw is None and self.postgres_app_pw is None:
            raise ValueError("POSTGRES_PW or POSTGRES_APP_PW is required")
        if self.postgres_app_user == self.postgres_user:
            raise ValueError("POSTGRES_APP_USER must differ from POSTGRES_USER (the owner)")
        if self.postgres_app_pw is not None:
            value = self.postgres_app_pw.get_secret_value()
            # Printable ASCII only: the SCRAM verifier is built without SASLprep.
            if not value or not value.isascii() or not value.isprintable():
                raise ValueError("POSTGRES_APP_PW must be printable ASCII")

    def _check_ollama_config(self) -> None:
        if "ollama" in self.translation_providers and not self.ollama_url:
            raise ValueError("OLLAMA_URL is required when ollama is enabled")
        if "ollama" in self.translation_providers and not self.ollama_model:
            raise ValueError("OLLAMA_MODEL is required when ollama is enabled")
        if self.ollama_url and not self.ollama_url.startswith(("http://", "https://")):
            raise ValueError("OLLAMA_URL must start with http:// or https://")

    @model_validator(mode="after")
    def _validate_consistency(self) -> Self:
        self._check_postgres_logins()
        if (self.telegram_api_id is None) != (self.telegram_api_hash is None):
            raise ValueError("TELEGRAM_API_ID and TELEGRAM_API_HASH must be set together")

        if not self.translation_providers:
            raise ValueError("TRANSLATION_PROVIDERS must name at least one engine")
        unknown = sorted(set(self.translation_providers) - KNOWN_PROVIDERS)
        if unknown:
            raise ValueError(f"TRANSLATION_PROVIDERS: unknown engine(s): {', '.join(unknown)}")
        if len(set(self.translation_providers)) != len(self.translation_providers):
            raise ValueError("TRANSLATION_PROVIDERS lists an engine twice")
        if "libretranslate" in self.translation_providers and not self.libretranslate_url:
            raise ValueError("LIBRETRANSLATE_URL is required when libretranslate is enabled")
        if self.libretranslate_url and not self.libretranslate_url.startswith(
            ("http://", "https://")
        ):
            raise ValueError("LIBRETRANSLATE_URL must start with http:// or https://")
        self._check_ollama_config()

        if self.session_keys is not None:
            try:
                KeyRing.from_secret(self.session_keys)
            except KeyRingError as exc:
                # The message never contains key material (see security.keyring).
                raise ValueError(f"SESSION_KEYS is invalid: {exc}") from None

        # Imported here: delivery.render is light, but config must not import it at load time.
        from polytranslate.delivery.render import validate_topic_template  # noqa: PLC0415

        try:
            validate_topic_template(self.topic_name_template)
        except ValueError as exc:
            raise ValueError(f"TOPIC_NAME_TEMPLATE: {exc}") from None

        if self.environment is Environment.PROD:
            problems = self._prod_problems()
            if problems:
                raise ValueError("; ".join(problems))
        return self

    def _prod_problems(self) -> list[str]:
        problems: list[str] = []
        if "mock" in self.translation_providers:
            problems.append("TRANSLATION_PROVIDERS must not contain 'mock' in prod")
        if self.postgres_app_pw is None:
            problems.append("POSTGRES_APP_PW is required in prod (runtime database login)")
        candidates = (
            ("POSTGRES_PW", self.postgres_pw),
            ("POSTGRES_APP_PW", self.postgres_app_pw),
            ("REDIS_PW", self.redis_pw),
        )
        for name, value in candidates:
            if value is not None and _is_weak(value.get_secret_value()):
                problems.append(f"{name} is too weak (min {_MIN_PROD_SECRET_LEN} chars)")
        if self.log_level == "DEBUG":
            problems.append("LOG_LEVEL=DEBUG is not allowed in prod")
        if self.log_format is not LogFormat.JSON:
            problems.append("LOG_FORMAT must be 'json' in prod")
        if self.session_keys is None:
            problems.append("SESSION_KEYS is required in prod")
        return problems

    # --- derived values (kept secret-wrapped on purpose) ------------------
    def postgres_dsn(self, driver: str = "postgresql") -> SecretStr:
        """Owner login: migrations, backups and admin tasks only."""
        if self.postgres_pw is None:
            raise ValueError(
                "POSTGRES_PW (owner login) is not configured; only migrate and admin tasks need it"
            )
        return self._dsn(driver, self.postgres_user, self.postgres_pw)

    def app_dsn(self, driver: str = "postgresql") -> SecretStr:
        """Login of the services: the runtime role when configured, else the owner (dev only)."""
        if self.postgres_app_pw is None:
            return self.postgres_dsn(driver)
        return self._dsn(driver, self.postgres_app_user, self.postgres_app_pw)

    def _dsn(self, driver: str, user_name: str, login: SecretStr) -> SecretStr:
        user = quote(user_name, safe="")
        pw = quote(login.get_secret_value(), safe="")
        database = quote(self.postgres_db, safe="")
        host = f"{self.postgres_host}:{self.postgres_port}"
        return SecretStr(f"{driver}://{user}:{pw}@{host}/{database}")

    def redis_url(self) -> SecretStr:
        pw = quote(self.redis_pw.get_secret_value(), safe="")
        host = f"{self.redis_host}:{self.redis_port}"
        return SecretStr(f"redis://:{pw}@{host}/{self.redis_db}")

    def safe_summary(self) -> dict[str, object]:
        """Non-sensitive view of the configuration, safe to print or log."""
        return {
            "environment": self.environment.value,
            "service_name": self.service_name,
            "log_level": self.log_level,
            "log_format": self.log_format.value,
            "postgres": f"{self.postgres_user}@{self.postgres_host}:{self.postgres_port}"
            f"/{self.postgres_db}",
            "postgres_service_login": (
                self.postgres_app_user if self.postgres_app_pw is not None else self.postgres_user
            ),
            "redis": f"{self.redis_host}:{self.redis_port}/{self.redis_db}",
            "telegram_api_configured": self.telegram_api_id is not None,
            "bot_token_configured": self.bot_token is not None,
            "admin_ids_count": len(self.admin_ids),
            "translation_providers": list(self.translation_providers),
            "libretranslate_api_key_configured": self.libretranslate_api_key is not None,
            "ollama_configured": self.ollama_url is not None and self.ollama_model is not None,
            "ollama_model": self.ollama_model if self.ollama_url is not None else None,
            "shared_cache_enabled": self.shared_cache_enabled,
            "quota_defaults": {
                "daily_count": self.quota_daily_count,
                "monthly_count": self.quota_monthly_count,
                "daily_usd": None if self.quota_daily_usd is None else str(self.quota_daily_usd),
                "monthly_usd": (
                    None if self.quota_monthly_usd is None else str(self.quota_monthly_usd)
                ),
            },
            "session_key_versions": (
                list(KeyRing.from_secret(self.session_keys).versions)
                if self.session_keys is not None
                else []
            ),
        }

    def key_ring(self) -> KeyRing:
        """The session encryption key ring; raises :class:`KeyRingError` if not configured."""
        return KeyRing.from_secret(self.session_keys)


def _is_weak(value: str) -> bool:
    lowered = value.lower()
    return (
        len(value) < _MIN_PROD_SECRET_LEN
        or lowered in _WEAK_SECRETS
        or "change-me" in lowered
        or "changeme" in lowered
    )


def secrets_dir() -> Path | None:
    """Directory with secret files, or None when it does not exist (e.g. local runs)."""
    candidate = Path(os.environ.get(SECRETS_DIR_ENV, DEFAULT_SECRETS_DIR))
    return candidate if candidate.is_dir() else None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings(_secrets_dir=secrets_dir())
