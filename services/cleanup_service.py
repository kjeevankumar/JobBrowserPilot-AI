"""Session lifecycle and close/exit cleanup utilities for JobPilot AI."""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import weakref
from pathlib import Path

import streamlit as st

from config.settings import Settings, ensure_contained_path
from services.database import DatabaseManager

logger = logging.getLogger("browserpilot.cleanup")

_ATEXIT_REGISTERED = False


def is_live_streamlit_session() -> bool:
    """Return True only when running inside a live Streamlit server (never during pytest/AppTest)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        from streamlit import runtime

        return bool(runtime.exists())
    except Exception:
        return False


def _remove_dir_contents(directory: Path, *, root: Path) -> int:
    """Delete all files and subdirectories inside `directory` while preserving `.gitkeep`."""
    if not directory.is_dir():
        return 0
    ensure_contained_path(root, directory)
    removed = 0
    for item in list(directory.iterdir()):
        if item.name == ".gitkeep":
            continue
        ensure_contained_path(directory, item)
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink(missing_ok=True)
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove '%s' during cleanup: %s", item.name, exc)
    return removed


def clear_runtime_workspace(
    settings: Settings,
    *,
    include_demo: bool = True,
    reinit_db: bool = True,
) -> dict[str, int]:
    """Clean all persisted user/session artifacts while preserving configuration, logs, and `.gitkeep`."""
    root = settings.project_root.resolve()
    removed_files = 0

    data_subdirs = (
        root / "data" / "candidate_profiles",
        root / "data" / "discovered_jobs",
        root / "data" / "match_results",
        root / "data" / "generated_documents",
        root / "data" / "approvals",
        root / "data" / "workflows",
    )
    for subdir in data_subdirs:
        removed_files += _remove_dir_contents(subdir, root=root)

    if include_demo:
        demo_dir = root / "data" / "demo"
        if demo_dir.is_dir():
            ensure_contained_path(root, demo_dir)
            try:
                shutil.rmtree(demo_dir)
                removed_files += 1
            except OSError as exc:
                logger.warning("Could not remove demo directory during cleanup: %s", exc)

    for storage_dir in (settings.resumes_dir, settings.generated_documents_dir):
        resolved_storage = storage_dir.resolve()
        if resolved_storage.is_relative_to(root):
            removed_files += _remove_dir_contents(resolved_storage, root=root)

    # Remove SQLite DB + WAL/SHM sidecar files if inside project root
    db_path = settings.database_path.resolve()
    if db_path.is_relative_to(root):
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(f"{db_path}{suffix}")
            if candidate.is_file():
                try:
                    candidate.unlink(missing_ok=True)
                    removed_files += 1
                except OSError as exc:
                    logger.warning("Could not remove database file '%s': %s", candidate.name, exc)

    if reinit_db:
        try:
            DatabaseManager(settings=settings).initialize()
        except Exception as exc:
            logger.warning("Could not reinitialize clean SQLite database: %s", exc)

    logger.info("Workspace cleanup complete (removed %d entries).", removed_files)
    return {"removed_entries": removed_files}


def _count_active_live_sessions() -> int:
    try:
        from streamlit import runtime

        if not runtime.exists():
            return 0
        rt = runtime.get_instance()
        session_mgr = getattr(rt, "_session_mgr", None)
        if session_mgr is not None and hasattr(session_mgr, "list_active_sessions"):
            return len(session_mgr.list_active_sessions())
    except Exception:
        return 0
    return 0


class _SessionCloseSentinel:
    """Object stored in session_state; its garbage collection triggers session-end cleanup."""

    pass


def _on_session_garbage_collected(settings: Settings) -> None:
    if _count_active_live_sessions() <= 0:
        clear_runtime_workspace(settings, include_demo=True, reinit_db=False)


def _register_atexit_cleanup(settings: Settings) -> None:
    global _ATEXIT_REGISTERED
    if _ATEXIT_REGISTERED:
        return
    _ATEXIT_REGISTERED = True
    atexit.register(clear_runtime_workspace, settings, include_demo=True, reinit_db=False)


def reset_active_session_data(settings: Settings, *, navigate_to_page: str | None = None) -> None:
    """Clear all runtime workspace files, reset session state caches, and optionally navigate."""
    clear_runtime_workspace(settings, include_demo=True, reinit_db=True)
    preserve_keys = {"_session_initialized", "_session_close_sentinel"}
    for key in list(st.session_state.keys()):
        if key not in preserve_keys:
            st.session_state.pop(key, None)
    if navigate_to_page:
        st.session_state["_pending_nav_page"] = navigate_to_page


def ensure_clean_session_and_register_cleanup(settings: Settings) -> None:
    """Start each live browser session clean and register cleanup on tab/server close."""
    if not is_live_streamlit_session():
        return

    _register_atexit_cleanup(settings)

    if not st.session_state.get("_session_initialized"):
        clear_runtime_workspace(settings, include_demo=True, reinit_db=True)
        sentinel = _SessionCloseSentinel()
        weakref.finalize(sentinel, _on_session_garbage_collected, settings)
        st.session_state["_session_close_sentinel"] = sentinel
        st.session_state["_session_initialized"] = True
