"""JobPilot AI — Unified Streamlit Application Entrypoint."""

from __future__ import annotations

import streamlit as st

from config.settings import Settings, configure_logging, load_settings
from frontend.applications_page import render_applications_page
from frontend.candidate_page import render_candidate_page
from frontend.dashboard import render_dashboard
from frontend.documents_page import render_documents_page
from frontend.jobs_page import render_jobs_page
from frontend.matching_page import render_matching_page
from frontend.ui_helpers import (
    APP_VERSION,
    PAGES,
    check_playwright_browser_status,
    count_generated_document_sets,
    get_confirmed_candidate,
    get_discovered_jobs,
    get_tracker_safe,
    inject_custom_styles,
)
from services.cleanup_service import (
    ensure_clean_session_and_register_cleanup,
    is_live_streamlit_session,
    reset_active_session_data,
)
from services.demo_service import get_demo_settings
from services.gemini_service import create_gemini_service


def _render_settings_page(settings: Settings) -> None:
    st.header("Settings / API Status")
    st.caption("System Status, Database Diagnostics, Browser Runtime, and Secret-Safe Configuration.")
    summary = settings.safe_summary()

    tracker, db_error = get_tracker_safe(settings)
    if tracker is not None:
        db_status = "Connected"
        schema_ver = f"v{tracker.db.get_schema_version()}"
    else:
        db_status = db_error or "Unavailable"
        schema_ver = "Unknown"

    pw_ok, pw_detail = check_playwright_browser_status()

    st.subheader("System & Configuration Status (Secret-Safe)")
    st.write(
        {
            "Application Version": APP_VERSION,
            "GEMINI_API_KEY": "Configured (hidden)" if summary["gemini_api_key_configured"] else "Missing",
            "GEMINI_MODEL": summary["gemini_model"],
            "SQLite Database Status": db_status,
            "Database Schema Version": schema_ver,
            "Database Path": summary["database_path"],
            "Playwright Chromium": pw_detail if pw_ok else f"Not Ready — {pw_detail}",
            "Submission Channels": [
                "Manual Handoff (Ready)",
                "Official Application API (Per-job endpoint & credentials required)",
                "Permitted Playwright Flow (Domain-restricted, anti-bypass enforced)",
            ],
            "GREENHOUSE_BOARD_TOKENS": summary["greenhouse_board_tokens"] or ["(preset India + global boards)"],
            "LEVER_BOARD_TOKENS": summary["lever_board_tokens"] or ["(preset India boards)"],
            "ARBEITNOW_ENABLED": summary["arbeitnow_enabled"],
            "LOG_LEVEL": summary["log_level"],
            "REQUEST_TIMEOUT_SECONDS": summary["request_timeout_seconds"],
            "Session Auto-Cleanup on Close": "Enabled (Live Sessions)",
        }
    )

    if db_error:
        st.error(
            f"Database diagnostics reported an error: {db_error}. "
            "Update `DATABASE_PATH` or verify filesystem permissions."
        )

    st.subheader("Gemini Connectivity Verification")
    if not settings.is_gemini_configured():
        st.warning(
            "Gemini credentials are not configured (`GEMINI_API_KEY` / `GEMINI_MODEL`). "
            "Basic navigation, job discovery, deterministic matching, and SQLite tracking remain available; "
            "set both variables in local `.env` to enable AI extraction and document drafting."
        )
    if st.button("Test Gemini Connection", type="primary"):
        service = create_gemini_service(settings)
        with st.spinner("Testing Gemini API connection and model availability..."):
            status = service.test_connection()
        if status.connected:
            st.success(f"{status.message} (Model: `{status.model}`, Reply: `{status.response_preview}`)")
        else:
            st.error(f"Connection test failed: {status.message}")


def _render_sidebar_summary(base_settings: Settings, active_settings: Settings, is_demo: bool) -> None:
    st.sidebar.divider()
    st.sidebar.markdown("**Session Progress**")
    candidate = get_confirmed_candidate(active_settings)
    jobs = get_discovered_jobs(active_settings)
    docs_count = count_generated_document_sets(active_settings)

    if candidate is None:
        prof_text = "Not uploaded"
    elif candidate.is_verified:
        prof_text = f"Verified ({candidate.full_name or 'Candidate'})"
    else:
        prof_text = "Needs confirmation"

    st.sidebar.caption(f"• Profile: **{prof_text}**")
    st.sidebar.caption(f"• Jobs loaded: **{len(jobs)}**")
    st.sidebar.caption(f"• Prepared doc sets: **{docs_count}**")

    if is_live_streamlit_session():
        st.sidebar.caption("• Privacy: **Auto-clean on close active**")

    if st.sidebar.button("Clean Data & Start Fresh", use_container_width=True):
        reset_active_session_data(base_settings, navigate_to_page="Dashboard")
        st.toast("Session data cleaned!", icon="🧹")
        st.rerun()


def main() -> None:
    st.set_page_config(
        page_title="JobPilot AI",
        page_icon="🧭",
        layout="wide",
    )

    base_settings = load_settings()
    configure_logging(base_settings)
    ensure_clean_session_and_register_cleanup(base_settings)
    inject_custom_styles()

    is_demo = bool(st.session_state.get("demo_mode", False))
    settings = get_demo_settings(base_settings) if is_demo else base_settings

    # Apply any programmatic page navigation requested by a button click before creating the radio
    pending_nav = st.session_state.pop("_pending_nav_page", None)
    if pending_nav in PAGES:
        st.session_state["nav_page"] = pending_nav

    st.sidebar.title("🧭 JobPilot AI")
    st.sidebar.caption(f"MVP v{APP_VERSION}" + (" — DEMO MODE" if is_demo else ""))
    if is_demo:
        st.sidebar.warning("DEMO MODE ACTIVE: Isolated fictional data under `data/demo/`.")
    selected_page = st.sidebar.radio("Navigation", PAGES, key="nav_page")

    _render_sidebar_summary(base_settings, settings, is_demo)

    if selected_page == "Dashboard":
        render_dashboard(settings)
    elif selected_page == "Candidate Profile":
        render_candidate_page(settings)
    elif selected_page == "Discover Jobs":
        render_jobs_page(settings)
    elif selected_page == "Match Results":
        render_matching_page(settings)
    elif selected_page == "Documents & Approval":
        render_documents_page(settings)
    elif selected_page == "Application Tracker":
        render_applications_page(settings)
    elif selected_page == "Settings / API Status":
        _render_settings_page(settings)


if __name__ == "__main__":
    main()
