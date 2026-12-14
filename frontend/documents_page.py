"""Streamlit Documents & Approval page (Phases 7–8: generation, preview, edits, and explicit approval)."""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from agents.document_generator import DocumentGenerationAgent
from config.settings import Settings
from frontend.ui_helpers import (
    get_confirmed_candidate,
    get_discovered_jobs,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
    render_skill_chips,
)
from orchestrator.workflow import (
    WorkflowGuardError,
    WorkflowOrchestrator,
    load_workflow_state,
)
from schemas.application import ApprovalRecord, ApprovalStatus
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting
from schemas.workflow import WorkflowStage, WorkflowState
from services import document_service
from services.approval_service import load_approval_record, validate_approval_for_submission
from services.demo_service import generate_demo_documents
from services.local_fallback import generate_documents_locally
from services.document_service import (
    DocumentDraftRecord,
    apply_document_edits,
    invalidate_if_stale,
    is_safe_generated_doc_path,
    load_document_draft_record,
    save_document_draft_record,
)


_APPROVAL_ENTRY_STAGES = {
    WorkflowStage.AWAIT_JOB_SELECTION,
    WorkflowStage.GENERATE_DOCUMENTS,
    WorkflowStage.PENDING_HUMAN_APPROVAL,
    WorkflowStage.APPROVED,
}


def _create_ready_for_docs_workflow(
    orchestrator: WorkflowOrchestrator,
    candidate: CandidateProfile,
) -> WorkflowState:
    state = orchestrator.initialize_workflow(candidate)
    state = orchestrator.transition_stage(state, WorkflowStage.REVIEW_CANDIDATE)
    state = orchestrator.transition_stage(state, WorkflowStage.RESEARCH_JOBS)
    state = orchestrator.transition_stage(state, WorkflowStage.MATCH_JOBS)
    return orchestrator.transition_stage(state, WorkflowStage.AWAIT_JOB_SELECTION)


def _ensure_workflow_state(
    orchestrator: WorkflowOrchestrator,
    candidate: CandidateProfile,
    job: JobPosting,
    record: DocumentDraftRecord | None,
    settings: Settings,
    *,
    preparing_new_draft: bool = False,
) -> WorkflowState:
    state: WorkflowState | None = st.session_state.get("active_workflow_state")
    if state is None:
        try:
            state = load_workflow_state(settings=settings)
        except Exception:
            state = None

    switching_job = (
        state is not None
        and state.selected_job_id is not None
        and state.selected_job_id != job.job_id
    )
    must_reset = (
        state is None
        or switching_job
        or state.current_stage in {WorkflowStage.COMPLETED, WorkflowStage.CANCELLED, WorkflowStage.FAILED}
        or (preparing_new_draft and state.current_stage not in _APPROVAL_ENTRY_STAGES)
        or (
            state.current_stage
            in {
                WorkflowStage.COLLECT_INPUT,
                WorkflowStage.ANALYZE_RESUME,
                WorkflowStage.REVIEW_CANDIDATE,
                WorkflowStage.RESEARCH_JOBS,
                WorkflowStage.MATCH_JOBS,
            }
        )
    )
    if must_reset:
        state = _create_ready_for_docs_workflow(orchestrator, candidate)

    assert state is not None
    if record is not None and state.current_stage == WorkflowStage.AWAIT_JOB_SELECTION:
        state = orchestrator.enter_approval_stage(
            state,
            job=job,
            documents=record.documents,
        )
    st.session_state["active_workflow_state"] = state
    return state


