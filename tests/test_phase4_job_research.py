"""Phase 4 tests for job source adapters, JobResearchAgent, deduplication, and Discover Jobs UI."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
from streamlit.testing.v1 import AppTest

from agents.job_research import (
    JobResearchAgent,
    JobSearchQuery,
    build_query_from_candidate,
    deduplicate_jobs,
    load_discovered_jobs,
    save_discovered_jobs,
)
from config.settings import Settings, configure_logging
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting, JobSource
from services.job_sources import (
    ArbeitnowJobSource,
    GreenhouseJobSource,
    ManualJobSource,
    SampleJobSource,
)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=tmp_path,
        gemini_api_key="",
        gemini_model="",
        greenhouse_board_tokens=[],
        arbeitnow_enabled=True,
        database_path=tmp_path / "data" / "browserpilot.db",
        resumes_dir=tmp_path / "storage" / "resumes",
        generated_documents_dir=tmp_path / "storage" / "generated_documents",
        logs_dir=tmp_path / "logs",
    )


def test_greenhouse_successful_response_and_normalization() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/boards/acme-tech/jobs"
        assert request.url.params.get("content") == "true"
        return httpx.Response(
            200,
            json={
                "name": "Acme Tech",
                "jobs": [
                    {
                        "id": 9001,
                        "title": "Backend Python Engineer",
                        "location": {"name": "Remote - US"},
                        "absolute_url": "https://boards.greenhouse.io/acme-tech/jobs/9001?utm_source=gh",
                        "content": "&lt;p&gt;Build APIs with Python, FastAPI, PostgreSQL, and Docker. 3+ years experience.&lt;/p&gt;",
                    }
                ],
            },
        )

    source = GreenhouseJobSource(client=_mock_client(handler))
    result = source.fetch_board("acme-tech", keywords="python")

    assert result.success is True
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.job_id == "greenhouse:acme-tech:9001"
    assert job.company == "Acme Tech"
    assert job.location == "Remote - US"
    assert job.source == JobSource.GREENHOUSE
    assert job.is_sample is False
    assert "FastAPI" in job.required_skills
    assert job.experience_requirement is not None
    assert job.job_url == "https://boards.greenhouse.io/acme-tech/jobs/9001"


def test_greenhouse_invalid_board_token_and_404_handled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "Not found"})

    source = GreenhouseJobSource(client=_mock_client(handler))

    bad_format = source.fetch_board("bad token!")
    assert bad_format.success is False
    assert "Invalid Greenhouse board token" in (bad_format.error_message or "")

    not_found = source.fetch_board("nonexistent-co")
    assert not_found.success is False
    assert "404" in (not_found.error_message or "")


def test_arbeitnow_successful_response_and_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "python-dev-1",
                            "company_name": "EuroCloud GmbH",
                            "title": "Python Backend Developer",
                            "description": "<p>Work with Python, SQL, and Docker.</p>",
                            "remote": True,
                            "url": "https://www.arbeitnow.com/jobs/companies/eurocloud/python-dev-1",
                            "tags": ["Python", "Backend"],
                            "location": "Berlin",
                            "created_at": 1735689600,
                        }
                    ],
                    "links": {"next": "https://www.arbeitnow.com/api/job-board-api?page=2"},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "data-eng-2",
                        "company_name": "NordicData",
                        "title": "Data Engineer",
                        "description": "<p>SQL and Python ETL pipelines.</p>",
                        "remote": False,
                        "url": "https://www.arbeitnow.com/jobs/companies/nordicdata/data-eng-2",
                        "tags": ["SQL", "Pandas"],
                        "location": "Munich",
                        "created_at": 1735776000,
                    }
                ],
                "links": {"next": None},
            },
        )

    source = ArbeitnowJobSource(client=_mock_client(handler))
    result = source.fetch_jobs(max_pages=3)

    assert result.success is True
    assert len(result.jobs) == 2
    assert result.jobs[0].location == "Berlin (Remote)"
    assert result.jobs[1].job_id == "arbeitnow:data-eng-2"
    assert result.attribution_note is not None
    assert "arbeitnow.com" in result.attribution_note.lower()


def test_provider_timeout_and_failure_isolation(tmp_path: Path) -> None:
    def gh_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out")

    def arbeitnow_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "surviving-job",
                        "company_name": "Resilient Corp",
                        "title": "Python Engineer",
                        "description": "<p>Python and REST APIs.</p>",
                        "remote": True,
                        "url": "https://www.arbeitnow.com/jobs/surviving-job",
                        "tags": ["Python"],
                        "location": "Remote",
                    }
                ],
                "links": {"next": None},
            },
        )

    agent = JobResearchAgent(
        settings=_test_settings(tmp_path),
        greenhouse_source=GreenhouseJobSource(client=_mock_client(gh_timeout)),
        arbeitnow_source=ArbeitnowJobSource(client=_mock_client(arbeitnow_ok)),
    )
    result = agent.discover_jobs(
        JobSearchQuery(
            sources=[JobSource.GREENHOUSE, JobSource.ARBEITNOW],
            greenhouse_tokens=["slow-board"],
        )
    )

    assert len(result.jobs) == 1
    assert result.jobs[0].title == "Python Engineer"
    assert len(result.source_statuses) == 2
    gh_status = next(s for s in result.source_statuses if s.source == JobSource.GREENHOUSE)
    ab_status = next(s for s in result.source_statuses if s.source == JobSource.ARBEITNOW)
    assert gh_status.success is False
    assert "timed out" in (gh_status.error_message or "").lower()
    assert ab_status.success is True
    assert ab_status.fetched_count == 1


def test_deduplication_ids_urls_fingerprints_and_uncertain_non_merge() -> None:
    j1 = JobPosting(
        job_id="greenhouse:acme:1",
        title="Backend Engineer",
        company="Acme Corp",
        location="Remote",
        description="Short desc",
        required_skills=["Python"],
        job_url="https://example.com/jobs/1?utm_source=board",
        source=JobSource.GREENHOUSE,
    )
    # Duplicate by canonical URL (trailing slash & tracking stripped)
    j2 = JobPosting(
        job_id="arbeitnow:acme-1",
        title="Backend Engineer",
        company="Acme Corp",
        location="Remote",
        description="Much longer and richer job description for Backend Engineer.",
        required_skills=["Python", "Docker"],
        job_url="https://example.com/jobs/1/",
        source=JobSource.ARBEITNOW,
    )
    # Duplicate by normalized (company, title, location) fingerprint without URL
    j3 = JobPosting(
        job_id="manual:xyz",
        title="Backend Engineer!",
        company="acme corp",
        location="Remote",
        description="Duplicate via manual paste",
        required_skills=["SQL"],
        job_url=None,
        source=JobSource.MANUAL,
    )
    # Uncertain match: same title, missing company & location -> MUST NOT merge
    j4 = JobPosting(
        job_id="manual:other",
        title="Backend Engineer",
        company=None,
        location=None,
        description="Different unknown employer role",
        source=JobSource.MANUAL,
    )
    # Sample job with same title/company/location -> MUST NOT merge with real job
    j5 = JobPosting(
        job_id="sample:1",
        title="Backend Engineer",
        company="Acme Corp",
        location="Remote",
        description="Sample fixture",
        source=JobSource.SAMPLE,
        is_sample=True,
    )

    deduped, removed = deduplicate_jobs([j1, j2, j3, j4, j5])
    assert removed == 2
    assert len(deduped) == 3
    assert deduped[0].source == JobSource.GREENHOUSE
    assert "Docker" in deduped[0].required_skills
    assert "SQL" in deduped[0].required_skills
    assert "richer job description" in deduped[0].description
    assert any(j.job_id == "manual:other" for j in deduped)
    assert any(j.is_sample for j in deduped)


def test_missing_optional_fields_and_invalid_job_urls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "minimal-role",
                        "company_name": "",
                        "title": "Software Developer",
                        "description": "",
                        "remote": False,
                        "url": "ftp://invalid.example.com/job/1",
                        "tags": [],
                        "location": "",
                        "created_at": "invalid-ts",
                    }
                ],
                "links": {"next": None},
            },
        )

    source = ArbeitnowJobSource(client=_mock_client(handler))
    result = source.fetch_jobs(max_pages=1)

    assert result.success is True
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.company is None
    assert job.location is None
    assert job.job_url is None
    assert job.description == "Software Developer"
    assert any("Ignored invalid job_url" in w for w in result.warnings)


def test_manual_job_input_paste_url_fetch_and_blocked_fallback() -> None:
    def html_handler(request: httpx.Request) -> httpx.Response:
        if "blocked" in str(request.url):
            return httpx.Response(403, text="Forbidden")
        if "captcha" in str(request.url):
            return httpx.Response(200, text="<html><body>Please verify you are human (CAPTCHA)</body></html>")
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=(
                "<html><head><title>Careers</title></head><body>"
                "<h1>Platform Python Engineer</h1>"
                "<p>We need a Platform Python Engineer experienced with FastAPI, SQL, and Docker for 3+ years.</p>"
                "</body></html>"
            ),
        )

    manual = ManualJobSource(client=_mock_client(html_handler))

    # Pasted text
    pasted = manual.create_manual_job(
        title="QA Engineer",
        description="Write Playwright and pytest automated tests in Python.",
        company="LocalCo",
        location="Chicago, IL",
    )
    assert pasted.success is True
    assert pasted.jobs[0].source == JobSource.MANUAL
    assert "Playwright" in pasted.jobs[0].required_skills

    # Public URL fetch
    fetched = manual.create_manual_job(
        job_url="https://careers.example.com/jobs/platform",
        fetch_from_url=True,
    )
    assert fetched.success is True
    assert fetched.jobs[0].title == "Platform Python Engineer"
    assert "FastAPI" in fetched.jobs[0].required_skills

    # Blocked URL triggers safe manual fallback
    blocked = manual.create_manual_job(
        title="Blocked Role",
        job_url="https://careers.example.com/blocked",
        fetch_from_url=True,
    )
    assert blocked.success is False
    assert blocked.fallback_to_manual is True

    # CAPTCHA page refuses bypass and falls back to manual
    gated = manual.create_manual_job(
        title="Gated Role",
        job_url="https://careers.example.com/captcha",
        fetch_from_url=True,
    )
    assert gated.success is False
    assert gated.fallback_to_manual is True

    # Invalid URL rejected
    bad_url = manual.create_manual_job(
        title="Invalid URL Role",
        description="Valid description text",
        job_url="not-a-url",
    )
    assert bad_url.success is False


def test_sample_job_labelling_and_candidate_context(tmp_path: Path) -> None:
    candidate = CandidateProfile(
        full_name="Alex Rivera",
        target_role="Python",
        preferred_location="Remote",
        technical_skills=["Python", "FastAPI"],
        source_resume_filename="alex.pdf",
        is_verified=True,
    )
    query = build_query_from_candidate(candidate, include_sample_fallback=True, sources=[])
    assert query.keywords == "Python"
    assert query.location == "Remote"

    agent = JobResearchAgent(settings=_test_settings(tmp_path))
    result = agent.discover_jobs(query, candidate=candidate)
    assert len(result.jobs) >= 1
    for job in result.jobs:
        assert job.source == JobSource.SAMPLE
        assert job.is_sample is True
        assert "[SAMPLE]" in job.title


def test_job_research_never_logs_full_descriptions_and_persists_json(tmp_path: Path) -> None:
    secret_desc_marker = "UNIQUE_FULL_DESCRIPTION_BODY_SHOULD_NOT_BE_LOGGED"
    settings = _test_settings(tmp_path)
    logger = configure_logging(settings, log_filename="jobs_privacy.log", force_reconfigure=True)
    logger.setLevel(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "privacy-check-1",
                        "company_name": "PrivacyCorp",
                        "title": "Python Developer",
                        "description": f"<p>{secret_desc_marker}</p>",
                        "remote": True,
                        "url": "https://www.arbeitnow.com/jobs/privacy-check-1",
                    }
                ],
                "links": {"next": None},
            },
        )

    agent = JobResearchAgent(
        settings=settings,
        arbeitnow_source=ArbeitnowJobSource(client=_mock_client(handler)),
    )
    result = agent.discover_jobs(JobSearchQuery(sources=[JobSource.ARBEITNOW]))
    assert len(result.jobs) == 1

    saved_path = save_discovered_jobs(result.jobs, settings=settings)
    assert saved_path.is_file()
    reloaded = load_discovered_jobs(settings=settings)
    assert len(reloaded) == 1
    assert reloaded[0].job_id == "arbeitnow:privacy-check-1"

    for h in logger.handlers:
        h.flush()
    log_text = (tmp_path / "logs" / "jobs_privacy.log").read_text(encoding="utf-8")
    assert secret_desc_marker not in log_text

    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def test_streamlit_job_discovery_flow(tmp_path: Path, monkeypatch) -> None:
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

    candidate = CandidateProfile(
        full_name="Samira Patel",
        target_role="Python",
        preferred_location="Remote",
        technical_skills=["Python", "SQL"],
        source_resume_filename="samira.pdf",
        is_verified=True,
    )

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = candidate
    app_test.session_state["discovered_jobs"] = []
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Discover Jobs").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Discover Jobs"

    # Switch multiselect to Sample Data (Demo Only) and run search
    app_test.multiselect[0].set_value(["Sample Data (Demo Only)"])
    search_buttons = [b for b in app_test.button if b.label == "Search Jobs"]
    assert search_buttons
    search_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    discovered = app_test.session_state["discovered_jobs"]
    assert len(discovered) >= 1
    assert all(j.is_sample is True for j in discovered)
    assert (tmp_path / "discovered_jobs" / "jobs.json").is_file()


def test_required_vs_preferred_extraction_category_tag_filtering_and_tech_role_guard() -> None:
    from services.job_sources import extract_deterministic_requirements, matches_search_filters

    desc = (
        "Build scalable AI services with Python, FastAPI, and PostgreSQL.\n"
        "Requires 3+ years of experience and a Bachelor's degree in Computer Science.\n\n"
        "Nice to Have:\n"
        "- Kubernetes and Rust experience\n"
    )
    reqs = extract_deterministic_requirements(desc, seed_skills=["Remote", "Marketing", "Python"])
    assert "Remote" not in reqs.required_skills
    assert "Marketing" not in reqs.required_skills
    assert "Python" in reqs.required_skills
    assert "FastAPI" in reqs.required_skills
    assert "Kubernetes" in reqs.preferred_skills
    assert "Kubernetes" not in reqs.required_skills
    assert reqs.min_years_experience == 3.0
    assert reqs.education_requirement == "Bachelor's"

    sales_ai_job = JobPosting(
        job_id="gh:test:1",
        title="Account Executive, AI Native",
        description="Sell AI products to enterprise accounts.",
        source=JobSource.GREENHOUSE,
    )
    eng_ai_job = JobPosting(
        job_id="gh:test:2",
        title="Applied AI Engineer",
        description="Build LLM agents with Python.",
        source=JobSource.GREENHOUSE,
    )
    assert matches_search_filters(sales_ai_job, keywords="AI Engineer ,ML engineer") is False
    assert matches_search_filters(eng_ai_job, keywords="AI Engineer ,ML engineer") is True
