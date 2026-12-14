"""Shared UI state loaders, navigation helpers, styling, and end-to-end journey helpers."""

from __future__ import annotations

import html
import os
import sqlite3
from pathlib import Path

import streamlit as st

from agents.job_matcher import MatchBatchResult, get_matches_storage_dir, load_match_results
from agents.job_research import load_discovered_jobs
from agents.resume_analyzer import load_confirmed_profile
from config.settings import Settings, ensure_contained_path
from orchestrator.workflow import WorkflowPersistenceError, load_workflow_state
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowStage, WorkflowState
from services import document_service
from services.application_tracker import ApplicationTracker, TrackedApplication
from services.database import DatabaseError, DatabaseManager
from services.document_service import DocumentDraftRecord

APP_VERSION = "2.0.0"

PAGES = [
    "Dashboard",
    "Candidate Profile",
    "Discover Jobs",
    "Match Results",
    "Documents & Approval",
    "Application Tracker",
    "Settings / API Status",
]


def navigate_to(page: str) -> None:
    """Programmatically switch the active sidebar page cleanly on the next rerun."""
    if page in PAGES:
        st.session_state["_pending_nav_page"] = page
        st.rerun()


def inject_custom_styles() -> None:
    """Inject clean, modern styling for JobPilot AI across all pages."""
    st.markdown(
        """
        <style>
        /* Layout & typography refinements */
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 2.5rem;
            max-width: 1240px;
        }
        /* Sidebar polish */
        [data-testid="stSidebar"] {
            border-right: 1px solid rgba(128, 128, 128, 0.18);
        }
        /* Metric cards */
        [data-testid="stMetric"] {
            background: rgba(128, 128, 128, 0.06);
            border: 1px solid rgba(128, 128, 128, 0.16);
            border-radius: 12px;
            padding: 0.75rem 1rem;
        }
        /* Primary buttons & rounded controls */
        .stButton > button, .stDownloadButton > button, .stLinkButton > a {
            border-radius: 10px !important;
            font-weight: 600 !important;
            transition: transform 0.12s ease, box-shadow 0.12s ease;
        }
        .stButton > button:hover, .stDownloadButton > button:hover, .stLinkButton > a:hover {
            transform: translateY(-1px);
        }
        /* Journey pipeline pills */
        .bp-stepper {
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
            margin: 0.5rem 0 0.75rem 0;
        }
        .bp-step {
            flex: 1 1 180px;
            padding: 0.6rem 0.85rem;
            border-radius: 10px;
            border: 1px solid rgba(128, 128, 128, 0.22);
            background: rgba(128, 128, 128, 0.05);
            font-size: 0.86rem;
            line-height: 1.35;
        }
        .bp-step-done {
            border-color: rgba(34, 197, 94, 0.45);
            background: rgba(34, 197, 94, 0.10);
        }
        .bp-step-active {
            border-color: rgba(59, 130, 246, 0.55);
            background: rgba(59, 130, 246, 0.12);
        }
        .bp-step-title {
            font-weight: 700;
            display: block;
            margin-bottom: 0.15rem;
        }
        .bp-step-status {
            opacity: 0.85;
            font-size: 0.78rem;
        }
        .bp-skill-chip {
            display: inline-block;
            padding: 0.22rem 0.6rem;
            margin: 0.15rem 0.25rem 0.15rem 0;
            border-radius: 999px;
            font-size: 0.8rem;
            font-weight: 500;
            background: rgba(59, 130, 246, 0.12);
            border: 1px solid rgba(59, 130, 246, 0.28);
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_skill_chips(skills: list[str], *, limit: int = 24) -> None:
    """Render skills as clean rounded pill badges."""
    if not skills:
        st.caption("None listed")
        return
    shown = skills[:limit]
    chips = "".join(f'<span class="bp-skill-chip">{html.escape(s)}</span>' for s in shown)
    if len(skills) > limit:
        chips += f'<span class="bp-skill-chip">+{len(skills) - limit} more</span>'
    st.markdown(f"<div>{chips}</div>", unsafe_allow_html=True)


def clear_cached_matches(settings: Settings) -> None:
    """Remove stale match results from session state and local match storage."""
    st.session_state.pop("match_batch_result", None)
    try:
        matches_dir = get_matches_storage_dir(settings)
        matches_file = ensure_contained_path(matches_dir, matches_dir / "matches.json")
        if matches_file.is_file():
            matches_file.unlink(missing_ok=True)
    except Exception:
        pass


def get_confirmed_candidate(settings: Settings) -> CandidateProfile | None:
    """Load confirmed or active candidate profile from session or persisted storage."""
    if st.session_state.get("confirmed_candidate_profile") is not None:
        return st.session_state["confirmed_candidate_profile"]
    if st.session_state.get("active_candidate_profile") is not None:
        return st.session_state["active_candidate_profile"]
    loaded = load_confirmed_profile(settings=settings)
    if loaded is not None:
        st.session_state["confirmed_candidate_profile"] = loaded
    return loaded


def get_discovered_jobs(settings: Settings) -> list[JobPosting]:
    """Load discovered jobs from session state or local persisted storage."""
    if st.session_state.get("discovered_jobs"):
        return st.session_state["discovered_jobs"]
    loaded = load_discovered_jobs(settings=settings)
    st.session_state["discovered_jobs"] = loaded
    return loaded


def get_match_batch(settings: Settings) -> MatchBatchResult | None:
    """Load match results from session state or persisted storage."""
    if st.session_state.get("match_batch_result") is not None:
        return st.session_state["match_batch_result"]
    loaded = load_match_results(settings=settings)
    if loaded is not None:
        st.session_state["match_batch_result"] = loaded
    return loaded


def get_active_workflow_state(settings: Settings) -> WorkflowState | None:
    """Load active workflow state from session or persisted JSON safely."""
    state: WorkflowState | None = st.session_state.get("active_workflow_state")
    if state is not None:
        return state
    try:
        loaded = load_workflow_state(settings=settings)
    except WorkflowPersistenceError:
        return None
    if loaded is not None:
        st.session_state["active_workflow_state"] = loaded
        return loaded
    return None


def get_tracker_safe(settings: Settings) -> tuple[ApplicationTracker | None, str | None]:
    """Initialize ApplicationTracker safely, returning a user-friendly error if DB fails."""
    try:
        db = DatabaseManager(settings=settings)
        tracker = ApplicationTracker(db_manager=db, settings=settings)
        return tracker, None
    except (sqlite3.Error, DatabaseError, OSError, ValueError) as exc:
        return None, f"SQLite database unavailable: {exc}"


def count_generated_document_sets(settings: Settings) -> int:
    """Count persisted document draft bundles on disk."""
    meta_dir = document_service.get_docs_metadata_dir(settings)
    if not meta_dir.is_dir():
        return 0
    return sum(1 for p in meta_dir.glob("*_docs.json") if p.is_file())


def list_generated_document_records(settings: Settings) -> list[DocumentDraftRecord]:
    """Load persisted document draft bundles safely."""
    meta_dir = document_service.get_docs_metadata_dir(settings)
    if not meta_dir.is_dir():
        return []
    records: list[DocumentDraftRecord] = []
    for path in sorted(meta_dir.glob("*_docs.json")):
        try:
            records.append(DocumentDraftRecord.model_validate_json(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return records


@st.cache_data(ttl=30, show_spinner=False)
def check_playwright_browser_status() -> tuple[bool, str]:
    """Check whether Playwright Chromium binary is installed (cached safely; non-security metadata)."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        ms_pw = Path(local_app) / "ms-playwright"
        if ms_pw.is_dir():
            for child in ms_pw.iterdir():
                if child.is_dir() and child.name.startswith("chromium-"):
                    exe = child / "chrome-win64" / "chrome.exe"
                    if exe.is_file():
                        return True, f"Available ({child.name})"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe_path = Path(p.chromium.executable_path)
            if exe_path.is_file():
                return True, f"Available ({exe_path.parent.parent.name})"
            return False, "Chromium binary not found — run `python -m playwright install chromium`"
    except Exception as exc:
        return False, f"Unavailable ({type(exc).__name__})"


def compute_journey_steps(
    *,
    candidate: CandidateProfile | None,
    jobs: list[JobPosting],
    matches: MatchBatchResult | None,
    workflow: WorkflowState | None,
    docs_count: int,
    applications: list[TrackedApplication],
) -> tuple[list[tuple[str, str]], str]:
    """Compute human-readable completion status for each end-to-end journey step and next action."""
    prof_done = candidate is not None and candidate.is_verified
    jobs_done = len(jobs) > 0
    match_done = matches is not None and (len(matches.real_matches) + len(matches.sample_matches)) > 0
    job_sel_done = bool(workflow and workflow.selected_job_id) or docs_count > 0
    docs_done = docs_count > 0
    approved_done = bool(
        workflow
        and (
            workflow.approval_granted
            or workflow.current_stage
            in {
                WorkflowStage.APPROVED,
                WorkflowStage.READY_TO_SUBMIT,
                WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
                WorkflowStage.TRACK_APPLICATION,
                WorkflowStage.COMPLETED,
            }
        )
    )
    submitted_or_handoff = any(
        a.status.value in {"SUBMITTED", "MANUAL_SUBMISSION_REQUIRED", "INTERVIEW"}
        for a in applications
    )

    steps = [
        ("1. Candidate Profile", "Done" if prof_done else ("Needs Verification" if candidate else "Pending")),
        ("2. Job Discovery", "Done" if jobs_done else "Pending"),
        ("3. Job Matching", "Done" if match_done else "Pending"),
        ("4. Job Selection", "Done" if job_sel_done else "Pending"),
        ("5. Document Generation", "Done" if docs_done else "Pending"),
        ("6. Human Approval", "Done" if approved_done else "Pending"),
        ("7. Final Confirmation & Tracker", "Done" if submitted_or_handoff else "Pending"),
    ]

    if candidate is None:
        next_action = "Upload and parse your PDF/DOCX resume on **Candidate Profile**."
    elif not candidate.is_verified:
        next_action = "Review and confirm your extracted profile on **Candidate Profile**."
    elif not jobs_done:
        next_action = "Discover live jobs or add a manual job on **Discover Jobs** (or run the Dashboard workflow)."
    elif not match_done:
        next_action = "Compute deterministic match scores on **Match Results**."
    elif not docs_done:
        next_action = "Select a matched job and generate a tailored resume & cover letter on **Documents & Approval**."
    elif not approved_done:
        next_action = "Review drafts and explicitly approve an exact document version on **Documents & Approval**."
    elif not submitted_or_handoff:
        next_action = "Complete final confirmation and submit/prepare manual handoff on **Application Tracker**."
    else:
        next_action = "Track application progress and update interview/outcome statuses on **Application Tracker**."

    return steps, next_action


def _next_target_page(
    *,
    candidate: CandidateProfile | None,
    jobs: list[JobPosting],
    matches: MatchBatchResult | None,
    workflow: WorkflowState | None,
    docs_count: int,
    applications: list[TrackedApplication],
) -> tuple[str, str]:
    prof_done = candidate is not None and candidate.is_verified
    jobs_done = len(jobs) > 0
    match_done = matches is not None and (len(matches.real_matches) + len(matches.sample_matches)) > 0
    approved_done = bool(
        workflow
        and (
            workflow.approval_granted
            or workflow.current_stage
            in {
                WorkflowStage.APPROVED,
                WorkflowStage.READY_TO_SUBMIT,
                WorkflowStage.SUBMISSION_OR_MANUAL_HANDOFF,
                WorkflowStage.TRACK_APPLICATION,
                WorkflowStage.COMPLETED,
            }
        )
    )
    submitted_or_handoff = any(
        a.status.value in {"SUBMITTED", "MANUAL_SUBMISSION_REQUIRED", "INTERVIEW"}
        for a in applications
    )

    if not prof_done:
        return "Candidate Profile", "Go to Candidate Profile →"
    if not jobs_done:
        return "Discover Jobs", "Go to Discover Jobs →"
    if not match_done:
        return "Match Results", "Go to Match Results →"
    if docs_count == 0 or not approved_done:
        return "Documents & Approval", "Go to Documents & Approval →"
    if not submitted_or_handoff:
        return "Application Tracker", "Go to Application Tracker →"
    return "Application Tracker", "View Tracked Applications →"


def render_journey_banner(
    *,
    settings: Settings,
    tracker: ApplicationTracker | None = None,
    current_page: str | None = None,
) -> None:
    """Render a visual 4-stage pipeline stepper, detailed status strip, and quick navigation CTA."""
    candidate = get_confirmed_candidate(settings)
    jobs = get_discovered_jobs(settings)
    matches = get_match_batch(settings)
    workflow = get_active_workflow_state(settings)
    docs_count = count_generated_document_sets(settings)
    apps = tracker.list_applications() if tracker is not None else []

    steps, next_action = compute_journey_steps(
        candidate=candidate,
        jobs=jobs,
        matches=matches,
        workflow=workflow,
        docs_count=docs_count,
        applications=apps,
    )

    prof_done = candidate is not None and candidate.is_verified
    jobs_done = len(jobs) > 0
    docs_approved = docs_count > 0 and any(
        name == "6. Human Approval" and status == "Done" for name, status in steps
    )
    applied_done = any(
        name == "7. Final Confirmation & Tracker" and status == "Done" for name, status in steps
    )

    core_stages = [
        ("1. Upload Resume", "Verified" if prof_done else ("Review & Confirm" if candidate else "Upload PDF/DOCX"), prof_done, not prof_done),
        ("2. Get Jobs", f"{len(jobs)} Found" if jobs_done else "Search / Manual", jobs_done, prof_done and not jobs_done),
        ("3. Prepare Resume", "Approved" if docs_approved else ("Drafted" if docs_count > 0 else "Tailor & Approve"), docs_approved, prof_done and jobs_done and not docs_approved),
        ("4. Apply & Track", "Ready / Tracked" if applied_done else "Confirm & Apply", applied_done, docs_approved and not applied_done),
    ]

    cards_html = []
    for title, subtitle, is_done, is_active in core_stages:
        cls = "bp-step bp-step-done" if is_done else ("bp-step bp-step-active" if is_active else "bp-step")
        icon = "✅" if is_done else ("🔵" if is_active else "⏳")
        cards_html.append(
            f'<div class="{cls}"><span class="bp-step-title">{icon} {html.escape(title)}</span>'
            f'<span class="bp-step-status">{html.escape(subtitle)}</span></div>'
        )
    st.markdown(f'<div class="bp-stepper">{"".join(cards_html)}</div>', unsafe_allow_html=True)

    target_page, btn_label = _next_target_page(
        candidate=candidate,
        jobs=jobs,
        matches=matches,
        workflow=workflow,
        docs_count=docs_count,
        applications=apps,
    )

    info_col, btn_col = st.columns([4, 1.3])
    with info_col:
        st.info(f"**Next Step:** {next_action}")
    with btn_col:
        if current_page != target_page:
            if st.button(btn_label, key=f"journey_cta_{current_page or 'global'}_{target_page}", use_container_width=True):
                navigate_to(target_page)
