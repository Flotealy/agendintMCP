"""Configuration loading and validation for agendint-mcp."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CAS_SERVER = "https://cas.imtbs-tsp.eu/cas/login"


def _clamp_float(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return _clamp_float(float(raw.strip()), low, high)
    except ValueError:
        return default


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return _clamp_int(int(raw.strip()), low, high)
    except ValueError:
        return default


def _load_dotenv_files() -> list[Path]:
    """Load .env files without overriding already-set process variables."""
    loaded: list[Path] = []
    candidates: list[Path] = []

    custom = os.getenv("AGENDINT_ENV_FILE")
    if custom and custom.strip():
        candidates.append(Path(custom.strip()).expanduser())

    cwd_env = Path.cwd() / ".env"
    root_env = PROJECT_ROOT / ".env"
    candidates.extend([cwd_env, root_env])

    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            load_dotenv(resolved, override=False)
            loaded.append(resolved)
    return loaded


class Settings(BaseModel):
    """Runtime settings with safety-clamped rate limiting and resilience knobs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    cas_username: Optional[str] = None
    cas_password: Optional[SecretStr] = Field(default=None, repr=False)
    cas_server: str = DEFAULT_CAS_SERVER
    calendar_id: Optional[str] = None

    # Anti-spam rate limiting (hard-clamped to avoid spamming SI-Écoles)
    max_rps: float = 2.0
    rate_burst: int = 2
    max_concurrency: int = 1

    # Network & retry resilience
    timeout: float = 25.0
    max_retries: int = 3
    circuit_failure_threshold: int = 3
    circuit_cooldown_seconds: float = 30.0

    # Caching (seconds)
    cache_ttl: int = 900
    calendar_cache_ttl: int = 86400
    detail_cache_ttl: int = 21600
    resource_cache_ttl: int = 604800
    cache_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / ".cache")

    # Polite hydration cap per tool call
    max_hydrate_per_call: int = 20

    # Timezone
    timezone: str = "Europe/Paris"

    # Loaded .env paths (for diagnostics; never exposes values)
    loaded_env_files: list[str] = Field(default_factory=list)

    @property
    def has_credentials(self) -> bool:
        return bool(self.cas_username and self.cas_password and self.cas_password.get_secret_value())

    def get_password_value(self) -> Optional[str]:
        if self.cas_password is None:
            return None
        return self.cas_password.get_secret_value()

    def public_summary(self) -> dict:
        """Return a safe diagnostic snapshot with no secrets."""
        return {
            "cas_server": self.cas_server,
            "cas_username_configured": bool(self.cas_username),
            "cas_password_configured": bool(self.cas_password and self.cas_password.get_secret_value()),
            "preferred_calendar_id": self.calendar_id,
            "max_rps": self.max_rps,
            "rate_burst": self.rate_burst,
            "max_concurrency": self.max_concurrency,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "cache_ttl": self.cache_ttl,
            "cache_dir": str(self.cache_dir),
            "max_hydrate_per_call": self.max_hydrate_per_call,
            "timezone": self.timezone,
            "loaded_env_files": list(self.loaded_env_files),
        }


def load_settings(*, load_env: bool = True) -> Settings:
    """Build Settings from environment variables (optionally loading .env files)."""
    loaded_files = _load_dotenv_files() if load_env else []

    username = (os.getenv("CAS_USERNAME") or os.getenv("LOGIN") or "").strip() or None
    raw_password = os.getenv("CAS_PASSWORD") or os.getenv("PASSWORD") or ""
    password = SecretStr(raw_password) if raw_password else None

    cas_server = (os.getenv("AGENDINT_CAS_SERVER") or DEFAULT_CAS_SERVER).strip() or DEFAULT_CAS_SERVER
    calendar_id = (os.getenv("AGENDINT_CALENDAR_ID") or "").strip() or None

    raw_cache_dir = (os.getenv("AGENDINT_CACHE_DIR") or "").strip()
    if raw_cache_dir:
        cache_path = Path(raw_cache_dir).expanduser()
        if not cache_path.is_absolute():
            cache_path = PROJECT_ROOT / cache_path
    else:
        cache_path = PROJECT_ROOT / ".cache"

    return Settings(
        cas_username=username,
        cas_password=password,
        cas_server=cas_server,
        calendar_id=calendar_id,
        max_rps=_env_float("AGENDINT_MAX_RPS", 2.0, 0.2, 5.0),
        rate_burst=_env_int("AGENDINT_RATE_BURST", 2, 1, 3),
        max_concurrency=_env_int("AGENDINT_MAX_CONCURRENCY", 1, 1, 2),
        timeout=_env_float("AGENDINT_TIMEOUT", 25.0, 5.0, 120.0),
        max_retries=_env_int("AGENDINT_MAX_RETRIES", 3, 1, 5),
        circuit_failure_threshold=_env_int("AGENDINT_CIRCUIT_THRESHOLD", 3, 1, 10),
        circuit_cooldown_seconds=_env_float("AGENDINT_CIRCUIT_COOLDOWN", 30.0, 5.0, 300.0),
        cache_ttl=_env_int("AGENDINT_CACHE_TTL", 900, 0, 86400),
        calendar_cache_ttl=_env_int("AGENDINT_CALENDAR_CACHE_TTL", 86400, 0, 604800),
        detail_cache_ttl=_env_int("AGENDINT_DETAIL_CACHE_TTL", 21600, 0, 604800),
        resource_cache_ttl=_env_int("AGENDINT_RESOURCE_CACHE_TTL", 604800, 0, 2592000),
        cache_dir=cache_path,
        max_hydrate_per_call=_env_int("AGENDINT_MAX_HYDRATE", 20, 1, 50),
        timezone="Europe/Paris",
        loaded_env_files=[str(p) for p in loaded_files],
    )
