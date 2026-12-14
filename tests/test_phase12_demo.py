"""Phase 12 tests: isolated Demo Mode, offline mock flow, full UI walkthrough, and safe reset."""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from config.settings import Settings
from agents.resume_analyzer import load_confirmed_profile
from orchestrator.workflow import WorkflowOrchestrator
from schemas.application import ApplicationStatus, ApprovalStatus, SubmissionStatus
from schemas.job import JobSource
from schemas.workflow import WorkflowStage
from agents.application_submitter import (
    ApplicationSubmissionAgent,
    SubmissionChannel,
    create_final_confirmation,
)
from services.application_tracker import ApplicationTracker
from services.demo_service import (
    generate_demo_documents,
    get_demo_root,
    get_demo_settings,
    initialize_demo_workspace,
    reset_demo_workspace,
)


def _isolated_base_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        greenhouse_board_tokens=[],
        arbeitnow_enabled=False,
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    settings.ensure_directories()
    return settings


def test_demo_workspace_initialization_and_offline_mock_generation(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    base = _isolated_base_settings(tmp_path)

    result = initialize_demo_workspace(base_settings=base)
    demo_settings: Settings = result["demo_settings"]  # type: ignore[assignment]
    candidate = result["candidate"]
    jobs = result["jobs"]
    workflow = result["workflow"]

    demo_root = get_demo_root(base)
    assert demo_root == (tmp_path / "data" / "demo").resolve()
    assert demo_settings.project_root == demo_root
    assert demo_settings.database_path == demo_root / "browserpilot_demo.db"
    assert demo_settings.database_path.is_file()

    assert candidate.is_verified is True
    assert "(DEMO)" in candidate.full_name
    assert len(jobs) >= 1
    assert all(j.is_sample and j.source == JobSource.SAMPLE for j in jobs)
    assert workflow.current_stage == WorkflowStage.AWAIT_JOB_SELECTION

    doc_res = generate_demo_documents(candidate, jobs[0], base_settings=base)
    assert doc_res.success is True
    assert doc_res.record is not None
    assert doc_res.record.documents.content_version.startswith("v-")
    assert "[DEMO MOCK DRAFT]" in doc_res.record.resume_draft.summary
    assert any("[DEMO MOCK FALLBACK]" in note for note in doc_res.record.resume_draft.suggested_wording_notes)
    resume_docx = Path(doc_res.record.documents.tailored_resume_path or "")
    cover_docx = Path(doc_res.record.documents.cover_letter_path or "")
    assert resume_docx.is_file()
    assert cover_docx.is_file()
    assert resume_docx.resolve().is_relative_to(demo_settings.generated_documents_dir.resolve())
    assert cover_docx.resolve().is_relative_to(demo_settings.generated_documents_dir.resolve())


def test_reset_demo_workspace_preserves_real_user_data(tmp_path: Path) -> None:
    base = _isolated_base_settings(tmp_path)

    real_profile = tmp_path / "data" / "candidate_profiles" / "confirmed_profile.json"
    real_profile.parent.mkdir(parents=True, exist_ok=True)
    real_profile.write_text('{"candidate_id": "real-user-1"}', encoding="utf-8")

    real_approval = tmp_path / "data" / "approvals" / "wf1_job1.json"
    real_approval.parent.mkdir(parents=True, exist_ok=True)
    real_approval.write_text('{"approval_id": "real-app-1"}', encoding="utf-8")

    real_doc = base.generated_documents_dir / "real_resume_v1.docx"
    real_doc.write_bytes(b"real-docx-bytes")

    real_tracker = ApplicationTracker(settings=base)
    assert base.database_path.is_file()

    demo_res = initialize_demo_workspace(base_settings=base)
    generate_demo_documents(demo_res["candidate"], demo_res["jobs"][0], base_settings=base)
    demo_root = get_demo_root(base)
    assert demo_root.is_dir()

    assert reset_demo_workspace(base_settings=base) is True
    assert not demo_root.exists()
    assert reset_demo_workspace(base_settings=base) is False

    # Verify real user workspace files and SQLite database are completely untouched
    assert real_profile.read_text(encoding="utf-8") == '{"candidate_id": "real-user-1"}'
    assert real_approval.read_text(encoding="utf-8") == '{"approval_id": "real-app-1"}'
    assert real_doc.read_bytes() == b"real-docx-bytes"
    assert base.database_path.is_file()
    assert real_tracker.db.get_schema_version() >= 1


def test_full_offline_demo_journey_via_ui(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "browserpilot.db"))

    base = _isolated_base_settings(tmp_path)
    monkeypatch.setattr("app.load_settings", lambda *args, **kwargs: base)
    monkeypatch.setattr("config.settings.load_settings", lambda *args, **kwargs: base)

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.run(timeout=20)
    assert not app_test.exception

    # 1. Activate Demo Mode from Dashboard without Gemini configured
    load_demo_btn = [b for b in app_test.button if b.label == "Load Demo Mode (Fictional Data)"][0]
    load_demo_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state["demo_mode"] is True

    # 2. Candidate Profile page shows fictional verified candidate
    app_test.sidebar.radio[0].set_value("Candidate Profile").run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state["confirmed_candidate_profile"].full_name == "Jordan Avery (DEMO)"

    # 3. Discover Jobs page shows clearly labelled sample postings
    app_test.sidebar.radio[0].set_value("Discover Jobs").run(timeout=20)
    assert not app_test.exception
    assert all(j.is_sample for j in app_test.session_state["discovered_jobs"])

    # 4. Match Results page ranks sample postings and lets user select one
    app_test.sidebar.radio[0].set_value("Match Results").run(timeout=20)
    assert not app_test.exception
    select_btn = [b for b in app_test.button if "Select for Documents" in b.label][0]
    select_btn.click().run(timeout=20)
    assert not app_test.exception
    selected_job_id = app_test.session_state["selected_job_id_for_docs"]
    assert selected_job_id

    # 5. Documents & Approval: offline mock generation + explicit human approval
    app_test.sidebar.radio[0].set_value("Documents & Approval").run(timeout=20)
    assert not app_test.exception
    mock_doc_btn = [b for b in app_test.button if b.label == "Generate Demo Documents (Offline Mock)"][0]
    mock_doc_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state[f"doc_draft_{selected_job_id}"].documents.content_version.startswith("v-")

    approve_btn = [b for b in app_test.button if b.label == "Approve Exact Version"][0]
    approve_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state[f"approval_record_{selected_job_id}"].decision == ApprovalStatus.APPROVED
    assert app_test.session_state["active_workflow_state"].current_stage == WorkflowStage.READY_TO_SUBMIT

    # 6. Application Tracker: enforce final confirmation gate, then record manual handoff
    app_test.sidebar.radio[0].set_value("Application Tracker").run(timeout=20)
    assert not app_test.exception

    submit_btn = [b for b in app_test.button if b.label == "Submit / Prepare Manual Handoff"][0]
    submit_btn.click().run(timeout=20)
    assert any("Final confirmation checkbox must be checked" in e.value for e in app_test.error)

    confirm_cb = [c for c in app_test.checkbox if "Final Confirmation:" in c.label][0]
    confirm_cb.check()
    submit_btn = [b for b in app_test.button if b.label == "Submit / Prepare Manual Handoff"][0]
    submit_btn.click().run(timeout=20)
    assert not app_test.exception

    exec_res = app_test.session_state["last_submission_result"]
    assert exec_res.status == SubmissionStatus.MANUAL_HANDOFF
    assert exec_res.application is not None
    assert exec_res.application.status == ApplicationStatus.MANUAL_SUBMISSION_REQUIRED

    # 7. Update tracked application status in isolated demo SQLite database
    status_box = [sb for sb in app_test.selectbox if sb.label == "New Status"][0]
    status_box.set_value(ApplicationStatus.INTERVIEW.value)
    upd_btn = [b for b in app_test.button if b.label == "Update Application Status"][0]
    upd_btn.click().run(timeout=20)
    assert not app_test.exception

    demo_settings = get_demo_settings(base)
    demo_tracker = ApplicationTracker(settings=demo_settings)
    reloaded = demo_tracker.get_application(exec_res.application.application_id)
    assert reloaded is not None
    assert reloaded.status == ApplicationStatus.INTERVIEW
    # Real user workspace must stay clean of demo records
    assert ApplicationTracker(settings=base).list_applications() == []
    assert load_confirmed_profile(settings=base) is None

    # 8. Check Settings page works safely without Gemini key
    app_test.sidebar.radio[0].set_value("Settings / API Status").run(timeout=20)
    assert not app_test.exception

    # 9. Reset Demo Data wipes old demo records & re-seeds clean demo state, then Exit Demo Mode
    app_test.sidebar.radio[0].set_value("Dashboard").run(timeout=20)
    reset_btn = [b for b in app_test.button if b.label == "Reset Demo Data"][0]
    reset_btn.click().run(timeout=20)
    assert not app_test.exception
    assert demo_tracker.list_applications() == []
    assert list(demo_settings.generated_documents_dir.glob("*.docx")) == []

    exit_btn = [b for b in app_test.button if b.label == "Exit Demo Mode"][0]
    exit_btn.click().run(timeout=20)
    assert not app_test.exception
    assert app_test.session_state["demo_mode"] is False

    assert reset_demo_workspace(base) is True
    assert not get_demo_root(base).exists()