def render_documents_page(settings: Settings) -> None:
    """Render the Document Generation, Preview, Editing, and Human Approval screen."""
    st.header("Documents & Approval")
    st.caption(
        "Review job-specific documents, edit drafts, and record explicit human approval. "
        "Generating or approving documents does NOT submit an application."
    )

    candidate = get_confirmed_candidate(settings)
    jobs = get_discovered_jobs(settings)
    tracker, db_error = get_tracker_safe(settings)
    render_journey_banner(settings=settings, tracker=tracker, current_page="Documents & Approval")

    if candidate is None:
        st.warning(
            "No candidate profile found. Upload, review, and confirm your resume on **Candidate Profile** first."
        )
        if st.button("Go to Candidate Profile →", type="primary", key="docs_need_cand"):
            navigate_to("Candidate Profile")
        return
    if not candidate.is_verified:
        st.warning(
            "Candidate profile is unverified. Confirm your profile on **Candidate Profile** before generating or approving documents."
        )
        if st.button("Confirm Profile Now →", type="primary", key="docs_verify_cand"):
            navigate_to("Candidate Profile")
        return
    if not jobs:
        st.info("No discovered jobs found. Discover or add a job on **Discover Jobs** first.")
        if st.button("Go to Discover Jobs →", type="primary", key="docs_need_jobs"):
            navigate_to("Discover Jobs")
        return

    preferred_job_id = st.session_state.get("selected_job_id_for_docs")
    if not preferred_job_id and st.session_state.get("active_workflow_state") is not None:
        preferred_job_id = st.session_state["active_workflow_state"].selected_job_id
    default_idx = 0
    if preferred_job_id:
        for idx, j in enumerate(jobs):
            if j.job_id == preferred_job_id:
                default_idx = idx
                break

    job_labels = [
        f"{'[SAMPLE] ' if j.is_sample else ''}{j.title} — {j.company or 'Unknown'} ({j.job_id})"
        for j in jobs
    ]
    selected_idx = st.selectbox(
        "Select Target Job Posting",
        options=list(range(len(jobs))),
        index=default_idx,
        format_func=lambda idx: job_labels[idx],
    )
    selected_job = jobs[selected_idx]
    st.session_state["selected_job_id_for_docs"] = selected_job.job_id

    st.info(
        f"**Selected Job:** {selected_job.title} at **{selected_job.company or 'Unknown Company'}** "
        f"| Location: `{selected_job.location or 'Unspecified'}` | Source: `{selected_job.source.value}`"
    )

    if selected_job.is_sample:
        st.warning(
            "Selected job is a fictional sample (`is_sample=True`). Documents and approvals are for demonstration only."
        )

    orchestrator = WorkflowOrchestrator(settings=settings)
    session_key = f"doc_draft_{selected_job.job_id}"
    record: DocumentDraftRecord | None = st.session_state.get(session_key)
    if record is None:
        loaded = load_document_draft_record(job_id=selected_job.job_id, settings=settings)
        if loaded is not None:
            record = loaded
            st.session_state[session_key] = record

    if record is not None:
        checked_docs = invalidate_if_stale(record.documents, candidate, selected_job, settings=settings)
        if checked_docs.is_stale and not record.documents.is_stale:
            record = record.model_copy(update={"documents": checked_docs})
            st.session_state[session_key] = record
            save_document_draft_record(record, settings=settings)

    if st.button("Generate Tailored Resume & Cover Letter", type="primary"):
        agent = DocumentGenerationAgent(settings=settings)
        with st.spinner("Generating fact-grounded documents with Gemini..."):
            gen_result = agent.generate_documents(candidate, selected_job)
        if (
            (not gen_result.success or gen_result.record is None)
            and gen_result.error_type in {"service_unavailable", "quota_exceeded", "timeout"}
        ):
            gen_result = generate_documents_locally(
                candidate,
                selected_job,
                reason=gen_result.error_message or "Gemini AI was temporarily busy (503).",
                settings=settings,
            )
            st.warning("Gemini AI was temporarily busy (503) — generated a clean local fact-grounded draft below.")
        if not gen_result.success or gen_result.record is None:
            st.error(gen_result.error_message or "Document generation failed.")
            for fw in gen_result.fact_check_warnings:
                st.warning(fw)
        else:
            record = gen_result.record
            st.session_state[session_key] = record
            wf_state = _ensure_workflow_state(
                orchestrator,
                candidate,
                selected_job,
                record,
                settings,
                preparing_new_draft=True,
            )
            wf_state = orchestrator.enter_approval_stage(
                wf_state,
                job=selected_job,
                documents=record.documents,
            )
            st.session_state["active_workflow_state"] = wf_state
            st.success(
                f"Generated version `{record.documents.content_version}` (Approval status: `PENDING`)."
            )

    if st.session_state.get("demo_mode") and not settings.is_gemini_configured():
        st.info(
            "Demo Mode Offline Fallback: Live Gemini credentials are not configured. "
            "Use the deterministic demo generator below to produce clearly labelled mock-generated sample documents."
        )
        if st.button("Generate Demo Documents (Offline Mock)"):
            demo_res = generate_demo_documents(candidate, selected_job, base_settings=settings)
            if demo_res.success and demo_res.record is not None:
                record = demo_res.record
                st.session_state[session_key] = record
                wf_state = _ensure_workflow_state(
                    orchestrator,
                    candidate,
                    selected_job,
                    record,
                    settings,
                    preparing_new_draft=True,
                )
                wf_state = orchestrator.enter_approval_stage(
                    wf_state,
                    job=selected_job,
                    documents=record.documents,
                )
                st.session_state["active_workflow_state"] = wf_state
                st.success(
                    f"Generated offline demo mock version `{record.documents.content_version}` "
                    "(Approval status: `PENDING` — not a live Gemini call)."
                )

    if record is None:
        st.info("Click **Generate Tailored Resume & Cover Letter** above to draft documents for this job.")
        return

    wf_state = _ensure_workflow_state(orchestrator, candidate, selected_job, record, settings)
    approval_key = f"approval_record_{selected_job.job_id}"
    approval_record: ApprovalRecord | None = st.session_state.get(approval_key)
    if approval_record is None:
        approval_record = load_approval_record(
            workflow_id=wf_state.workflow_id,
            job_id=selected_job.job_id,
            settings=settings,
        )
        if approval_record is not None:
            st.session_state[approval_key] = approval_record

    docs = record.documents
    effective_approval_status = (
        approval_record.decision
        if approval_record is not None
        and approval_record.content_version == docs.content_version
        else ApprovalStatus.PENDING
    )
    if approval_record is not None and approval_record.decision == ApprovalStatus.INVALIDATED:
        effective_approval_status = ApprovalStatus.INVALIDATED
    elif docs.is_stale and effective_approval_status == ApprovalStatus.APPROVED:
        effective_approval_status = ApprovalStatus.INVALIDATED

    st.divider()
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("Document Version", docs.content_version)
    with c2:
        st.metric("Document Validity", "Stale — Regenerate" if docs.is_stale else "Valid")
    with c3:
        st.metric("Approval Status", effective_approval_status.value)
    with c4:
        st.metric("Workflow Stage", wf_state.current_stage.value)

    if effective_approval_status == ApprovalStatus.INVALIDATED:
        reason = (
            (approval_record.invalidation_reason if approval_record else None)
            or docs.stale_reason
            or "Documents or context changed after prior approval."
        )
        st.error(f"Previous approval was **INVALIDATED**: {reason} Fresh review and approval are required.")
    elif docs.is_stale:
        st.error(
            f"Documents are stale: {docs.stale_reason} Regenerate documents before approval."
        )
    elif (
        effective_approval_status == ApprovalStatus.APPROVED
        and approval_record is not None
        and approval_record.decided_at is not None
    ):
        st.success(
            f"Approved at `{approval_record.decided_at.strftime('%Y-%m-%d %H:%M:%S UTC')}` "
            f"for version `{approval_record.content_version}` (Submission not yet executed)."
        )

    if docs.fact_check_warnings:
        with st.expander(f"Fact-Check Warnings ({len(docs.fact_check_warnings)})", expanded=True):
            for warn in docs.fact_check_warnings:
                st.warning(warn)

    if docs.missing_information_warnings:
        with st.expander(f"Missing Information Notices ({len(docs.missing_information_warnings)})"):
            for warn in docs.missing_information_warnings:
                st.info(warn)

    with st.expander("Preview Tailored Resume & Cover Letter", expanded=True):
        st.markdown(f"**Document ID:** `{docs.document_id}` | **Version:** `{docs.content_version}`")
        tab_resume, tab_cover = st.tabs(["Tailored Resume Preview", "Cover Letter Preview"])
        with tab_resume:
            st.markdown(f"#### {candidate.full_name or 'Candidate'}")
            contact_line = " | ".join(p for p in [candidate.email, candidate.phone, candidate.location] if p)
            if contact_line:
                st.caption(contact_line)
            st.write("**Professional Summary:**")
            st.write(record.resume_draft.summary or "—")
            st.write("**Prioritized Skills:**")
            render_skill_chips(record.resume_draft.prioritized_skills)
            if record.resume_draft.experience_sections:
                st.write("**Experience:**")
                for exp in record.resume_draft.experience_sections:
                    end_lbl = "Present" if exp.is_current else (exp.end_date or "")
                    dates = " – ".join(p for p in [exp.start_date or "", end_lbl] if p)
                    st.markdown(f"- **{exp.title}** — {exp.company}" + (f" ({dates})" if dates else ""))
                    for b in exp.bullets:
                        st.caption(f"  • {b}")
            if record.resume_draft.project_sections:
                st.write("**Projects:**")
                for proj in record.resume_draft.project_sections:
                    tech = f" [{', '.join(proj.technologies)}]" if proj.technologies else ""
                    st.markdown(f"- **{proj.name}**{tech}")
                    if proj.description:
                        st.caption(f"  {proj.description}")
        with tab_cover:
            if record.cover_letter_draft.subject:
                st.markdown(f"**Subject:** {record.cover_letter_draft.subject}")
            st.text(record.cover_letter_draft.full_text)

    with st.form(f"edit_docs_form_{selected_job.job_id}"):
        st.subheader("Edit Drafts (Saving creates a new version and resets approval)")
        edited_summary = st.text_area(
            "Tailored Resume Professional Summary",
            value=record.resume_draft.summary,
            height=100,
        )
        edited_cover = st.text_area(
            "Cover Letter Body",
            value=record.cover_letter_draft.full_text,
            height=220,
        )
        save_edits = st.form_submit_button("Save Edits (Creates New Version)")

    if save_edits:
        updated_record = apply_document_edits(
            record,
            candidate,
            selected_job,
            new_resume_summary=edited_summary,
            new_cover_letter_text=edited_cover,
            settings=settings,
        )
        st.session_state[session_key] = updated_record
        wf_state = orchestrator.invalidate_workflow_approval(
            wf_state,
            reason="Documents edited; fresh approval required.",
            new_documents=updated_record.documents,
        )
        st.session_state["active_workflow_state"] = wf_state
        st.session_state[approval_key] = load_approval_record(
            workflow_id=wf_state.workflow_id,
            job_id=selected_job.job_id,
            settings=settings,
        )
        st.success(
            f"Saved new version `{updated_record.documents.content_version}`. "
            "Prior approval invalidated; status reset to `PENDING`."
        )
        st.rerun()

    st.subheader("Human-in-the-Loop Approval Decision")
    st.caption(
        "Approving binds your decision to this exact candidate, job, and document version. "
        "No application is submitted in Phase 8."
    )
    reviewer_notes = st.text_input(
        "Reviewer Notes (optional)", key=f"notes_{selected_job.job_id}", autocomplete="off"
    )

    b1, b2, b3 = st.columns(3)
    decision_clicked: ApprovalStatus | None = None
    with b1:
        if st.button("Approve Exact Version", type="primary", key=f"approve_{selected_job.job_id}"):
            decision_clicked = ApprovalStatus.APPROVED
    with b2:
        if st.button("Needs Editing", key=f"needs_edit_{selected_job.job_id}"):
            decision_clicked = ApprovalStatus.NEEDS_EDITING
    with b3:
        if st.button("Reject", key=f"reject_{selected_job.job_id}"):
            decision_clicked = ApprovalStatus.REJECTED

    if decision_clicked is not None:
        try:
            if wf_state.current_stage not in {
                WorkflowStage.PENDING_HUMAN_APPROVAL,
                WorkflowStage.APPROVED,
            }:
                wf_state = _create_ready_for_docs_workflow(orchestrator, candidate)
            wf_state = orchestrator.enter_approval_stage(
                wf_state,
                job=selected_job,
                documents=record.documents,
            )
            wf_state, new_approval = orchestrator.submit_approval_decision(
                wf_state,
                candidate=candidate,
                job=selected_job,
                documents=record.documents,
                decision=decision_clicked,
                reviewer_notes=reviewer_notes,
            )
            if decision_clicked == ApprovalStatus.APPROVED:
                wf_state = orchestrator.advance_to_ready_to_submit(
                    wf_state,
                    candidate=candidate,
                    job=selected_job,
                    documents=record.documents,
                    approval_record=new_approval,
                )
            updated_docs = record.documents.model_copy(update={"approval_status": decision_clicked})
            record = record.model_copy(update={"documents": updated_docs})
            st.session_state[session_key] = record
            st.session_state[approval_key] = new_approval
            st.session_state["active_workflow_state"] = wf_state
            save_document_draft_record(record, settings=settings)
            if tracker is not None:
                try:
                    tracker.upsert_candidate(candidate)
                    tracker.upsert_workflow(wf_state)
                    tracker.upsert_generated_documents(record.documents, candidate_id=candidate.candidate_id)
                    tracker.upsert_approval_record(new_approval)
                except Exception:
                    st.warning("Saved locally to JSON, but could not mirror approval record to SQLite.")
            st.rerun()
        except WorkflowGuardError as exc:
            st.error(f"Approval blocked by backend validation: {exc}")

    # Live backend readiness indicator
    validation = validate_approval_for_submission(
        workflow_state=wf_state,
        candidate=candidate,
        job=selected_job,
        documents=record.documents,
        approval_record=approval_record,
    )
    if validation.is_valid:
        st.info(
            "Backend Gate Status: **READY_TO_SUBMIT** — Open **Application Tracker** to complete your separate Final Submission Confirmation."
        )
        if st.button("Proceed to Apply / Submit Job →", type="primary", key=f"docs_go_apply_{selected_job.job_id}"):
            navigate_to("Application Tracker")
    else:
        st.caption(f"Backend Gate Status: **Blocked** ({'; '.join(validation.reasons)})")
    if db_error:
        st.caption(f"SQLite sync note: {db_error}")

    st.subheader("Download Generated DOCX Files")
    allowed_docs_dir = document_service.get_generated_docs_storage_dir(settings)
    dl1, dl2 = st.columns(2)
    with dl1:
        if is_safe_generated_doc_path(docs.tailored_resume_path, allowed_dir=allowed_docs_dir):
            resume_path = Path(docs.tailored_resume_path or "")
            st.download_button(
                "Download Tailored Resume (.docx)",
                data=resume_path.read_bytes(),
                file_name=resume_path.name,
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
    with dl2:
        if is_safe_generated_doc_path(docs.cover_letter_path, allowed_dir=allowed_docs_dir):
            cover_path = Path(docs.cover_letter_path or "")
            st.download_button(
                "Download Cover Letter (.docx)",
                data=cover_path.read_bytes(),
                file_name=cover_path.name,
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
