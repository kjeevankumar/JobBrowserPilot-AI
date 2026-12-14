"""Streamlit Workflow Dashboard: real persisted metrics, journey status, and orchestration."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from agents.job_research import (
    DEFAULT_GREENHOUSE_PRESET_TOKENS,
    DEFAULT_LEVER_PRESET_TOKENS,
    JobSearchQuery,
)
from config.settings import Settings
from frontend.ui_helpers import (
    count_generated_document_sets,
    get_active_workflow_state,
    get_confirmed_candidate,
    get_discovered_jobs,
    get_match_batch,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
)
from orchestrator.workflow import WorkflowExecutionResult, WorkflowOrchestrator
from schemas.application import ApplicationStatus
from schemas.candidate import CandidateProfile
from schemas.job import JobSource
from schemas.workflow import WorkflowRunStatus, WorkflowStage, WorkflowState
from services.application_tracker import ApplicationTracker
from services.demo_service import initialize_demo_workspace, reset_demo_workspace

_AWAITING_ACTION_STATUSES = {
    ApplicationStatus.SAVED,
    ApplicationStatus.DOCUMENTS_DRAFTED,
    ApplicationStatus.PENDING_APPROVAL,
    ApplicationStatus.APPROVED,
    ApplicationStatus.READY_TO_SUBMIT,
    ApplicationStatus.MANUAL_SUBMISSION_REQUIRED,
    ApplicationStatus.ERROR,
}


def _clear_workspace_session_cache() -> None:
    prefixes = ("doc_draft_", "approval_record_", "final_confirm_")
    keys = [
        "confirmed_candidate_profile",
        "active_candidate_profile",
        "discovered_jobs",
        "match_batch_result",
        "active_workflow_state",
        "selected_job_id_for_docs",
        "last_job_research_result",
        "last_submission_result",
    ]
    for k in keys:
        st.session_state.pop(k, None)
    for k in list(st.session_state.keys()):
        if isinstance(k, str) and k.startswith(prefixes):
            st.session_state.pop(k, None)


def _parse_tokens(raw: str) -> list[str]:
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _render_overview_metrics(
    settings: Settings,
    candidate: CandidateProfile | None,
    active_state: WorkflowState | None,
    tracker: ApplicationTracker | None,
    db_error: str | None,
) -> None:
    jobs = get_discovered_jobs(settings)
    matches = get_match_batch(settings)
    docs_count = count_generated_document_sets(settings)
    apps = tracker.list_applications() if tracker is not None else []

    if candidate is None:
        cand_label = "Not Uploaded"
    elif candidate.is_verified:
        cand_label = "Verified"
    else:
        cand_label = "Unverified"

    wf_status_label = active_state.workflow_status.value if active_state else "NOT_STARTED"
    wf_stage_label = active_state.current_stage.value if active_state else "COLLECT_INPUT"

    matched_total = (
        len(matches.real_matches) + len(matches.sample_matches) if matches is not None else 0
    )
    submitted_count = sum(1 for a in apps if a.status == ApplicationStatus.SUBMITTED)
    awaiting_count = sum(1 for a in apps if a.status in _AWAITING_ACTION_STATUSES)

    r1c1, r1c2, r1c3, r1c4 = st.columns(4)
    with r1c1:
        st.metric("Candidate Profile", cand_label)
    with r1c2:
        st.metric("Workflow Status", wf_status_label)
    with r1c3:
        st.metric("Workflow Stage", wf_stage_label)
    with r1c4:
        gemini_label = (
            f"Ready ({settings.gemini_model})"
            if settings.is_gemini_configured()
            else "Not Configured"
        )
        st.metric("Gemini Integration", gemini_label)

    r2c1, r2c2, r2c3, r2c4, r2c5 = st.columns(5)
    with r2c1:
        st.metric("Jobs Discovered", len(jobs))
    with r2c2:
        st.metric("Matched Jobs", matched_total)
    with r2c3:
        st.metric("Document Sets", docs_count)
    with r2c4:
        st.metric("Submitted", submitted_count)
    with r2c5:
        st.metric("Awaiting Action", awaiting_count)

    if db_error:
        st.error(f"{db_error} — Check `DATABASE_PATH` permissions or disk path.")
    elif apps:
        st.subheader("Recent Application Activity")
        recent_rows = [
            {
                "Company": a.company or "Unknown",
                "Job Title": a.job_title,
                "Status": a.status.value,
                "Method": a.submission_method,
                "Doc Version": a.approved_document_version or "—",
                "Updated": a.updated_at.strftime("%Y-%m-%d %H:%M"),
            }
            for a in apps[:5]
        ]
        st.dataframe(pd.DataFrame(recent_rows), width="stretch", hide_index=True)


def _render_workflow_state_panel(
    state: WorkflowState,
    orchestrator: WorkflowOrchestrator,
    candidate: CandidateProfile | None,
    settings: Settings,
) -> None:
    st.subheader(f"Active Workflow: `{state.workflow_id}`")

    st.progress(
        state.progress_percent / 100.0,
        text=f"{state.progress_percent}% — {state.progress_message}",
    )

    c_left, c_right = st.columns(2)
    with c_left:
        st.write("**Completed Stages:**")
        if state.completed_stages:
            st.write(" → ".join(s.value for s in state.completed_stages))
        else:
            st.caption("None yet")

        if state.summary:
            st.write("**Agent Results Summary:**")
            st.json(state.summary)

    with c_right:
        st.write(f"**Retry Count:** {state.retry_count}")
        st.write(f"**Updated:** {state.updated_at.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        if state.selected_job_id:
            st.write(f"**Selected Job ID:** `{state.selected_job_id}`")
        if state.selected_document_version:
            st.write(f"**Document Version:** `{state.selected_document_version}`")
        if state.source_warnings:
            with st.expander(f"Source & Extraction Warnings ({len(state.source_warnings)})"):
                for w in state.source_warnings:
                    st.warning(w)

    if state.current_stage == WorkflowStage.FAILED:
        st.error(
            f"Failed at `{state.failed_stage.value if state.failed_stage else 'UNKNOWN'}` "
            f"[{state.error_category or 'error'}]: {state.error_message}"
        )
        if state.error_category == "missing_candidate_profile" and candidate is not None and candidate.is_verified:
            st.info(
                "Your candidate profile is now confirmed! Click **Retry Failed Workflow** below or **Start Workflow** above."
            )
        col_r, col_c = st.columns(2)
        with col_r:
            if st.button("Retry Failed Workflow", type="primary"):
                tokens = st.session_state.get(
                    "wf_last_tokens", list(settings.greenhouse_board_tokens)
                )
                lever_tokens = st.session_state.get(
                    "wf_last_lever_tokens", list(settings.lever_board_tokens)
                )
                sources = st.session_state.get("wf_last_sources", [JobSource.ARBEITNOW])
                include_sample = st.session_state.get("wf_last_include_sample", False)
                res = orchestrator.resume_workflow(
                    state.workflow_id,
                    candidate=candidate,
                    query=JobSearchQuery(
                        keywords=st.session_state.get("wf_last_keywords", ""),
                        location=st.session_state.get("wf_last_location", ""),
                        experience_level=st.session_state.get("wf_last_exp_level", ""),
                        sources=sources,
                        greenhouse_tokens=tokens,
                        lever_tokens=lever_tokens,
                        include_sample_fallback=include_sample,
                        apply_candidate_defaults=False,
                    ),
                    retry=True,
                )
                st.session_state["active_workflow_state"] = res.state
                if res.research_result:
                    st.session_state["discovered_jobs"] = res.research_result.jobs
                if res.match_result:
                    st.session_state["match_batch_result"] = res.match_result
                st.rerun()
        with col_c:
            if st.button("Cancel Workflow"):
                cancelled = orchestrator.cancel_workflow(state)
                st.session_state["active_workflow_state"] = cancelled
                st.rerun()
    elif state.workflow_status not in {WorkflowRunStatus.COMPLETED, WorkflowRunStatus.CANCELLED}:
        if state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION:
            st.info(
                "Discovery and matching are complete. Open **Match Results** to inspect scores "
                "and select a job for **Documents & Approval**."
            )
            if st.button("Open Match Results →", type="primary", key="dash_open_matches"):
                navigate_to("Match Results")
        if st.button("Cancel Current Workflow"):
            cancelled = orchestrator.cancel_workflow(state)
            st.session_state["active_workflow_state"] = cancelled
            st.rerun()


def render_dashboard(settings: Settings) -> None:
    """Render the unified JobPilot AI Dashboard."""
    st.header("Dashboard")
    st.caption(
        "Persisted pipeline overview, end-to-end journey guidance, and orchestrated workflow launcher."
    )

    candidate = get_confirmed_candidate(settings)
    active_state = get_active_workflow_state(settings)
    tracker, db_error = get_tracker_safe(settings)
    orchestrator = WorkflowOrchestrator(settings=settings, application_tracker=tracker)

    render_journey_banner(settings=settings, tracker=tracker, current_page="Dashboard")

    qa1, qa2, qa3, qa4 = st.columns(4)
    with qa1:
        if st.button("📄 1. Upload Resume", use_container_width=True, key="qa_cand"):
            navigate_to("Candidate Profile")
    with qa2:
        if st.button("🔍 2. Discover Jobs", use_container_width=True, key="qa_jobs"):
            navigate_to("Discover Jobs")
    with qa3:
        if st.button("📝 3. Prepare Resume", use_container_width=True, key="qa_docs"):
            navigate_to("Documents & Approval")
    with qa4:
        if st.button("🚀 4. Apply & Track", use_container_width=True, key="qa_apply"):
            navigate_to("Application Tracker")

    _render_overview_metrics(settings, candidate, active_state, tracker, db_error)

    st.divider()
    st.subheader("Start Orchestrated Workflow (Profile → Discover → Match)")

    if candidate is None:
        st.warning(
            "No candidate profile found. Go to **Candidate Profile** to upload, review, and confirm your resume first."
        )
    elif not candidate.is_verified:
        st.warning(
            "Active candidate profile is not yet confirmed. Confirm it on **Candidate Profile** before running the workflow."
        )
    else:
        st.success(
            f"Confirmed Candidate Ready (`{candidate.candidate_id}`): "
            f"Target Role = `{candidate.target_role or 'Not set'}` | "
            f"Preferred Location = `{candidate.preferred_location or 'Not set'}`"
        )

    default_tokens = list(settings.greenhouse_board_tokens) or list(
        DEFAULT_GREENHOUSE_PRESET_TOKENS
    )
    default_lever_tokens = list(settings.lever_board_tokens) or list(
        DEFAULT_LEVER_PRESET_TOKENS
    )
    exp_options = [
        "Any",
        "Fresher / Entry-Level (0-2 yrs)",
        "Internship",
        "Entry / Junior",
        "Mid-Level",
        "Senior",
    ]
    default_exp_idx = 0
    if candidate is not None and candidate.experience_years is not None and candidate.experience_years < 2.0:
        default_exp_idx = 1

    with st.form("start_workflow_form"):
        c1, c2, c3 = st.columns(3)
        with c1:
            kw_default = candidate.target_role or "" if candidate else ""
            keywords = st.text_input("Role Keywords", value=kw_default, autocomplete="off")
        with c2:
            raw_loc = (candidate.preferred_location or "").strip() if candidate else ""
            loc_default = "" if raw_loc.lower() == "location" else raw_loc
            location = st.text_input(
                "Location",
                value=loc_default,
                placeholder="e.g. India, Bengaluru, Hyderabad, Remote (blank = all)",
                autocomplete="off",
            )
        with c3:
            experience_level = st.selectbox(
                "Experience Level",
                options=exp_options,
                index=default_exp_idx,
            )

        source_choices = st.multiselect(
            "Discovery Sources",
            options=[
                "Lever Public Board API",
                "Greenhouse Public Board API",
                "Remotive Public API",
                "Jobicy Public API",
                "Himalayas Public API",
                "Arbeitnow Public API",
                "Sample Data (Demo Only)",
            ],
            default=[
                "Lever Public Board API",
                "Greenhouse Public Board API",
                "Remotive Public API",
                "Jobicy Public API",
                "Himalayas Public API",
                "Arbeitnow Public API",
            ],
        )
        t1, t2 = st.columns(2)
        with t1:
            lever_tokens_raw = st.text_input(
                "Lever Company Tokens (India-friendly, comma-separated)",
                value=", ".join(default_lever_tokens),
                placeholder="e.g. paytm, meesho, zeta, cred",
                autocomplete="off",
            )
        with t2:
            tokens_raw = st.text_input(
                "Greenhouse Board Tokens (comma-separated)",
                value=", ".join(default_tokens),
                placeholder="e.g. inmobi, zscaler, mongodb, databricks, stripe, rubrik",
                autocomplete="off",
            )
        start_clicked = st.form_submit_button("Start Workflow", type="primary")

    if start_clicked:
        sources: list[JobSource] = []
        if "Lever Public Board API" in source_choices:
            sources.append(JobSource.LEVER)
        if "Greenhouse Public Board API" in source_choices:
            sources.append(JobSource.GREENHOUSE)
        if "Remotive Public API" in source_choices:
            sources.append(JobSource.REMOTIVE)
        if "Jobicy Public API" in source_choices:
            sources.append(JobSource.JOBICY)
        if "Himalayas Public API" in source_choices:
            sources.append(JobSource.HIMALAYAS)
        if "Arbeitnow Public API" in source_choices:
            sources.append(JobSource.ARBEITNOW)
        include_sample = "Sample Data (Demo Only)" in source_choices
        tokens = _parse_tokens(tokens_raw)
        lever_tokens = _parse_tokens(lever_tokens_raw)
        exp_val = "" if experience_level == "Any" else experience_level

        st.session_state["wf_last_keywords"] = keywords
        st.session_state["wf_last_location"] = location
        st.session_state["wf_last_exp_level"] = exp_val
        st.session_state["wf_last_sources"] = sources
        st.session_state["wf_last_tokens"] = tokens
        st.session_state["wf_last_lever_tokens"] = lever_tokens
        st.session_state["wf_last_include_sample"] = include_sample

        query = JobSearchQuery(
            keywords=keywords,
            location=location,
            experience_level=exp_val,
            sources=sources,
            greenhouse_tokens=tokens,
            lever_tokens=lever_tokens,
            include_sample_fallback=include_sample,
            apply_candidate_defaults=False,
        )
        with st.status("Running JobPilot AI workflow...", expanded=True) as status_box:
            result: WorkflowExecutionResult = orchestrator.run_from_confirmed_profile(
                candidate=candidate,
                query=query,
            )
            st.session_state["active_workflow_state"] = result.state
            if result.research_result:
                st.session_state["discovered_jobs"] = result.research_result.jobs
            if result.match_result:
                st.session_state["match_batch_result"] = result.match_result
            if result.state.current_stage == WorkflowStage.FAILED:
                status_box.update(
                    label=f"Workflow failed at {result.state.failed_stage.value if result.state.failed_stage else 'UNKNOWN'}",
                    state="error",
                )
            else:
                status_box.update(
                    label=f"Workflow reached {result.state.current_stage.value}",
                    state="complete",
                )

    latest_state: WorkflowState | None = st.session_state.get("active_workflow_state")
    if latest_state is not None:
        st.divider()
        _render_workflow_state_panel(latest_state, orchestrator, candidate, settings)

    st.divider()
    with st.expander("Demo Mode (Isolated Fictional Walkthrough)", expanded=bool(st.session_state.get("demo_mode"))):
        st.caption(
            "Load a reproducible fictional candidate profile and [SAMPLE] jobs inside `data/demo/` "
            "without touching real user profiles, documents, approvals, or SQLite records."
        )
        d1, d2, d3 = st.columns(3)
        with d1:
            if st.button("Load Demo Mode (Fictional Data)"):
                initialize_demo_workspace(settings)
                _clear_workspace_session_cache()
                st.session_state["demo_mode"] = True
                st.rerun()
        with d2:
            if st.session_state.get("demo_mode") and st.button("Reset Demo Data"):
                reset_demo_workspace(settings)
                initialize_demo_workspace(settings)
                _clear_workspace_session_cache()
                st.session_state["demo_mode"] = True
                st.rerun()
        with d3:
            if st.session_state.get("demo_mode") and st.button("Exit Demo Mode"):
                _clear_workspace_session_cache()
                st.session_state["demo_mode"] = False
                st.rerun()
