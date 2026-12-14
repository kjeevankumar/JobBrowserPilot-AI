"""Phase 14 tests: multi-source adapters (Lever, Remotive, Jobicy, Himalayas), India location matching, and fresher filtering."""

from __future__ import annotations

from pathlib import Path

import httpx

from agents.job_research import JobResearchAgent, JobSearchQuery
from config.settings import Settings
from schemas.job import JobPosting, JobSource
from services.job_sources import (
    HimalayasJobSource,
    JobicyJobSource,
    LeverJobSource,
    RemotiveJobSource,
    location_matches_filter,
    matches_search_filters,
)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _settings(tmp_path: Path) -> Settings:
    return Settings(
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


def test_india_location_expansion_and_indiana_exclusion() -> None:
    assert location_matches_filter("India", "Bengaluru, Karnataka") is True
    assert location_matches_filter("India", "Bangalore, India") is True
    assert location_matches_filter("India", "Hyderabad, Telangana") is True
    assert location_matches_filter("India", "Gurugram") is True
    assert location_matches_filter("India", "Worldwide (Remote)") is True
    assert location_matches_filter("India", "APAC") is True

    # Must NOT falsely match "Indiana" or US/Europe-locked remote jobs
    assert location_matches_filter("India", "Indianapolis, Indiana") is False
    assert location_matches_filter("India", "Atlanta, Georgia; Indiana; Austin, Texas") is False
    assert location_matches_filter("India", "Worldwide (US Only)") is False
    assert location_matches_filter("India", "Remote - Europe Only") is False
    assert location_matches_filter("Bengaluru", "Bangalore, Karnataka") is True


def test_fresher_experience_filtering_blocks_senior_and_high_years() -> None:
    fresher_intern = JobPosting(
        job_id="lever:paytm:1",
        title="Software Engineer Intern",
        company="Paytm",
        location="Noida, India",
        description="Work with Python, FastAPI, and SQL. Great for freshers and final-year students.",
        source=JobSource.LEVER,
    )
    fresher_sde1 = JobPosting(
        job_id="lever:meesho:2",
        title="Software Development Engineer - I",
        company="Meesho",
        location="Bangalore, Karnataka",
        description="0-2 years experience in Python and REST APIs.",
        source=JobSource.LEVER,
    )
    senior_title = JobPosting(
        job_id="gh:zscaler:3",
        title="Software Engineer 3",
        company="Zscaler",
        location="Bengaluru, India",
        description="Build Python cloud security pipelines.",
        source=JobSource.GREENHOUSE,
    )
    high_exp_desc = JobPosting(
        job_id="gh:stripe:4",
        title="Software Engineer",
        company="Stripe",
        location="Bengaluru, India",
        description="Requires 5+ years of backend engineering experience in Python.",
        source=JobSource.GREENHOUSE,
    )
    range_2_to_12 = JobPosting(
        job_id="lever:paytm:5",
        title="Software Engineer",
        company="Paytm",
        location="Noida, India",
        description="Looking for 2 to 12 years of experience in backend Python systems.",
        source=JobSource.LEVER,
    )
    deep_8_plus = JobPosting(
        job_id="gh:stripe:6",
        title="Software Engineer, Core Technology",
        company="Stripe",
        location="Bengaluru, India",
        description=("About us. " * 300) + "\nRequirements: 8+ years of experience with distributed systems.",
        source=JobSource.GREENHOUSE,
    )
    six_plus_words = JobPosting(
        job_id="gh:mongodb:7",
        title="Technical Services Engineer",
        company="MongoDB",
        location="Bengaluru, India",
        description="6 plus years of software engineering experience.",
        source=JobSource.GREENHOUSE,
    )
    salary_per_year_ok = JobPosting(
        job_id="jobicy:8",
        title="Software Engineer (Junior)",
        company="Canonical",
        location="APAC",
        description="Junior Python role. Learning stipend of $2,000 per year included.",
        source=JobSource.JOBICY,
    )

    assert matches_search_filters(
        fresher_intern,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is True
    assert matches_search_filters(
        fresher_sde1,
        keywords="software",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is True
    assert matches_search_filters(
        senior_title,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is False
    assert matches_search_filters(
        high_exp_desc,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is False
    assert matches_search_filters(
        range_2_to_12,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is False
    assert matches_search_filters(
        deep_8_plus,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is False
    assert matches_search_filters(
        six_plus_words,
        keywords="engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is False
    assert matches_search_filters(
        salary_per_year_ok,
        keywords="software engineer",
        location="India",
        experience_level="Fresher / Entry-Level (0-2 yrs)",
    ) is True


def test_lever_remotive_jobicy_himalayas_adapters_and_orchestration(tmp_path: Path) -> None:
    def lever_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": "lev-101",
                    "text": "Junior Python Developer",
                    "categories": {"location": "Bangalore, Karnataka", "commitment": "Full Time"},
                    "workplaceType": "onsite",
                    "descriptionPlain": "Build Python and FastAPI microservices. 0-1 years experience.",
                    "hostedUrl": "https://jobs.lever.co/meesho/lev-101",
                    "createdAt": 1735689600000,
                },
                {
                    "id": "lev-102",
                    "text": "Senior Staff Architect",
                    "categories": {"location": "Bangalore, Karnataka"},
                    "descriptionPlain": "8+ years experience required.",
                    "hostedUrl": "https://jobs.lever.co/meesho/lev-102",
                },
            ],
        )

    def remotive_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 201,
                        "title": "Python Backend Developer",
                        "company_name": "GlobalSoft",
                        "candidate_required_location": "Worldwide",
                        "tags": ["Python", "Docker"],
                        "description": "<p>Junior-friendly Python and Docker API role.</p>",
                        "url": "https://remotive.com/remote-jobs/software-dev/python-201",
                    }
                ]
            },
        )

    def jobicy_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("geo") == "india"
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 301,
                        "jobTitle": "Associate Python Engineer",
                        "companyName": "CloudIndia",
                        "jobGeo": "India",
                        "jobLevel": "Junior",
                        "jobDescription": "<p>Python, SQL, and REST API development.</p>",
                        "url": "https://jobicy.com/jobs/301-associate-python",
                    }
                ]
            },
        )

    def himalayas_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "guid": "https://himalayas.app/companies/acme/jobs/python-intern",
                        "title": "Python Engineering Intern",
                        "companyName": "RemoteLabs",
                        "locationRestrictions": [],
                        "seniority": ["Internship", "Entry-level"],
                        "description": "<p>Learn Python and FastAPI in a distributed team.</p>",
                        "applicationLink": "https://himalayas.app/companies/acme/jobs/python-intern",
                    }
                ]
            },
        )

    agent = JobResearchAgent(
        settings=_settings(tmp_path),
        lever_source=LeverJobSource(client=_mock_client(lever_handler)),
        remotive_source=RemotiveJobSource(client=_mock_client(remotive_handler)),
        jobicy_source=JobicyJobSource(client=_mock_client(jobicy_handler)),
        himalayas_source=HimalayasJobSource(client=_mock_client(himalayas_handler)),
    )

    result = agent.discover_jobs(
        JobSearchQuery(
            keywords="python",
            location="India",
            experience_level="Fresher / Entry-Level (0-2 yrs)",
            sources=[JobSource.LEVER, JobSource.REMOTIVE, JobSource.JOBICY, JobSource.HIMALAYAS],
            lever_tokens=["meesho"],
            apply_candidate_defaults=False,
        )
    )

    assert len(result.jobs) == 4
    sources_found = {j.source for j in result.jobs}
    assert sources_found == {
        JobSource.LEVER,
        JobSource.REMOTIVE,
        JobSource.JOBICY,
        JobSource.HIMALAYAS,
    }
    assert all("Senior Staff Architect" not in j.title for j in result.jobs)
