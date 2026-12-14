"""Isolated demo workspace management, fictional demo fixtures, and offline demo document fallback."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agents.document_generator import DocumentGenerationAgent, DocumentGenerationResult
from agents.job_matcher import JobMatchingAgent, save_match_results
from agents.job_research import save_discovered_jobs
from agents.resume_analyzer import save_confirmed_profile
from config.settings import Settings, ensure_contained_path, load_settings
from orchestrator.workflow import WorkflowOrchestrator
from schemas.candidate import CandidateProfile, EducationItem, ExperienceItem, ProjectItem
from schemas.job import JobPosting
from schemas.workflow import WorkflowStage, WorkflowState
from services.application_tracker import ApplicationTracker
from services.gemini_service import GeminiService
from services.job_sources import SampleJobSource


def get_demo_root(base_settings: Settings | None = None) -> Path:
    active = base_settings or load_settings()
    resolved = active.project_root.resolve()
    if resolved.name == "demo" and resolved.parent.name == "data":
        return resolved
    return (resolved / "data" / "demo").resolve()


def get_demo_settings(base_settings: Settings | None = None) -> Settings:
    """Return an isolated Settings instance rooted under `data/demo/`."""
    active = base_settings or load_settings()
    demo_root = get_demo_root(active)
    demo_settings = Settings(
        project_root=demo_root,
        gemini_api_key=active.gemini_api_key,
        gemini_model=active.gemini_model,
        greenhouse_board_tokens=[],
        arbeitnow_enabled=False,
        log_level=active.log_level,
        database_path=demo_root / "browserpilot_demo.db",
        resumes_dir=demo_root / "resumes",
        generated_documents_dir=demo_root / "generated_docx",
        logs_dir=active.logs_dir,
        request_timeout_seconds=active.request_timeout_seconds,
    )
    demo_settings.ensure_directories()
    return demo_settings


def build_demo_candidate_profile() -> CandidateProfile:
    """Create a clearly labelled fictional candidate profile for demonstration."""
    return CandidateProfile(
        candidate_id="demo-cand-001",
        full_name="Jordan Avery (DEMO)",
        email="jordan.avery.demo@example.invalid",
        phone="+1-555-019-9999",
        location="Austin, TX",
        target_role="Backend Python Engineer",
        preferred_location="Remote",
        experience_years=2.0,
        skills=[
            "Python",
            "FastAPI",
            "PostgreSQL",
            "Docker",
            "Pytest",
            "Git",
            "REST API",
            "Technical Writing",
        ],
        technical_skills=[
            "Python",
            "FastAPI",
            "PostgreSQL",
            "Docker",
            "Pytest",
            "Git",
            "REST API",
        ],
        soft_skills=["Technical Writing"],
        education=[
            EducationItem(
                institution="Metro Demo University",
                degree="B.S.",
                field_of_study="Computer Science",
                start_date="2019",
                end_date="2023",
            )
        ],
        experience=[
            ExperienceItem(
                company="ExampleSoft Demo Corp",
                title="Junior Backend Engineer",
                location="Austin, TX",
                start_date="Jun 2023",
                end_date="Jun 2025",
                is_current=False,
                responsibilities=[
                    "Built Python and FastAPI REST endpoints backed by PostgreSQL.",
                    "Maintained pytest regression suites and Docker local environments.",
                ],
            )
        ],
        projects=[
            ProjectItem(
                name="Demo Task Queue Monitor",
                description="Built a lightweight job status dashboard in Python and SQLite.",
                technologies=["Python", "SQLite", "Pytest"],
            )
        ],
        certifications=["Demo Cloud Foundations Certificate"],
        achievements=["Fictional Capstone Award (Demo Data)"],
        source_resume_filename="demo_fictional_resume.pdf",
        extraction_warnings=["DEMO PROFILE: Fictional candidate fixture for demonstration only."],
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
    )


class _DemoMockModelsAPI:
    """Deterministic offline mock for Gemini document generation in Demo Mode."""

    def __init__(self, candidate: CandidateProfile, job: JobPosting) -> None:
        self._candidate = candidate
        self._job = job

    def get(self, model: str):
        return SimpleNamespace(name=model or "demo-mock-offline")

    def generate_content(self, model: str, contents: str, config):
        company_name = self._job.company or "the hiring team"
        exp_list = [
            {
                "company": e.company,
                "title": e.title,
                "bullets": list(e.responsibilities),
            }
            for e in self._candidate.experience
        ]
        proj_list = [
            {
                "name": p.name,
                "description": p.description,
            }
            for p in self._candidate.projects
        ]
        payload = {
            "tailored_summary": (
                f"[DEMO MOCK DRAFT] Backend Python Engineer with "
                f"{self._candidate.experience_years or 0:g} years of experience at "
                f"{self._candidate.experience[0].company if self._candidate.experience else 'prior projects'} "
                f"working with Python, FastAPI, PostgreSQL, Docker, and pytest."
            ),
            "prioritized_skills": list(self._candidate.technical_skills),
            "tailored_experience": exp_list,
            "tailored_projects": proj_list,
            "cover_letter_subject": f"[DEMO] Application for {self._job.title} at {company_name}",
            "cover_letter_paragraphs": [
                f"Dear {company_name} Hiring Team,",
                (
                    f"I am writing to express my interest in the {self._job.title} position at {company_name}. "
                    f"During my role as Junior Backend Engineer at ExampleSoft Demo Corp, I built Python and "
                    f"FastAPI REST endpoints backed by PostgreSQL and maintained pytest and Docker workflows."
                ),
                (
                    "In addition, my Demo Task Queue Monitor project demonstrates practical Python and SQLite "
                    "engineering directly aligned with your listed technical requirements."
                ),
                f"Thank you for your time and consideration.\nSincerely,\n{self._candidate.full_name}",
            ],
            "suggested_wording_notes": [
                "[DEMO MOCK FALLBACK] Generated deterministically offline without calling live Gemini API.",
                "Prioritized Python, FastAPI, PostgreSQL, Docker, and Pytest to match sample job requirements.",
            ],
            "missing_information_notes": [
                "Sample demonstration document — review carefully before any real-world use."
            ],
        }
        return SimpleNamespace(text=json.dumps(payload), parsed=None)


class _DemoMockClient:
    def __init__(self, candidate: CandidateProfile, job: JobPosting) -> None:
        self.models = _DemoMockModelsAPI(candidate, job)


def initialize_demo_workspace(base_settings: Settings | None = None) -> dict[str, object]:
    """Populate `data/demo/` with reproducible fictional candidate, sample jobs, matches, and workflow."""
    demo_settings = get_demo_settings(base_settings)
    candidate = build_demo_candidate_profile()
    save_confirmed_profile(candidate, settings=demo_settings)

    sample_res = SampleJobSource().fetch_sample_jobs()
    sample_jobs = sample_res.jobs
    save_discovered_jobs(sample_jobs, settings=demo_settings)

    matcher = JobMatchingAgent()
    batch = matcher.rank_and_filter(candidate, sample_jobs)
    matches_path = save_match_results(batch, settings=demo_settings)

    tracker = ApplicationTracker(settings=demo_settings)
    tracker.upsert_candidate(candidate)

    orchestrator = WorkflowOrchestrator(settings=demo_settings, application_tracker=tracker)
    wf = orchestrator.initialize_workflow(candidate)
    wf = orchestrator.transition_stage(wf, WorkflowStage.REVIEW_CANDIDATE)
    wf = orchestrator.transition_stage(wf, WorkflowStage.RESEARCH_JOBS)
    wf = orchestrator.transition_stage(wf, WorkflowStage.MATCH_JOBS)
    wf = orchestrator.transition_stage(
        wf,
        WorkflowStage.AWAIT_JOB_SELECTION,
        progress_message="Demo workspace ready — select a [SAMPLE] job to generate & review documents",
    )
    wf = wf.model_copy(
        update={
            "discovered_job_ids": [j.job_id for j in sample_jobs],
            "matching_results_path": str(matches_path),
            "matched_count": len(batch.sample_matches),
            "selected_job_id": sample_jobs[0].job_id if sample_jobs else None,
            "source_warnings": [
                "DEMO MODE: All candidate, job, and workflow records are isolated fictional fixtures."
            ],
        }
    )
    from orchestrator.workflow import save_workflow_state

    save_workflow_state(wf, settings=demo_settings)
    tracker.upsert_workflow(wf)

    return {
        "demo_settings": demo_settings,
        "candidate": candidate,
        "jobs": sample_jobs,
        "matches": batch,
        "workflow": wf,
    }


def generate_demo_documents(
    candidate: CandidateProfile,
    job: JobPosting,
    base_settings: Settings | None = None,
) -> DocumentGenerationResult:
    """Generate deterministic offline demo documents clearly labelled as mock-generated."""
    demo_settings = get_demo_settings(base_settings)
    mock_settings = Settings(
        project_root=demo_settings.project_root,
        gemini_api_key="DEMO-OFFLINE-MOCK-NO-LIVE-CALL",
        gemini_model="demo-offline-mock",
        greenhouse_board_tokens=[],
        arbeitnow_enabled=False,
        log_level=demo_settings.log_level,
        database_path=demo_settings.database_path,
        resumes_dir=demo_settings.resumes_dir,
        generated_documents_dir=demo_settings.generated_documents_dir,
        logs_dir=demo_settings.logs_dir,
        request_timeout_seconds=demo_settings.request_timeout_seconds,
    )
    gemini = GeminiService(settings=mock_settings, client=_DemoMockClient(candidate, job))
    agent = DocumentGenerationAgent(gemini_service=gemini, settings=mock_settings)
    return agent.generate_documents(candidate, job)


def reset_demo_workspace(base_settings: Settings | None = None) -> bool:
    """Delete ONLY the isolated `data/demo/` directory without touching real user data."""
    active = base_settings or load_settings()
    demo_root = get_demo_root(active)
    data_root = demo_root.parent.resolve()
    if demo_root.name != "demo" or data_root.name != "data":
        raise ValueError(f"Refusing to reset unexpected demo directory '{demo_root}'.")
    ensure_contained_path(data_root, demo_root)
    if demo_root.exists():
        shutil.rmtree(demo_root)
        return True
    return False
