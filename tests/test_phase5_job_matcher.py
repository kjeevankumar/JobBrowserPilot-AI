"""Phase 5 tests for JobMatchingAgent, deterministic scoring, aliases, RapidFuzz, ranking, and UI."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from agents.job_matcher import (
    SCORING_VERSION,
    JobMatchingAgent,
    MatchFilter,
    load_match_results,
    normalize_skill,
    save_match_results,
    score_education,
    score_experience,
    score_location,
    score_role_relevance,
    score_skills,
)
from schemas.candidate import CandidateProfile, EducationItem, ExperienceItem, ProjectItem
from schemas.job import JobPosting, JobRequirements, JobSource


def _candidate(
    *,
    cid: str = "cand-1",
    skills: list[str] | None = None,
    technical_skills: list[str] | None = None,
    soft_skills: list[str] | None = None,
    target_role: str | None = "Backend Python Engineer",
    preferred_location: str | None = "Austin, TX",
    experience_years: float | None = 3.0,
    experience: list[ExperienceItem] | None = None,
    education: list[EducationItem] | None = None,
    projects: list[ProjectItem] | None = None,
    is_verified: bool = True,
) -> CandidateProfile:
    return CandidateProfile(
        candidate_id=cid,
        full_name="Alex Rivera",
        target_role=target_role,
        preferred_location=preferred_location,
        experience_years=experience_years,
        skills=skills or [],
        technical_skills=technical_skills or [],
        soft_skills=soft_skills or [],
        experience=experience if experience is not None else [],
        education=(
            education
            if education is not None
            else [EducationItem(institution="State University", degree="B.S.", field_of_study="CS")]
        ),
        projects=projects if projects is not None else [],
        source_resume_filename="alex.pdf",
        is_verified=is_verified,
    )


def _job(
    *,
    jid: str = "job-1",
    title: str = "Backend Python Engineer",
    company: str | None = "CloudCo",
    location: str | None = "Austin, TX",
    description: str = "Build backend APIs with Python and FastAPI.",
    required_skills: list[str] | None = None,
    preferred_skills: list[str] | None = None,
    experience_requirement: str | None = "2+ years",
    min_years: float | None = None,
    education_req: str | None = None,
    job_url: str | None = "https://example.com/jobs/1",
    source: JobSource = JobSource.GREENHOUSE,
    is_sample: bool = False,
) -> JobPosting:
    reqs = JobRequirements(
        required_skills=required_skills or [],
        preferred_skills=preferred_skills or [],
        experience_requirement=experience_requirement,
        min_years_experience=min_years,
        education_requirement=education_req,
    )
    return JobPosting(
        job_id=jid,
        title=title,
        company=company,
        location=location,
        description=description,
        required_skills=required_skills or [],
        preferred_skills=preferred_skills or [],
        experience_requirement=experience_requirement,
        requirements=reqs,
        job_url=job_url,
        source=source,
        is_sample=is_sample,
    )


def test_exact_skill_match_and_perfect_score() -> None:
    cand = _candidate(
        technical_skills=["Python", "FastAPI", "PostgreSQL"],
        experience_years=3.0,
        target_role="Backend Python Engineer",
        preferred_location="Austin, TX",
    )
    job = _job(
        title="Backend Python Engineer",
        location="Austin, TX",
        required_skills=["Python", "FastAPI", "PostgreSQL"],
        experience_requirement="2+ years",
    )

    match = JobMatchingAgent().match_job(cand, job)
    assert match.score == 100.0
    assert match.matched_required_skills == ["Python", "FastAPI", "PostgreSQL"]
    assert match.missing_required_skills == []
    assert match.scoring_version == SCORING_VERSION
    assert "not a hiring probability" in match.explanation.lower()


def test_skill_alias_normalization() -> None:
    assert normalize_skill("JS") == "javascript"
    assert normalize_skill("ML") == "machine learning"
    assert normalize_skill("DL") == "deep learning"
    assert normalize_skill("NLP") == "natural language processing"
    assert normalize_skill("GenAI") == "generative ai"

    cand = _candidate(technical_skills=["JS", "ML", "DL", "NLP", "GenAI", "k8s"])
    job = _job(
        required_skills=[
            "JavaScript",
            "Machine Learning",
            "Deep Learning",
            "Natural Language Processing",
            "Generative AI",
            "Kubernetes",
        ]
    )

    details = score_skills(cand, job)
    assert details.dimension.raw_score == 100.0
    assert len(details.matched_required) == 6
    assert details.missing_required == []
    assert details.related_skills == []


def test_fuzzy_matching_boundaries_and_related_skills_separation() -> None:
    # Typo / sibling skill -> placed in related_skills, NOT exact matched_required
    cand = _candidate(technical_skills=["Kubernetess", "MySQL", "Java", "SQL", "React"])
    job = _job(
        required_skills=["Kubernetes", "PostgreSQL", "JavaScript", "NoSQL", "React Native"]
    )

    details = score_skills(cand, job)
    assert details.matched_required == []
    assert any("Kubernetes" in r for r in details.related_skills)
    assert any("PostgreSQL" in r for r in details.related_skills)
    # False positives like Java->JavaScript, SQL->NoSQL, React->React Native must NOT match
    assert not any("JavaScript" in r for r in details.related_skills)
    assert not any("NoSQL" in r for r in details.related_skills)
    assert not any("React Native" in r for r in details.related_skills)
    assert "JavaScript" in details.missing_required
    assert "NoSQL" in details.missing_required
    assert "React Native" in details.missing_required


def test_required_vs_preferred_skill_weighting() -> None:
    cand = _candidate(technical_skills=["Python", "FastAPI"])
    job_missing_pref = _job(required_skills=["Python", "FastAPI"], preferred_skills=["Docker", "AWS"])
    job_missing_req = _job(required_skills=["Docker", "AWS"], preferred_skills=["Python", "FastAPI"])

    d_pref = score_skills(cand, job_missing_pref)
    d_req = score_skills(cand, job_missing_req)

    assert d_pref.matched_required == ["Python", "FastAPI"]
    assert d_pref.missing_preferred == ["Docker", "AWS"]
    assert d_pref.dimension.raw_score == 80.0
    assert d_req.dimension.raw_score == 20.0
    assert d_pref.dimension.raw_score > d_req.dimension.raw_score


def test_experience_compatibility_fresher_and_no_project_fabrication() -> None:
    fresher = _candidate(
        experience_years=None,
        experience=[],
        projects=[ProjectItem(name="Capstone App", description="Built over 6 months")],
    )

    intern_job = _job(title="Software Engineering Intern", experience_requirement="0-1 years")
    fresher_job = _job(title="Junior Backend Developer (Fresher)", experience_requirement="Fresher")
    senior_job = _job(title="Senior Backend Engineer", experience_requirement="5+ years")

    d_intern = score_experience(fresher, intern_job)
    d_fresher = score_experience(fresher, fresher_job)
    d_senior = score_experience(fresher, senior_job)

    assert d_intern.raw_score == 100.0
    assert d_fresher.raw_score == 100.0
    # Projects must NOT be treated as professional years for senior role
    assert d_senior.is_missing_data is True
    assert d_senior.raw_score == 50.0
    assert "projects are not counted" in " ".join(d_senior.warnings).lower()

    experienced = _candidate(experience_years=4.0)
    d_senior_exp = score_experience(experienced, senior_job)
    assert d_senior_exp.raw_score == 75.0


def test_role_relevance_variations_vs_unrelated() -> None:
    cand = _candidate(target_role="Backend Python Engineer")
    similar_job = _job(title="Python Backend Developer")
    family_job = _job(title="Full Stack Software Engineer")
    unrelated_job = _job(title="HR Operations Manager")

    d_sim = score_role_relevance(cand, similar_job)
    d_fam = score_role_relevance(cand, family_job)
    d_unrel = score_role_relevance(cand, unrelated_job)

    assert d_sim.raw_score >= 85.0
    assert 45.0 <= d_fam.raw_score < d_sim.raw_score
    assert d_unrel.raw_score <= 20.0


def test_location_matching_categories() -> None:
    cand_austin = _candidate(preferred_location="Austin, TX")

    assert score_location(cand_austin, _job(location="Austin, TX")).summary == "Exact location"
    assert score_location(cand_austin, _job(location="Austin")).summary == "Same city"
    assert "Remote" in score_location(cand_austin, _job(location="Remote")).summary
    assert score_location(cand_austin, _job(location="Austin, TX (Hybrid)")).summary == "Hybrid (Same city)"
    assert score_location(cand_austin, _job(location="New York, NY (Hybrid)")).summary == "Hybrid (Relocation required)"
    assert score_location(cand_austin, _job(location="Seattle, WA")).summary == "Relocation required"
    assert "Unknown location" in score_location(cand_austin, _job(location=None)).summary


def test_missing_information_and_score_reliability() -> None:
    cand = _candidate(
        technical_skills=["Python"],
        target_role=None,
        preferred_location=None,
        experience_years=None,
        education=[],
        is_verified=False,
    )
    sparse_job = _job(
        title="Software Engineer",
        location=None,
        description="Build software systems. Bachelor's degree preferred.",
        required_skills=[],
        preferred_skills=[],
        experience_requirement=None,
    )

    match = JobMatchingAgent().match_job(cand, sparse_job)
    assert 0.0 <= match.score <= 100.0
    assert match.data_completeness < 0.5
    assert any("not yet been confirmed" in w.lower() for w in match.warnings)
    assert len(match.warnings) >= 4
    assert score_education(cand, sparse_job).is_missing_data is True


def test_invalid_inputs_rejected() -> None:
    agent = JobMatchingAgent()
    valid_cand = _candidate(technical_skills=["Python"])
    valid_job = _job(required_skills=["Python"])

    with pytest.raises(ValueError):
        agent.match_job(None, valid_job)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        agent.match_job(valid_cand, None)  # type: ignore[arg-type]


def test_ranking_equal_scores_filtering_and_sample_separation(tmp_path: Path) -> None:
    cand = _candidate(technical_skills=["Python", "FastAPI", "SQL"])
    j_high = _job(
        jid="real-high",
        title="Backend Python Engineer",
        required_skills=["Python", "FastAPI", "SQL"],
    )
    j_eq_b = _job(
        jid="real-eq-b",
        title="Python Developer",
        company="Beta Corp",
        required_skills=["Python", "Go"],
    )
    j_eq_a = _job(
        jid="real-eq-a",
        title="Python Developer",
        company="Alpha Corp",
        required_skills=["Python", "Go"],
    )
    j_sample = _job(
        jid="sample-1",
        title="[SAMPLE] Backend Python Engineer",
        required_skills=["Python", "FastAPI", "SQL"],
        source=JobSource.SAMPLE,
        is_sample=True,
    )

    agent = JobMatchingAgent()
    batch = agent.rank_and_filter(
        cand,
        [j_eq_b, j_sample, j_eq_a, j_high],
        MatchFilter(min_score=0.0, include_sample=True),
    )

    # Real and sample jobs strictly separated
    assert [r.job.job_id for r in batch.real_matches] == ["real-high", "real-eq-a", "real-eq-b"]
    assert [r.job.job_id for r in batch.sample_matches] == ["sample-1"]
    assert batch.real_matches[0].match.score > batch.real_matches[1].match.score
    assert batch.real_matches[1].match.score == batch.real_matches[2].match.score

    # Threshold filtering works
    filtered = agent.rank_and_filter(cand, [j_eq_b, j_high], MatchFilter(min_score=90.0))
    assert [r.job.job_id for r in filtered.real_matches] == ["real-high"]

    # Local persistence round-trip
    out_file = save_match_results(batch, storage_dir=tmp_path)
    assert out_file.is_file()
    reloaded = load_match_results(storage_dir=tmp_path)
    assert reloaded is not None
    assert len(reloaded.real_matches) == 3
    assert len(reloaded.sample_matches) == 1


def test_streamlit_match_results_flow(tmp_path: Path, monkeypatch) -> None:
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
        "agents.job_matcher.get_matches_storage_dir",
        lambda settings=None: tmp_path / "match_results",
    )

    cand = _candidate(technical_skills=["Python", "FastAPI", "PostgreSQL"])
    real_job = _job(
        jid="real-1",
        title="Backend Python Engineer",
        required_skills=["Python", "FastAPI"],
        source=JobSource.ARBEITNOW,
    )
    sample_job = _job(
        jid="sample-1",
        title="[SAMPLE] Backend Python Engineer",
        required_skills=["Python", "FastAPI"],
        source=JobSource.SAMPLE,
        is_sample=True,
    )

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    app_test = AppTest.from_file(app_path)
    app_test.session_state["confirmed_candidate_profile"] = cand
    app_test.session_state["discovered_jobs"] = [real_job, sample_job]
    app_test.run(timeout=15)

    app_test.sidebar.radio[0].set_value("Match Results").run(timeout=15)
    assert not app_test.exception
    assert app_test.header[0].value == "Match Results"

    run_buttons = [b for b in app_test.button if "Compute" in b.label]
    assert run_buttons
    run_buttons[0].click().run(timeout=15)

    assert not app_test.exception
    batch = app_test.session_state["match_batch_result"]
    assert len(batch.real_matches) == 1
    assert len(batch.sample_matches) == 1
    assert (tmp_path / "match_results" / "matches.json").is_file()


def test_accuracy_fixes_location_education_experience_role_and_qualifiers() -> None:
    # 1. Placeholder location "Location" must not trigger false "Relocation required"
    cand_placeholder = _candidate(
        preferred_location="Location",
        technical_skills=["Machine Learning Fundamentals", "PostgreSQL", "LangGraph"],
        projects=[ProjectItem(name="DocPilot", technologies=["Next.js", "FastAPI"])],
        education=[],
        experience=[
            ExperienceItem(company="1M1B", title="Green Intern", start_date="July 2025", end_date="Dec 2025")
        ],
        experience_years=None,
        target_role="AI Engineer ,ML engineer",
    )
    multi_loc_job = _job(
        title="Applied AI Engineer",
        location="San Francisco, CA; New York, NY",
        description="We will be building agentic systems with Python, SQL, and Next.js.",
        required_skills=["Machine Learning", "Next.js", "SQL"],
        experience_requirement=None,
    )
    loc_dim = score_location(cand_placeholder, multi_loc_job)
    assert loc_dim.is_missing_data is True
    assert loc_dim.raw_score == 60.0

    # 2. Word "be" in description must NOT falsely trigger a B.E. degree requirement
    edu_dim = score_education(cand_placeholder, multi_loc_job)
    assert edu_dim.raw_score == 100.0
    assert edu_dim.is_missing_data is False

    # 3. Qualifiers ("Fundamentals") + project technologies + implied SQL from PostgreSQL
    skill_dim = score_skills(cand_placeholder, multi_loc_job)
    assert "Machine Learning" in skill_dim.matched_required
    assert "Next.js" in skill_dim.matched_required
    assert any("SQL" in r for r in skill_dim.related_skills)

    # 4. Month-aware internship duration (> 0 years)
    intern_job = _job(title="AI Engineer Internship", experience_requirement="0-1 years")
    assert score_experience(cand_placeholder, intern_job).raw_score == 100.0

    # 5. Multi-location city match
    cand_ny = _candidate(preferred_location="New York, NY")
    assert score_location(cand_ny, multi_loc_job).summary == "Same city"

    # 6. Non-IC business role ("Account Executive, AI Native") must not score high for "AI Engineer"
    sales_dim = score_role_relevance(cand_placeholder, _job(title="Account Executive, AI Native"))
    llm_dim = score_role_relevance(cand_placeholder, _job(title="LLM Engineer"))
    assert sales_dim.raw_score <= 25.0
    assert llm_dim.raw_score >= 80.0