def test_demo_sample_job_blocked_from_external_submission_and_mock_labels(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    base = _isolated_base_settings(tmp_path)

    demo_res = initialize_demo_workspace(base_settings=base)
    demo_settings: Settings = demo_res["demo_settings"]  # type: ignore[assignment]
    candidate = demo_res["candidate"]
    sample_job = demo_res["jobs"][0]
    wf = demo_res["workflow"]

    doc_res = generate_demo_documents(candidate, sample_job, base_settings=base)
    assert doc_res.record is not None
    docs = doc_res.record.documents

    orch = WorkflowOrchestrator(settings=demo_settings)
    wf = orch.enter_approval_stage(wf, job=sample_job, documents=docs)
    wf, approval = orch.submit_approval_decision(
        wf,
        candidate=candidate,
        job=sample_job,
        documents=docs,
        decision=ApprovalStatus.APPROVED,
    )
    wf = orch.advance_to_ready_to_submit(
        wf,
        candidate=candidate,
        job=sample_job,
        documents=docs,
        approval_record=approval,
    )
    conf = create_final_confirmation(
        candidate=candidate,
        job=sample_job,
        documents=docs,
        approval_record=approval,
        submission_method=SubmissionChannel.OFFICIAL_API.value,
    )

    submitter = ApplicationSubmissionAgent(settings=demo_settings)
    res = submitter.submit_application(
        workflow_state=wf,
        candidate=candidate,
        job=sample_job,
        documents=docs,
        approval_record=approval,
        confirmation=conf,
        channel=SubmissionChannel.OFFICIAL_API,
    )
    assert res.status == SubmissionStatus.MANUAL_HANDOFF
    assert res.error_category == "sample_job_no_external_submission"
    assert res.application is not None
    assert res.application.status == ApplicationStatus.MANUAL_SUBMISSION_REQUIRED
    assert res.provider_confirmation is None

