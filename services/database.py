"""SQLite database initialization, schema versioning, and safe transaction management."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from config.settings import Settings, load_settings

logger = logging.getLogger("browserpilot.database")

SCHEMA_VERSION = 1


class DatabaseError(Exception):
    """Raised when a SQLite initialization or transaction operation fails."""


_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL,
        description TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS candidates (
        candidate_id TEXT PRIMARY KEY,
        full_name TEXT,
        target_role TEXT,
        preferred_location TEXT,
        experience_years REAL,
        source_resume_filename TEXT NOT NULL,
        is_verified INTEGER NOT NULL DEFAULT 0,
        verified_at TEXT,
        profile_fingerprint TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workflows (
        workflow_id TEXT PRIMARY KEY,
        candidate_id TEXT,
        current_stage TEXT NOT NULL,
        workflow_status TEXT NOT NULL,
        selected_job_id TEXT,
        selected_document_id TEXT,
        selected_document_version TEXT,
        approval_id TEXT,
        approval_granted INTEGER NOT NULL DEFAULT 0,
        application_id TEXT,
        failed_stage TEXT,
        error_category TEXT,
        error_message TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        progress_percent INTEGER NOT NULL DEFAULT 0,
        progress_message TEXT NOT NULL,
        state_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS generated_documents (
        document_id TEXT PRIMARY KEY,
        candidate_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        content_version TEXT NOT NULL,
        candidate_fingerprint TEXT,
        job_fingerprint TEXT,
        tailored_resume_path TEXT,
        cover_letter_path TEXT,
        approval_status TEXT NOT NULL,
        is_stale INTEGER NOT NULL DEFAULT 0,
        stale_reason TEXT,
        metadata_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (job_id, content_version),
        FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_records (
        approval_id TEXT PRIMARY KEY,
        workflow_id TEXT,
        candidate_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        document_id TEXT,
        content_version TEXT NOT NULL,
        decision TEXT NOT NULL,
        reviewer_notes TEXT NOT NULL DEFAULT '',
        invalidation_reason TEXT,
        decided_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE SET NULL,
        FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE,
        FOREIGN KEY (document_id) REFERENCES generated_documents(document_id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS applications (
        application_id TEXT PRIMARY KEY,
        candidate_id TEXT NOT NULL,
        workflow_id TEXT,
        job_id TEXT NOT NULL,
        job_title TEXT NOT NULL,
        company TEXT,
        job_url TEXT,
        job_source TEXT NOT NULL,
        is_sample INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        match_score REAL,
        approved_document_id TEXT,
        approved_document_version TEXT,
        approval_id TEXT,
        approval_timestamp TEXT,
        submission_timestamp TEXT,
        submission_method TEXT NOT NULL,
        last_error_category TEXT,
        last_error_message TEXT,
        notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (candidate_id, job_id),
        FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE,
        FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE SET NULL,
        FOREIGN KEY (approved_document_id) REFERENCES generated_documents(document_id) ON DELETE SET NULL,
        FOREIGN KEY (approval_id) REFERENCES approval_records(approval_id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS submission_attempts (
        attempt_id TEXT PRIMARY KEY,
        application_id TEXT NOT NULL,
        workflow_id TEXT,
        job_id TEXT NOT NULL,
        document_id TEXT,
        content_version TEXT,
        approval_id TEXT,
        confirmation_id TEXT NOT NULL,
        submission_method TEXT NOT NULL,
        result_status TEXT NOT NULL,
        error_category TEXT,
        error_message TEXT,
        provider_confirmation TEXT,
        attempted_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE,
        FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS application_status_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        application_id TEXT NOT NULL,
        previous_status TEXT,
        new_status TEXT NOT NULL,
        changed_by TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        changed_at TEXT NOT NULL,
        FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_workflows_candidate ON workflows (candidate_id, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_docs_job ON generated_documents (job_id, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_job_decision ON approval_records (job_id, decision)",
    "CREATE INDEX IF NOT EXISTS idx_apps_candidate_status ON applications (candidate_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_apps_job ON applications (job_id)",
    "CREATE INDEX IF NOT EXISTS idx_attempts_app_status ON submission_attempts (application_id, result_status)",
    "CREATE INDEX IF NOT EXISTS idx_history_app_time ON application_status_history (application_id, changed_at)",
)


class DatabaseManager:
    """Manages SQLite connections, schema initialization, migrations, and transactions."""

    def __init__(self, db_path: Path | None = None, settings: Settings | None = None) -> None:
        active_settings = settings or load_settings()
        self.db_path = Path(db_path) if db_path is not None else active_settings.database_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection wrapped in an atomic transaction with rollback on error."""
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, DatabaseError):
                raise
            raise
        finally:
            conn.close()

    def initialize(self) -> int:
        """Create tables/indexes and record schema version idempotently."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.transaction() as conn:
            if str(self.db_path) != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            for stmt in _DDL_STATEMENTS:
                conn.execute(stmt)
            existing = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, now_iso, "Initial JobPilot AI Phase 9 schema"),
                )
        logger.info("SQLite database initialized at '%s' (schema v%d).", self.db_path.name, SCHEMA_VERSION)
        return self.get_schema_version()

    def get_schema_version(self) -> int:
        """Return the highest applied schema version (0 if uninitialized)."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if row is None:
                return 0
            ver = conn.execute("SELECT MAX(version) AS max_ver FROM schema_migrations").fetchone()
            return int(ver["max_ver"]) if ver and ver["max_ver"] is not None else 0
