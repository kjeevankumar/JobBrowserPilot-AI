"""Phase 8 tests for Human-in-the-Loop approval, backend validation, invalidation, and UI."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from agents.document_generator import DocumentGenerationAgent
from config.settings import Settings, configure_logging
from orchestrator.workflow import (
    InvalidTransitionError,
    WorkflowGuardError,
    WorkflowOrchestrator,
    load_workflow_state,
)
from schemas.application import ApprovalRecord, ApprovalStatus
from schemas.candidate import CandidateProfile, ExperienceItem
from schemas.job import JobPosting, JobSource
from schemas.workflow import WorkflowStage, WorkflowState
from services.approval_service import (
    ApprovalValidationError,
    invalidate_approval_record,
    load_approval_record,
    record_approval_decision,
    validate_approval_for_submission,
)
from services.document_service import (
    apply_document_edits,
    invalidate_if_stale,
)
from services.gemini_service import GeminiService


class _MockModelsAPI:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def get(self, model: str):
        return SimpleNamespace(name=model)

    def generate_content(self, model: str, contents: str, config):
        return SimpleNamespace(text=json.dumps(self._payload), parsed=None)


class _MockClient:
    def __init__(self, payload: dict) -> None:
        self.models = _MockModelsAPI(payload)


def _settings(tmp_path: Path, api_key: str = "AIzaSyMockKey1234567890123456") -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key=api_key,
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def _candidate(**overrides) -> CandidateProfile:
    base = dict(
        candidate_id="cand-app-1",
        full_name="Alex Rivera",
        email="alex@example.com",
        technical_skills=["Python", "FastAPI", "PostgreSQL"],
        experience=[
            ExperienceItem(
                company="Northstar Labs",
                title="Software Engineer",
                start_date="Jan 2022",
                end_date="Jan 2025",
                responsibilities=["Built FastAPI services."],
            )
        ],
        experience_years=3.0,
        source_resume_filename="alex.pdf",
        is_verified=True,
    )
    base.update(overrides)
    return CandidateProfile(**base)


def _job(**overrides) -> JobPosting:
    base = dict(
        job_id="greenhouse:cloudco:101",
        title="Backend Python Engineer",
        company="CloudCo",
        location="Remote",
        description="Build microservices with Python, FastAPI, and PostgreSQL.",
        required_skills=["Python", "FastAPI"],
        source=JobSource.GREENHOUSE,
    )
    base.update(overrides)
    return JobPosting(**base)


def _doc_payload() -> dict:
    return {
        "tailored_summary": "Backend engineer with 3 years of experience in Python and FastAPI.",
        "prioritized_skills": ["Python", "FastAPI", "PostgreSQL"],
        "tailored_experience": [
            {
                "company": "Northstar Labs",
                "title": "Software Engineer",
                "bullets": ["Built FastAPI services."],
            }
        ],
        "tailored_projects": [],
        "cover_letter_subject": "Application for Backend Python Engineer at CloudCo",
        "cover_letter_paragraphs": [
            "Dear CloudCo Hiring Team,",
            "I am applying for Backend Python Engineer at CloudCo with 3 years of experience in Python and FastAPI.",
        ],
        "suggested_wording_notes": ["Prioritized Python and FastAPI."],
        "missing_information_notes": [],
    }


def _generate_bundle(tmp_path: Path, cand: CandidateProfile, job: JobPosting):
    settings = _settings(tmp_path)
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    res = agent.generate_documents(cand, job)
    assert res.success is True and res.record is not None
    return settings, res.record


def _prepare_pending_workflow(orchestrator: WorkflowOrchestrator, cand: CandidateProfile, job: JobPosting, docs):
    state = orchestrator.initialize_workflow(cand)
    state = orchestrator.transition_stage(state, WorkflowStage.REVIEW_CANDIDATE)
    state = orchestrator.transition_stage(state, WorkflowStage.RESEARCH_JOBS)
    state = orchestrator.transition_stage(state, WorkflowStage.MATCH_JOBS)
    state = orchestrator.transition_stage(state, WorkflowStage.AWAIT_JOB_SELECTION)
    return orchestrator.enter_approval_stage(state, job=job, documents=docs)


def test_successful_explicit_approval_and_ready_to_submit(tmp_path: Path) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)

    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)
    assert pending.current_stage == WorkflowStage.PENDING_HUMAN_APPROVAL
    assert pending.approval_granted is False

    approved_state, approval_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=ApprovalStatus.APPROVED,
        reviewer_notes="Reviewed resume and cover letter.",
    )
    assert approved_state.current_stage == WorkflowStage.APPROVED
    assert approved_state.approval_granted is True
    assert approval_rec.decision == ApprovalStatus.APPROVED
    assert approval_rec.decided_at is not None
    assert approval_rec.workflow_id == pending.workflow_id
    assert approval_rec.document_id == draft_record.documents.document_id
    assert approval_rec.content_version == draft_record.documents.content_version

    ready_state = orchestrator.advance_to_ready_to_submit(
        approved_state,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        approval_record=approval_rec,
    )
    assert ready_state.current_stage == WorkflowStage.READY_TO_SUBMIT


@pytest.mark.parametrize("decision", [ApprovalStatus.REJECTED, ApprovalStatus.NEEDS_EDITING])
def test_rejected_and_needs_editing_block_progression(tmp_path: Path, decision: ApprovalStatus) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    blocked_state, rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=decision,
    )
    assert rec.decision == decision
    assert blocked_state.current_stage == WorkflowStage.PENDING_HUMAN_APPROVAL
    assert blocked_state.approval_granted is False

    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            blocked_state,
            candidate=cand,
            job=job,
            documents=draft_record.documents,
            approval_record=rec,
        )


def test_approval_without_documents_or_with_stale_documents_rejected(tmp_path: Path) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    # Approval without generated document files
    empty_docs = draft_record.documents.model_copy(
        update={"tailored_resume_path": None, "cover_letter_path": None}
    )
    with pytest.raises(ApprovalValidationError):
        record_approval_decision(
            workflow_id=pending.workflow_id,
            candidate=cand,
            job=job,
            documents=empty_docs,
            decision=ApprovalStatus.APPROVED,
            settings=settings,
        )

    # Validation without documents
    res_no_docs = validate_approval_for_submission(
        workflow_state=pending,
        candidate=cand,
        job=job,
        documents=None,
        approval_record=None,
    )
    assert res_no_docs.is_valid is False

    # Stale documents rejected at both recording and validation
    stale_docs = draft_record.documents.model_copy(
        update={"is_stale": True, "stale_reason": "Candidate updated"}
    )
    with pytest.raises(ApprovalValidationError):
        record_approval_decision(
            workflow_id=pending.workflow_id,
            candidate=cand,
            job=job,
            documents=stale_docs,
            decision=ApprovalStatus.APPROVED,
            settings=settings,
        )


def test_backend_validation_rejects_mismatched_ids_versions_and_missing_timestamp(
    tmp_path: Path,
) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    approved_state, valid_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=ApprovalStatus.APPROVED,
    )

    # Wrong candidate ID
    wrong_cand = _candidate(candidate_id="cand-other")
    assert (
        validate_approval_for_submission(
            workflow_state=approved_state,
            candidate=wrong_cand,
            job=job,
            documents=draft_record.documents,
            approval_record=valid_rec,
        ).is_valid
        is False
    )

    # Wrong job ID
    wrong_job = _job(job_id="other-job")
    assert (
        validate_approval_for_submission(
            workflow_state=approved_state,
            candidate=cand,
            job=wrong_job,
            documents=draft_record.documents,
            approval_record=valid_rec,
        ).is_valid
        is False
    )

    # Wrong document ID
    wrong_doc = draft_record.documents.model_copy(update={"document_id": "doc-other"})
    assert (
        validate_approval_for_submission(
            workflow_state=approved_state,
            candidate=cand,
            job=job,
            documents=wrong_doc,
            approval_record=valid_rec,
        ).is_valid
        is False
    )

    # Wrong content version
    wrong_ver_rec = valid_rec.model_copy(update={"content_version": "v-old-version"})
    assert (
        validate_approval_for_submission(
            workflow_state=approved_state,
            candidate=cand,
            job=job,
            documents=draft_record.documents,
            approval_record=wrong_ver_rec,
        ).is_valid
        is False
    )

    # Missing approval timestamp
    no_ts_rec = valid_rec.model_copy(update={"decided_at": None})
    res_no_ts = validate_approval_for_submission(
        workflow_state=approved_state,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        approval_record=no_ts_rec,
    )
    assert res_no_ts.is_valid is False
    assert any("timestamp" in r.lower() for r in res_no_ts.reasons)


def test_editing_and_regeneration_after_approval_invalidate_old_approval(tmp_path: Path) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    approved_state, approval_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=ApprovalStatus.APPROVED,
    )

    # Edit documents -> creates new version & marks old approval INVALIDATED
    edited = apply_document_edits(
        draft_record,
        cand,
        job,
        new_resume_summary="Edited summary after approval.",
        new_cover_letter_text="Dear CloudCo Hiring Team,\n\nEdited cover letter body for Backend Python Engineer.",
        settings=settings,
    )
    invalidated_state = orchestrator.invalidate_workflow_approval(
        approved_state,
        reason="Document edited after approval.",
        new_documents=edited.documents,
    )

    assert invalidated_state.current_stage == WorkflowStage.PENDING_HUMAN_APPROVAL
    assert invalidated_state.approval_granted is False
    reloaded_old_approval = load_approval_record(approval_id=approval_rec.approval_id, settings=settings)
    assert reloaded_old_approval is not None
    assert reloaded_old_approval.decision == ApprovalStatus.INVALIDATED

    # Old approval cannot authorize edited documents
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            invalidated_state,
            candidate=cand,
            job=job,
            documents=edited.documents,
            approval_record=reloaded_old_approval,
        )

    # Regeneration after approval also invalidates prior approval
    agent2 = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    # Re-approve edited first, then regenerate
    reapproved_state, new_rec = orchestrator.submit_approval_decision(
        invalidated_state,
        candidate=cand,
        job=job,
        documents=edited.documents,
        decision=ApprovalStatus.APPROVED,
    )
    regen_res = agent2.generate_documents(cand, job)
    assert regen_res.record is not None
    reloaded_after_regen = load_approval_record(approval_id=new_rec.approval_id, settings=settings)
    assert reloaded_after_regen is not None
    assert reloaded_after_regen.decision == ApprovalStatus.INVALIDATED
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            reapproved_state,
            candidate=cand,
            job=job,
            documents=regen_res.record.documents,
            approval_record=reloaded_after_regen,
        )


def test_candidate_and_job_changes_invalidate_approval(tmp_path: Path) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    approved_state, approval_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=ApprovalStatus.APPROVED,
    )

    # Candidate profile changes
    changed_cand = _candidate(technical_skills=["Python", "FastAPI", "PostgreSQL", "Docker"])
    stale_cand_docs = invalidate_if_stale(draft_record.documents, changed_cand, job, settings=settings)
    assert stale_cand_docs.is_stale is True
    reloaded_rec = load_approval_record(approval_id=approval_rec.approval_id, settings=settings)
    assert reloaded_rec is not None
    assert reloaded_rec.decision == ApprovalStatus.INVALIDATED
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            approved_state,
            candidate=changed_cand,
            job=job,
            documents=stale_cand_docs,
            approval_record=reloaded_rec,
        )

    # Job changes on fresh bundle
    settings2, draft_record2 = _generate_bundle(tmp_path / "j2", cand, job)
    orch2 = WorkflowOrchestrator(settings=settings2)
    pending2 = _prepare_pending_workflow(orch2, cand, job, draft_record2.documents)
    approved_state2, approval_rec2 = orch2.submit_approval_decision(
        pending2,
        candidate=cand,
        job=job,
        documents=draft_record2.documents,
        decision=ApprovalStatus.APPROVED,
    )
    changed_job = _job(title="Lead Backend Python Engineer")
    stale_job_docs = invalidate_if_stale(draft_record2.documents, cand, changed_job, settings=settings2)
    assert stale_job_docs.is_stale is True
    reloaded_rec2 = load_approval_record(approval_id=approval_rec2.approval_id, settings=settings2)
    assert reloaded_rec2 is not None
    assert reloaded_rec2.decision == ApprovalStatus.INVALIDATED
    with pytest.raises(WorkflowGuardError):
        orch2.advance_to_ready_to_submit(
            approved_state2,
            candidate=cand,
            job=changed_job,
            documents=stale_job_docs,
            approval_record=reloaded_rec2,
        )


def test_workflow_reload_bypass_attempts_and_invalid_transitions(tmp_path: Path) -> None:
    cand = _candidate()
    job = _job()
    settings, draft_record = _generate_bundle(tmp_path, cand, job)
    orchestrator = WorkflowOrchestrator(settings=settings)
    pending = _prepare_pending_workflow(orchestrator, cand, job, draft_record.documents)

    # Attempted bypass: advance_to_ready_to_submit with NO approval record
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            pending,
            candidate=cand,
            job=job,
            documents=draft_record.documents,
            approval_record=None,
        )

    # Attempted bypass: forged approval_granted=True without valid ApprovalRecord
    forged = pending.model_copy(update={"approval_granted": True})
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            forged,
            candidate=cand,
            job=job,
            documents=draft_record.documents,
            approval_record=None,
        )

    # Invalid transition from AWAIT_JOB_SELECTION directly to READY_TO_SUBMIT
    awaiting = WorkflowState(current_stage=WorkflowStage.AWAIT_JOB_SELECTION)
    with pytest.raises(InvalidTransitionError):
        orchestrator.transition_stage(awaiting, WorkflowStage.READY_TO_SUBMIT)

    # Explicit approval + workflow reload preserves approval state
    approved_state, approval_rec = orchestrator.submit_approval_decision(
        pending,
        candidate=cand,
        job=job,
        documents=draft_record.documents,
        decision=ApprovalStatus.APPROVED,
    )
    reloaded = load_workflow_state(approved_state.workflow_id, settings=settings)
    assert reloaded is not None
    assert reloaded.current_stage == WorkflowStage.APPROVED
    assert reloaded.approval_granted is True
    assert reloaded.approval_id == approval_rec.approval_id
    resumed = orchestrator.resume_workflow(approved_state.workflow_id, candidate=cand)
    assert resumed.state.current_stage == WorkflowStage.APPROVED

    # Explicitly invalidated record cannot proceed
    inv_rec = invalidate_approval_record(approval_rec, "Manual revocation", settings=settings)
    assert inv_rec.decision == ApprovalStatus.INVALIDATED
    with pytest.raises(WorkflowGuardError):
        orchestrator.advance_to_ready_to_submit(
            reloaded,
            candidate=cand,
            job=job,
            documents=draft_record.documents,
            approval_record=inv_rec,
        )


def test_approval_logging_contains_no_pii_or_secrets(tmp_path: Path) -> None:
    secret = "AIzaSyApprovalSecretKey1234567890"
    settings = _settings(tmp_path, api_key=secret)
    logger = configure_logging(settings, log_filename="approval_privacy.log", force_reconfigure=True)
    logger.setLevel(logging.INFO)

    cand = _candidate(full_name="Confidential Candidate Name", email="secret@example.com")
    job = _job()
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
    )
    gen = agent.generate_documents(cand, job)
    assert gen.record is not None

    record_approval_decision(
        workflow_id="wf-priv-1",
        candidate=cand,
        job=job,
        documents=gen.record.documents,
        decision=ApprovalStatus.APPROVED,
        settings=settings,
    )

    for h in logger.handlers:
        h.flush()
    log_text = (tmp_path / "logs" / "approval_privacy.log").read_text(encoding="utf-8")
    assert secret not in log_text
    assert "Confidential Candidate Name" not in log_text
    assert "secret@example.com" not in log_text
    assert "Dear CloudCo Hiring Team" not in log_text

    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def test_streamlit_approval_interface_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(
        "agents.resume_analyzer.get_profile_storage_dir",
        lambda settings=None: tmp_path / "candidate_profiles",
    )
    monkeypatch.setattr(
        "agents.job_research.get_jobs_storage_dir",
        lambda settings=None: tmp_path / "discovered_jobs",
    )
    monkeypatch.setattr(
        "services.document_service.get_generated_docs_storage_dir",
        lambda settings=None: tmp_path / "generated_docx",
    )
    monkeypatch.setattr(
        "services.document_service.get_docs_metadata_dir",
        lambda settings=None: tmp_path / "docs_meta",
    )
    monkeypatch.setattr(
        "services.approval_service.get_approvals_storage_dir",
        lambda settings=None: tmp_path / "approvals",
    )
    monkeypatch.setattr(
        "orchestrator.workflow.get_workflow_storage_dir",
        lambda settings=None: tmp_path / "workflows",
    )

    cand = _candidate()
    job = _job()
    settings = _settings(tmp_path)
    agent = DocumentGenerationAgent(
        gemini_service=GeminiService(settings=settings, client=_MockClient(_doc_payload())),
        settings=settings,
        docs_dir=tmp_path / "generated_docx",
        metadata_dir=tmp_path / "docs_meta",
    )
    gen_res = agent.generate_documents(cand, job)
    assert gen_res.record is not None

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.session_state["discovered_jobs"] = [job]
    app_test.session_state[f"doc_draft_{job.job_id}"] = gen_res.record
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Documents & Approval").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Documents & Approval"

    approve_buttons = [b for b in app_test.button if b.label == "Approve Exact Version"]
    assert approve_buttons
    approve_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    wf_state = app_test.session_state["active_workflow_state"]
    assert wf_state.current_stage == WorkflowStage.READY_TO_SUBMIT
    assert wf_state.approval_granted is True
    stored_approval = app_test.session_state[f"approval_record_{job.job_id}"]
    assert stored_approval.decision == ApprovalStatus.APPROVED
