"""Streamlit Application Tracker & Final Submission Confirmation page (Phase 9)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st

from agents.application_submitter import SubmissionChannel, create_final_confirmation
from config.settings import Settings
from frontend.ui_helpers import (
    get_active_workflow_state,
    get_confirmed_candidate,
    get_discovered_jobs,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
)
from orchestrator.workflow import WorkflowError, WorkflowOrchestrator
from schemas.application import ApplicationStatus, ApprovalRecord, SubmissionStatus
from schemas.workflow import WorkflowStage
from services import document_service
from services.application_tracker import ApplicationTracker
from services.approval_service import load_approval_record, validate_approval_for_submission
from services.document_service import is_safe_generated_doc_path, load_document_draft_record

_CHANNEL_MAP = {
    "Manual Handoff (Recommended)": SubmissionChannel.MANUAL_HANDOFF,
    "Official Application API": SubmissionChannel.OFFICIAL_API,
    "Permitted Playwright Flow": SubmissionChannel.PLAYWRIGHT,
}


def _render_approved_doc_downloads(settings: Settings, docs) -> None:
    allowed_docs_dir = document_service.get_generated_docs_storage_dir(settings)
    dl1, dl2 = st.columns(2)
    with dl1:
        if is_safe_generated_doc_path(docs.tailored_resume_path, allowed_dir=allowed_docs_dir):
            resume_path = Path(docs.tailored_resume_path or "")
            st.download_button(
                "Download Approved Resume (.docx)",
                data=resume_path.read_bytes(),
                file_name=resume_path.name,
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"app_dl_res_{docs.document_id}_{docs.content_version}",
            )
    with dl2:
        if is_safe_generated_doc_path(docs.cover_letter_path, allowed_dir=allowed_docs_dir):
            cover_path = Path(docs.cover_letter_path or "")
            st.download_button(
                "Download Approved Cover Letter (.docx)",
                data=cover_path.read_bytes(),
                file_name=cover_path.name,
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"app_dl_cov_{docs.document_id}_{docs.content_version}",
            )


def _render_submission_section(settings: Settings, tracker: ApplicationTracker) -> None:
    st.subheader("Final Submission Confirmation & Execution")

    candidate = get_confirmed_candidate(settings)
    jobs = get_discovered_jobs(settings)
    wf_state = get_active_workflow_state(settings)

    if candidate is None or not jobs or wf_state is None or not wf_state.selected_job_id:
        st.info(
            "Select a job, generate documents, and approve an exact version on **Documents & Approval** "
            "before confirming submission here."
        )
        if candidate is None:
            if st.button("Go to Candidate Profile →", key="app_need_cand"):
                navigate_to("Candidate Profile")
        elif not jobs:
            if st.button("Go to Discover Jobs →", key="app_need_jobs"):
                navigate_to("Discover Jobs")
        else:
            if st.button("Go to Documents & Approval →", key="app_need_docs"):
                navigate_to("Documents & Approval")
        return

    selected_job = next((j for j in jobs if j.job_id == wf_state.selected_job_id), None)
    if selected_job is None:
        st.warning("Selected job from active workflow was not found in discovered jobs.")
        if st.button("Select a Job in Documents & Approval →", key="app_missing_sel"):
            navigate_to("Documents & Approval")
        return

    draft_rec = st.session_state.get(f"doc_draft_{selected_job.job_id}") or load_document_draft_record(
        job_id=selected_job.job_id, settings=settings
    )
    approval_rec: ApprovalRecord | None = st.session_state.get(
        f"approval_record_{selected_job.job_id}"
    ) or load_approval_record(
        workflow_id=wf_state.workflow_id,
        job_id=selected_job.job_id,
        settings=settings,
    )

    if draft_rec is None:
        st.info("No generated documents found for the selected job.")
        if st.button("Prepare Documents Now →", type="primary", key="app_prep_docs"):
            navigate_to("Documents & Approval")
        return

    if wf_state.current_stage in {WorkflowStage.TRACK_APPLICATION, WorkflowStage.COMPLETED}:
        tracked = next(
            (
                a
                for a in tracker.list_applications(candidate.candidate_id)
                if a.job_id == selected_job.job_id
            ),
            None,
        )
        if tracked is not None:
            with st.container(border=True):
                st.success(
                    f"**Application Recorded (`{tracked.status.value}`)** — {selected_job.title} at {selected_job.company or 'Unknown'}"
                )
                if selected_job.job_url:
                    st.link_button("Open Official Application URL", url=selected_job.job_url)
                _render_approved_doc_downloads(settings, draft_rec.documents)
                c_a, c_b = st.columns(2)
                with c_a:
                    if tracked.status == ApplicationStatus.MANUAL_SUBMISSION_REQUIRED:
                        if st.button("Mark as Submitted (Applied Manually)", type="primary", key=f"mark_sub_{tracked.application_id}"):
                            tracker.update_application_status(
                                tracked.application_id,
                                ApplicationStatus.SUBMITTED,
                                changed_by="candidate",
                                note="Confirmed manual submission on external portal.",
                            )
                            st.rerun()
                with c_b:
                    if st.button("Prepare Another Job →", key="app_another_job"):
                        navigate_to("Match Results")
            return

    validation = validate_approval_for_submission(
        workflow_state=wf_state,
        candidate=candidate,
        job=selected_job,
        documents=draft_rec.documents,
        approval_record=approval_rec,
    )
    if not validation.is_valid or approval_rec is None:
        st.warning(
            "Submission blocked until valid human approval is recorded: "
            + "; ".join(validation.reasons)
        )
        if st.button("Review & Approve in Documents & Approval →", type="primary", key="app_go_approve"):
            navigate_to("Documents & Approval")
        return

    with st.container(border=True):
        st.markdown(f"**Company:** {selected_job.company or 'Unknown'} | **Role:** {selected_job.title}")
        st.markdown(
            f"**Approved Document ID:** `{draft_rec.documents.document_id}` | "
            f"**Exact Version:** `{draft_rec.documents.content_version}`"
        )
        st.markdown(f"**Destination Application URL:** {selected_job.job_url or 'Not provided (Manual Handoff)'}")
        _render_approved_doc_downloads(settings, draft_rec.documents)

        channel_label = st.selectbox(
            "Submission Method",
            options=list(_CHANNEL_MAP.keys()),
        )
        selected_channel = _CHANNEL_MAP[channel_label]

        confirmed_checkbox = st.checkbox(
            "Final Confirmation: I explicitly confirm preparing/submitting this exact job and approved document version.",
            value=False,
            key=f"final_confirm_{selected_job.job_id}_{draft_rec.documents.content_version}",
        )

        if st.button("Submit / Prepare Manual Handoff", type="primary"):
            if not confirmed_checkbox:
                st.error("Final confirmation checkbox must be checked immediately before submission.")
            else:
                confirmation = create_final_confirmation(
                    candidate=candidate,
                    job=selected_job,
                    documents=draft_rec.documents,
                    approval_record=approval_rec,
                    submission_method=selected_channel.value,
                )
                orchestrator = WorkflowOrchestrator(settings=settings, application_tracker=tracker)
                try:
                    new_state, exec_res = orchestrator.execute_submission_step(
                        wf_state,
                        candidate=candidate,
                        job=selected_job,
                        documents=draft_rec.documents,
                        approval_record=approval_rec,
                        confirmation=confirmation,
                        channel=selected_channel,
                    )
                    st.session_state["active_workflow_state"] = new_state
                    st.session_state["last_submission_result"] = exec_res
                    if exec_res.status == SubmissionStatus.SUBMITTED:
                        st.success(
                            f"Application submitted! Provider confirmation: `{exec_res.provider_confirmation}`"
                        )
                    elif exec_res.status == SubmissionStatus.MANUAL_HANDOFF:
                        st.info(
                            "Manual application handoff ready. Open the official job URL and attach your approved DOCX files."
                        )
                        if exec_res.manual_handoff_url:
                            st.link_button("Open Official Application URL", url=exec_res.manual_handoff_url)
                    elif exec_res.status == SubmissionStatus.UNKNOWN:
                        st.warning(
                            f"Submission outcome is UNKNOWN: {exec_res.error_message}. Reconcile below before retrying."
                        )
                    else:
                        st.error(
                            f"Submission failed [{exec_res.error_category}]: {exec_res.error_message}"
                        )
                except WorkflowError as exc:
                    st.error(f"Submission blocked: {exc}")


def render_applications_page(settings: Settings) -> None:
    """Render the Application Tracker and Final Submission page."""
    st.header("Application Tracker")
    st.caption("SQLite-backed tracking, final submission confirmation, status history, and JSON migration.")

    tracker, db_error = get_tracker_safe(settings)
    if tracker is None:
        st.error(
            f"{db_error or 'SQLite database is currently unavailable.'} "
            "Verify `DATABASE_PATH` in your environment settings and directory write permissions."
        )
        return

    render_journey_banner(settings=settings, tracker=tracker, current_page="Application Tracker")

    with st.expander("Database Maintenance & JSON Migration"):
        st.caption("Safely import existing JSON workflows, approvals, and document metadata without deleting JSON backups.")
        if st.button("Migrate Existing JSON Records to SQLite"):
            report = tracker.migrate_json_records()
            st.success(
                f"Migration complete: {report.migrated_candidates} candidates, "
                f"{report.migrated_workflows} workflows, {report.migrated_documents} documents, "
                f"{report.migrated_approvals} approvals, {report.migrated_applications} applications "
                f"(skipped {report.skipped_count})."
            )
            if report.failed_records:
                st.warning(f"Failed records: {report.failed_records}")

    _render_submission_section(settings, tracker)

    st.divider()
    st.subheader("Tracked Applications (SQLite)")
    applications = tracker.list_applications()

    if not applications:
        st.info("No tracked applications in SQLite yet.")
        return

    rows = []
    for app in applications:
        rows.append(
            {
                "Company": app.company or "Unknown",
                "Job Title": app.job_title,
                "Applied / Saved": app.created_at.strftime("%Y-%m-%d %H:%M"),
                "Status": app.status.value,
                "Method": app.submission_method,
                "Approved Version": app.approved_document_version or "—",
                "Last Updated": app.updated_at.strftime("%Y-%m-%d %H:%M"),
                "Failure Reason": app.last_error_category or "—",
            }
        )
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    app_labels = [
        f"{a.job_title} — {a.company or 'Unknown'} [{a.status.value}] ({a.application_id})"
        for a in applications
    ]
    selected_idx = st.selectbox(
        "Select Application to Inspect or Update",
        options=list(range(len(applications))),
        format_func=lambda idx: app_labels[idx],
    )
    selected_app = applications[selected_idx]

    col_u, col_h = st.columns(2)
    with col_u:
        st.markdown("**Manual Progress Update**")
        with st.form(f"update_app_status_{selected_app.application_id}"):
            status_options = [s.value for s in ApplicationStatus]
            current_pos = status_options.index(selected_app.status.value)
            new_status_val = st.selectbox("New Status", options=status_options, index=current_pos)
            note_val = st.text_input("Status Note", value="", autocomplete="off")
            if st.form_submit_button("Update Application Status"):
                tracker.update_application_status(
                    selected_app.application_id,
                    ApplicationStatus(new_status_val),
                    changed_by="candidate",
                    note=note_val,
                )
                st.success(f"Updated status to `{new_status_val}`.")
                st.rerun()

    with col_h:
        st.markdown("**Status History**")
        history = tracker.get_status_history(selected_app.application_id)
        for item in history:
            prev = item.previous_status.value if item.previous_status else "NEW"
            st.caption(
                f"{item.changed_at.strftime('%Y-%m-%d %H:%M')} | `{prev}` → `{item.new_status.value}` "
                f"by *{item.changed_by}* {f'— {item.note}' if item.note else ''}"
            )

    attempts = tracker.get_submission_attempts(selected_app.application_id)
    if attempts:
        st.markdown("**Submission Attempts**")
        for att in attempts:
            st.write(
                f"- `{att.attempt_id}` | Method: `{att.submission_method}` | Status: `{att.result_status.value}` "
                f"| Version: `{att.content_version or '—'}` | Confirmation: `{att.provider_confirmation or '—'}`"
            )
            if att.result_status == SubmissionStatus.UNKNOWN:
                rc1, rc2 = st.columns(2)
                with rc1:
                    if st.button("Reconcile as SUBMITTED", key=f"rec_ok_{att.attempt_id}"):
                        tracker.reconcile_uncertain_attempt(
                            att.attempt_id, resolved_status=SubmissionStatus.SUBMITTED
                        )
                        st.rerun()
                with rc2:
                    if st.button("Reconcile as FAILED", key=f"rec_fail_{att.attempt_id}"):
                        tracker.reconcile_uncertain_attempt(
                            att.attempt_id, resolved_status=SubmissionStatus.FAILED
                        )
                        st.rerun()
