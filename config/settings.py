"""Application configuration and secret-safe logging setup."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_TIMEOUT_SECONDS = 30
_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_-]{20,}")
_BEARER_PATTERN = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)


def ensure_contained_path(base_dir: Path, target_path: Path) -> Path:
    """Resolve `target_path` and verify it stays strictly inside `base_dir`."""
    resolved_base = base_dir.resolve()
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError(f"Path '{target_path}' escapes allowed directory '{base_dir}'.")
    return resolved_target


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically using a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv_tokens(value: str | None) -> list[str]:
    if not value:
        return []
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in value.split(","):
        token = raw.strip()
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def _parse_positive_int(value: str | None, default: int) -> int:
    if not value or not value.strip():
        return default
    try:
        parsed = int(value.strip())
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def _resolve_path(raw_path: str | None, default_rel: str, root: Path) -> Path:
    candidate = Path(raw_path.strip()) if raw_path and raw_path.strip() else Path(default_rel)
    if candidate.is_absolute():
        return candidate
    return (root / candidate).resolve()


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings loaded from environment variables."""

    project_root: Path = PROJECT_ROOT
    gemini_api_key: str = field(default="", repr=False)
    gemini_model: str = ""
    greenhouse_board_tokens: list[str] = field(default_factory=list)
    lever_board_tokens: list[str] = field(default_factory=list)
    arbeitnow_enabled: bool = True
    log_level: str = "INFO"
    database_path: Path = PROJECT_ROOT / "data" / "browserpilot.db"
    resumes_dir: Path = PROJECT_ROOT / "storage" / "resumes"
    generated_documents_dir: Path = PROJECT_ROOT / "storage" / "generated_documents"
    logs_dir: Path = PROJECT_ROOT / "logs"
    request_timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS

    def has_gemini_api_key(self) -> bool:
        return bool(self.gemini_api_key.strip())

    def has_gemini_model(self) -> bool:
        return bool(self.gemini_model.strip())

    def is_gemini_configured(self) -> bool:
        return self.has_gemini_api_key() and self.has_gemini_model()

    def ensure_directories(self) -> None:
        """Create required local storage, data, and log directories."""
        try:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Deferred to DatabaseManager / get_tracker_safe so invalid DB paths surface cleanly in UI
            pass
        self.resumes_dir.mkdir(parents=True, exist_ok=True)
        self.generated_documents_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def safe_summary(self) -> dict[str, Any]:
        """Return non-sensitive configuration status for UI and diagnostics."""
        return {
            "gemini_api_key_configured": self.has_gemini_api_key(),
            "gemini_model": self.gemini_model if self.has_gemini_model() else "Not configured",
            "greenhouse_board_tokens": list(self.greenhouse_board_tokens),
            "lever_board_tokens": list(self.lever_board_tokens),
            "arbeitnow_enabled": self.arbeitnow_enabled,
            "log_level": self.log_level,
            "database_path": str(self.database_path),
            "request_timeout_seconds": self.request_timeout_seconds,
        }


def load_settings(env_file: Path | None = None, project_root: Path | None = None) -> Settings:
    """Load settings from `.env` (if present) and environment variables."""
    root = (project_root or PROJECT_ROOT).resolve()
    dotenv_path = env_file if env_file is not None else root / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    raw_level = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    log_level = raw_level if raw_level in valid_levels else "INFO"

    settings = Settings(
        project_root=root,
        gemini_api_key=(os.getenv("GEMINI_API_KEY") or "").strip(),
        gemini_model=(os.getenv("GEMINI_MODEL") or "").strip(),
        greenhouse_board_tokens=_parse_csv_tokens(os.getenv("GREENHOUSE_BOARD_TOKENS")),
        lever_board_tokens=_parse_csv_tokens(os.getenv("LEVER_BOARD_TOKENS")),
        arbeitnow_enabled=_parse_bool(os.getenv("ARBEITNOW_ENABLED"), default=True),
        log_level=log_level,
        database_path=_resolve_path(os.getenv("DATABASE_PATH"), "data/browserpilot.db", root),
        resumes_dir=root / "storage" / "resumes",
        generated_documents_dir=root / "storage" / "generated_documents",
        logs_dir=root / "logs",
        request_timeout_seconds=_parse_positive_int(
            os.getenv("REQUEST_TIMEOUT_SECONDS"), _DEFAULT_TIMEOUT_SECONDS
        ),
    )
    settings.ensure_directories()
    return settings


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips configured API keys and key-like tokens."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s and len(s) >= 6]

    def _redact_text(self, text: str) -> str:
        redacted = _API_KEY_PATTERN.sub("[REDACTED_API_KEY]", text)
        redacted = _BEARER_PATTERN.sub(r"\1[REDACTED_TOKEN]", redacted)
        for secret in self._secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        return redacted

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact_text(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: self._redact_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


class _SecretRedactingFormatter(logging.Formatter):
    """Formatter that also redacts secrets in formatted tracebacks."""

    def __init__(self, redactor: SecretRedactingFilter, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor._redact_text(super().format(record))


def configure_logging(
    settings: Settings | None = None,
    log_filename: str = "browserpilot.log",
    force_reconfigure: bool = False,
) -> logging.Logger:
    """Configure secret-safe console and file logging for JobPilot AI."""
    active_settings = settings or load_settings()
    active_settings.ensure_directories()

    logger = logging.getLogger("browserpilot")
    logger.setLevel(getattr(logging, active_settings.log_level, logging.INFO))
    logger.propagate = False

    if force_reconfigure:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    if not logger.handlers:
        secret_filter = SecretRedactingFilter([active_settings.gemini_api_key])
        formatter = _SecretRedactingFormatter(
            secret_filter,
            fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(secret_filter)

        file_handler = logging.FileHandler(
            active_settings.logs_dir / log_filename,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(secret_filter)

        logger.addHandler(stream_handler)
        logger.addHandler(file_handler)

    return logger
