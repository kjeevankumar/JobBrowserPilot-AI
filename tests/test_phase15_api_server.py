"""Phase 15 tests for the Starlette REST API serving the Vite + React frontend."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import docx
from starlette.testclient import TestClient

from api_server import create_app
from config.settings import Settings
from services.gemini_service import GeminiService, GeminiUnavailableError


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        greenhouse_board_tokens=[],
        lever_board_tokens=[],
        arbeitnow_enabled=False,
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    settings.ensure_directories()
    return settings


def test_api_end_to_end_demo_documents_approval_submit_and_cleanup(tmp_path: Path) -> None:
    app = create_app(settings=_settings(tmp_path), clean_on_startup=False)
    with TestClient(app) as client:
        # 1. Health & initial empty state
        assert client.get("/api/health").json()["ok"] is True
        st = client.get("/api/state").json()
        assert st["profile"] is None
        assert st["jobs"] == []

        # 2. Load Demo Mode -> verified profile + sample jobs + matches
        demo_res = client.post("/api/demo/load").json()
        assert demo_res["success"] is True
        demo_state = demo_res["state"]
        assert demo_state["demo_mode"] is True
        assert demo_state["profile"]["is_verified"] is True
        assert len(demo_state["jobs"]) >= 1
        job_id = demo_state["jobs"][0]["job_id"]

        # 3. Generate offline demo documents
        gen = client.post("/api/documents/generate", json={"job_id": job_id, "use_demo_mock": True}).json()
        assert gen["success"] is True
        assert gen["record"] is not None
        assert gen["validation"]["is_valid"] is False

        # 4. Download generated DOCX
        dl = client.get(f"/api/documents/download?job_id={job_id}&doc_type=resume")
        assert dl.status_code == 200
        assert len(dl.content) > 100

        # 5. Approve exact version
        appr = client.post(
            "/api/documents/approve",
            json={"job_id": job_id, "decision": "APPROVED", "reviewer_notes": "Looks clean"},
        ).json()
        assert appr["success"] is True
        assert appr["validation"]["is_valid"] is True

        # 6. Submit without confirmation must fail (400), with confirmation succeeds
        bad_sub = client.post(
            "/api/applications/submit",
            json={"job_id": job_id, "channel": "manual_handoff", "confirmed": False},
        )
        assert bad_sub.status_code == 400

        ok_sub = client.post(
            "/api/applications/submit",
            json={"job_id": job_id, "channel": "manual_handoff", "confirmed": True},
        ).json()
        assert ok_sub["success"] is True
        assert len(ok_sub["applications"]) == 1
        app_id = ok_sub["applications"][0]["application_id"]

        # 7. Update tracked application status
        upd = client.post(
            f"/api/applications/{app_id}/status",
            json={"status": "SUBMITTED", "note": "Applied via portal"},
        ).json()
        assert upd["success"] is True
        assert upd["applications"][0]["status"] == "SUBMITTED"

        # 8. Session cleanup (called on tab close) wipes everything cleanly
        cleaned = client.post("/api/session/cleanup").json()
        assert cleaned["cleaned"] is True
        assert cleaned["profile"] is None
        assert cleaned["jobs"] == []
        assert cleaned["applications"] == []


def test_gemini_503_retries_fallback_model_and_api_local_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("services.gemini_service.time.sleep", lambda _sec: None)

    calls: list[str] = []

    class _FallbackModelsAPI:
        def generate_content(self, model: str, contents: str, config):
            calls.append(model)
            if model == "gemini-2.5-flash":
                raise RuntimeError("503 UNAVAILABLE: high demand")
            return SimpleNamespace(text="OK", parsed=None)

    s = Settings(
        project_root=tmp_path,
        gemini_api_key="AIzaSyMockKey1234567890123456",
        gemini_model="gemini-2.5-flash",
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )
    svc = GeminiService(settings=s, client=SimpleNamespace(models=_FallbackModelsAPI()))
    assert svc.generate_text("Say OK") == "OK"
    assert calls == ["gemini-2.5-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite"]

    # Now test API graceful local fallback when all Gemini models return 503
    class _Always503ResumeAnalyzer:
        def __init__(self, settings=None) -> None:
            pass

        def analyze_resume_bytes(self, **kwargs):
            from agents.resume_analyzer import ResumeAnalysisResult
            from services.resume_parser import parse_resume_bytes

            parsed = parse_resume_bytes(kwargs["file_bytes"], kwargs["filename"])
            return ResumeAnalysisResult(
                success=False,
                parse_result=parsed,
                error_type="service_unavailable",
                error_message="503 UNAVAILABLE",
            )

    class _Always503DocGen:
        def __init__(self, settings=None) -> None:
            pass

        def generate_documents(self, candidate, job):
            from agents.document_generator import DocumentGenerationResult

            return DocumentGenerationResult(
                success=False,
                error_type="service_unavailable",
                error_message="503 UNAVAILABLE",
            )

    monkeypatch.setattr("api_server.ResumeAnalyzerAgent", _Always503ResumeAnalyzer)
    monkeypatch.setattr("api_server.DocumentGenerationAgent", _Always503DocGen)

    # Create valid in-memory DOCX resume
    doc = docx.Document()
    doc.add_paragraph("Priya Sharma")
    doc.add_paragraph("priya.sharma@example.com | +91 9876543210")
    doc.add_paragraph("Skills: Python, FastAPI, SQL, Docker, React")
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)

    app = create_app(settings=s, clean_on_startup=False)
    with TestClient(app) as client:
        up = client.post(
            "/api/resume/upload",
            files={"file": ("priya.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"target_role": "Backend Engineer", "preferred_location": "India"},
        ).json()
        assert up["success"] is True
        assert up["fallback_used"] is True
        assert up["profile"]["full_name"] == "Priya Sharma"
        assert "Python" in up["profile"]["technical_skills"]

        conf = client.post("/api/profile/confirm", json={"target_role": "Backend Engineer"}).json()
        assert conf["success"] is True

        manual = client.post(
            "/api/jobs/manual",
            json={
                "title": "Junior Python Developer",
                "company": "FinTech India",
                "location": "Bengaluru, India",
                "job_url": "https://example.com/jobs/1",
                "description": "Build FastAPI and SQL services with Python.",
                "fetch_from_url": False,
            },
        ).json()
        assert manual["success"] is True
        jid = manual["added_job"]["job_id"]

        gen = client.post("/api/documents/generate", json={"job_id": jid}).json()
        assert gen["success"] is True
        assert gen["fallback_used"] is True
        assert gen["record"] is not None
        assert gen["record"]["resume_draft"]["prioritized_skills"][0] in {"Python", "FastAPI", "SQL"}

