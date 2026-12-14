"""Job Research Agent: coordinates permitted job sources, normalization, and deduplication."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from config.settings import Settings, atomic_write_text, load_settings
from schemas.candidate import CandidateProfile
from schemas.job import JobPosting, JobSource
from services.job_sources import (
    ArbeitnowJobSource,
    GreenhouseJobSource,
    HimalayasJobSource,
    JobicyJobSource,
    LeverJobSource,
    ManualJobSource,
    RemotiveJobSource,
    SampleJobSource,
    SourceFetchResult,
    canonicalize_url,
)

logger = logging.getLogger("browserpilot.job_research")


def _norm_token(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


DEFAULT_GREENHOUSE_PRESET_TOKENS: list[str] = [
    "inmobi",
    "zscaler",
    "mongodb",
    "databricks",
    "stripe",
    "rubrik",
]

DEFAULT_LEVER_PRESET_TOKENS: list[str] = [
    "paytm",
    "meesho",
    "zeta",
    "cred",
]


class JobSearchQuery(BaseModel):
    """Parameters for discovering jobs across permitted sources."""

    keywords: str = ""
    location: str = ""
    experience_level: str = ""
    sources: list[JobSource] = Field(
        default_factory=lambda: [
            JobSource.LEVER,
            JobSource.GREENHOUSE,
            JobSource.REMOTIVE,
            JobSource.JOBICY,
            JobSource.HIMALAYAS,
            JobSource.ARBEITNOW,
        ]
    )
    greenhouse_tokens: list[str] = Field(default_factory=list)
    lever_tokens: list[str] = Field(default_factory=list)
    arbeitnow_max_pages: int = Field(default=3, ge=1, le=10)
    include_sample_fallback: bool = False
    apply_candidate_defaults: bool = True


class SourceStatus(BaseModel):
    """Per-source execution status returned alongside discovered jobs."""

    source: JobSource
    source_label: str
    success: bool
    fetched_count: int = 0
    error_message: str | None = None
    attribution_note: str | None = None


class JobResearchResult(BaseModel):
    """Aggregated, deduplicated output from `JobResearchAgent`."""

    jobs: list[JobPosting] = Field(default_factory=list)
    source_statuses: list[SourceStatus] = Field(default_factory=list)
    total_before_dedup: int = 0
    duplicates_removed: int = 0
    warnings: list[str] = Field(default_factory=list)


def build_query_from_candidate(
    candidate: CandidateProfile | None,
    *,
    keywords: str = "",
    location: str = "",
    experience_level: str = "",
    sources: list[JobSource] | None = None,
    greenhouse_tokens: list[str] | None = None,
    lever_tokens: list[str] | None = None,
    arbeitnow_max_pages: int = 2,
    include_sample_fallback: bool = False,
) -> JobSearchQuery:
    """Build a `JobSearchQuery`, falling back to confirmed candidate preferences when omitted."""
    resolved_keywords = keywords.strip()
    resolved_location = location.strip()
    resolved_exp = experience_level.strip()

    if candidate is not None:
        if not resolved_keywords:
            if candidate.target_role:
                resolved_keywords = candidate.target_role.strip()
            elif candidate.technical_skills:
                resolved_keywords = ", ".join(candidate.technical_skills[:4])
        if not resolved_location and candidate.preferred_location:
            pref_loc = candidate.preferred_location.strip()
            if pref_loc.lower() != "location":
                resolved_location = pref_loc
        if not resolved_exp and candidate.experience_years is not None and candidate.experience_years < 2.0:
            resolved_exp = "Fresher / Entry-Level (0-2 yrs)"

    return JobSearchQuery(
        keywords=resolved_keywords,
        location=resolved_location,
        experience_level=resolved_exp,
        sources=sources if sources is not None else [JobSource.GREENHOUSE, JobSource.ARBEITNOW],
        greenhouse_tokens=list(greenhouse_tokens or []),
        lever_tokens=list(lever_tokens or []),
        arbeitnow_max_pages=arbeitnow_max_pages,
        include_sample_fallback=include_sample_fallback,
    )


def _merge_duplicate_metadata(existing: JobPosting, incoming: JobPosting) -> JobPosting:
    """Enrich an existing job record with non-empty fields from a confirmed duplicate."""
    merged_req = list(existing.required_skills)
    for skill in incoming.required_skills:
        if skill.lower() not in {s.lower() for s in merged_req}:
            merged_req.append(skill)

    merged_pref = list(existing.preferred_skills)
    for skill in incoming.preferred_skills:
        if skill.lower() not in {s.lower() for s in merged_pref}:
            merged_pref.append(skill)

    better_desc = (
        incoming.description
        if len(incoming.description) > len(existing.description)
        else existing.description
    )
    return existing.model_copy(
        update={
            "description": better_desc,
            "required_skills": merged_req,
            "preferred_skills": merged_pref,
            "experience_requirement": existing.experience_requirement
            or incoming.experience_requirement,
            "job_url": existing.job_url or incoming.job_url,
            "company": existing.company or incoming.company,
            "location": existing.location or incoming.location,
        }
    )


def deduplicate_jobs(jobs: list[JobPosting]) -> tuple[list[JobPosting], int]:
    """Deduplicate jobs by provider ID, canonical URL, and strict (company, title, location).

    Uncertain matches missing company or location are intentionally NOT merged.
    Sample jobs (`is_sample=True`) are never merged with real jobs.
    """
    deduped: list[JobPosting] = []
    by_id: dict[str, int] = {}
    by_url: dict[str, int] = {}
    by_fingerprint: dict[tuple[str, str, str, bool], int] = {}
    duplicates = 0

    for job in jobs:
        match_idx: int | None = None

        if job.job_id in by_id:
            match_idx = by_id[job.job_id]

        canon_url = canonicalize_url(job.job_url)
        if match_idx is None and canon_url and canon_url in by_url:
            candidate_idx = by_url[canon_url]
            if deduped[candidate_idx].is_sample == job.is_sample:
                match_idx = candidate_idx

        norm_company = _norm_token(job.company)
        norm_title = _norm_token(job.title)
        norm_location = _norm_token(job.location)
        fingerprint: tuple[str, str, str, bool] | None = None
        if norm_company and norm_title and norm_location:
            fingerprint = (norm_company, norm_title, norm_location, job.is_sample)
            if match_idx is None and fingerprint in by_fingerprint:
                match_idx = by_fingerprint[fingerprint]

        if match_idx is not None:
            deduped[match_idx] = _merge_duplicate_metadata(deduped[match_idx], job)
            duplicates += 1
            continue

        idx = len(deduped)
        deduped.append(job)
        by_id[job.job_id] = idx
        if canon_url:
            by_url[canon_url] = idx
        if fingerprint is not None:
            by_fingerprint[fingerprint] = idx

    return deduped, duplicates


class JobResearchAgent:
    """Orchestrates discovery across Greenhouse, Lever, Remotive, Jobicy, Himalayas, Arbeitnow, manual, and sample."""

    def __init__(
        self,
        settings: Settings | None = None,
        greenhouse_source: GreenhouseJobSource | None = None,
        lever_source: LeverJobSource | None = None,
        arbeitnow_source: ArbeitnowJobSource | None = None,
        remotive_source: RemotiveJobSource | None = None,
        jobicy_source: JobicyJobSource | None = None,
        himalayas_source: HimalayasJobSource | None = None,
        manual_source: ManualJobSource | None = None,
        sample_source: SampleJobSource | None = None,
    ) -> None:
        self._settings = settings or load_settings()
        timeout = float(self._settings.request_timeout_seconds)
        self._greenhouse = greenhouse_source or GreenhouseJobSource(timeout_seconds=timeout)
        self._lever = lever_source or LeverJobSource(timeout_seconds=timeout)
        self._arbeitnow = arbeitnow_source or ArbeitnowJobSource(timeout_seconds=timeout)
        self._remotive = remotive_source or RemotiveJobSource(timeout_seconds=timeout)
        self._jobicy = jobicy_source or JobicyJobSource(timeout_seconds=timeout)
        self._himalayas = himalayas_source or HimalayasJobSource(timeout_seconds=timeout)
        self._manual = manual_source or ManualJobSource(timeout_seconds=timeout)
        self._sample = sample_source or SampleJobSource()

    def _run_safe(self, label: str, source: JobSource, fn) -> SourceFetchResult:
        try:
            return fn()
        except Exception as exc:
            logger.error("Unhandled exception in %s adapter: %s", label, type(exc).__name__)
            return SourceFetchResult(
                source=source,
                source_label=label,
                success=False,
                error_message=f"{label} failed unexpectedly ({type(exc).__name__}).",
            )

    def discover_jobs(
        self,
        query: JobSearchQuery,
        candidate: CandidateProfile | None = None,
    ) -> JobResearchResult:
        """Query selected job sources, isolate failures, normalize, and deduplicate."""
        effective_query = (
            build_query_from_candidate(
                candidate,
                keywords=query.keywords,
                location=query.location,
                experience_level=query.experience_level,
                sources=query.sources,
                greenhouse_tokens=query.greenhouse_tokens or self._settings.greenhouse_board_tokens,
                lever_tokens=query.lever_tokens or self._settings.lever_board_tokens,
                arbeitnow_max_pages=query.arbeitnow_max_pages,
                include_sample_fallback=query.include_sample_fallback,
            )
            if query.apply_candidate_defaults
            else query.model_copy(
                update={
                    "greenhouse_tokens": list(
                        query.greenhouse_tokens or self._settings.greenhouse_board_tokens
                    ),
                    "lever_tokens": list(
                        query.lever_tokens or self._settings.lever_board_tokens
                    ),
                }
            )
        )

        collected: list[JobPosting] = []
        statuses: list[SourceStatus] = []
        warnings: list[str] = []

        fetch_tasks: list[tuple[str, JobSource, Any]] = []

        if JobSource.GREENHOUSE in effective_query.sources:
            tokens = [t.strip() for t in effective_query.greenhouse_tokens if t.strip()]
            if not tokens:
                warnings.append(
                    "Greenhouse selected, but no company board tokens are configured. "
                    "Add tokens (e.g., inmobi, zscaler, mongodb, databricks, stripe, rubrik) to search Greenhouse boards."
                )
            for token in tokens:
                fetch_tasks.append(
                    (
                        f"Greenhouse ({token})",
                        JobSource.GREENHOUSE,
                        lambda tok=token: self._greenhouse.fetch_board(
                            tok,
                            keywords=effective_query.keywords,
                            location=effective_query.location,
                            experience_level=effective_query.experience_level,
                        ),
                    )
                )

        if JobSource.LEVER in effective_query.sources:
            lever_tokens = [t.strip() for t in effective_query.lever_tokens if t.strip()]
            if not lever_tokens:
                warnings.append(
                    "Lever selected, but no company board tokens are configured. "
                    "Add tokens (e.g., paytm, meesho, zeta, cred) to search Lever boards."
                )
            for token in lever_tokens:
                fetch_tasks.append(
                    (
                        f"Lever ({token})",
                        JobSource.LEVER,
                        lambda tok=token: self._lever.fetch_board(
                            tok,
                            keywords=effective_query.keywords,
                            location=effective_query.location,
                            experience_level=effective_query.experience_level,
                        ),
                    )
                )

        if JobSource.REMOTIVE in effective_query.sources:
            fetch_tasks.append(
                (
                    "Remotive",
                    JobSource.REMOTIVE,
                    lambda: self._remotive.fetch_jobs(
                        keywords=effective_query.keywords,
                        location=effective_query.location,
                        experience_level=effective_query.experience_level,
                    ),
                )
            )

        if JobSource.JOBICY in effective_query.sources:
            fetch_tasks.append(
                (
                    "Jobicy",
                    JobSource.JOBICY,
                    lambda: self._jobicy.fetch_jobs(
                        keywords=effective_query.keywords,
                        location=effective_query.location,
                        experience_level=effective_query.experience_level,
                    ),
                )
            )

        if JobSource.HIMALAYAS in effective_query.sources:
            fetch_tasks.append(
                (
                    "Himalayas",
                    JobSource.HIMALAYAS,
                    lambda: self._himalayas.fetch_jobs(
                        keywords=effective_query.keywords,
                        location=effective_query.location,
                        experience_level=effective_query.experience_level,
                    ),
                )
            )

        if JobSource.ARBEITNOW in effective_query.sources:
            if not self._settings.arbeitnow_enabled:
                warnings.append("Arbeitnow is disabled in settings (ARBEITNOW_ENABLED=false).")
            else:
                fetch_tasks.append(
                    (
                        "Arbeitnow",
                        JobSource.ARBEITNOW,
                        lambda: self._arbeitnow.fetch_jobs(
                            keywords=effective_query.keywords,
                            location=effective_query.location,
                            experience_level=effective_query.experience_level,
                            max_pages=effective_query.arbeitnow_max_pages,
                        ),
                    )
                )

        use_threads = (
            len(fetch_tasks) > 1
            and all(
                getattr(adapter, "_injected_client", None) is None
                for adapter in (
                    self._greenhouse,
                    self._lever,
                    self._arbeitnow,
                    self._remotive,
                    self._jobicy,
                    self._himalayas,
                )
            )
        )
        if use_threads:
            with ThreadPoolExecutor(max_workers=min(10, len(fetch_tasks))) as executor:
                futures = [
                    executor.submit(self._run_safe, label, src, fn)
                    for label, src, fn in fetch_tasks
                ]
                task_results = [fut.result() for fut in futures]
        else:
            task_results = [self._run_safe(label, src, fn) for label, src, fn in fetch_tasks]

        for res in task_results:
            statuses.append(
                SourceStatus(
                    source=res.source,
                    source_label=res.source_label,
                    success=res.success,
                    fetched_count=len(res.jobs),
                    error_message=res.error_message,
                    attribution_note=res.attribution_note,
                )
            )
            warnings.extend(res.warnings)
            if res.success:
                collected.extend(res.jobs)

        want_sample = (
            effective_query.include_sample_fallback
            or JobSource.SAMPLE in effective_query.sources
        )
        if want_sample:
            res = self._sample.fetch_sample_jobs(
                keywords=effective_query.keywords,
                location=effective_query.location,
                experience_level=effective_query.experience_level,
            )
            statuses.append(
                SourceStatus(
                    source=res.source,
                    source_label=res.source_label,
                    success=res.success,
                    fetched_count=len(res.jobs),
                    error_message=res.error_message,
                    attribution_note=res.attribution_note,
                )
            )
            collected.extend(res.jobs)
            if res.jobs:
                warnings.append(
                    "Sample jobs (marked [SAMPLE] / is_sample=True) are fictional test fixtures, not genuine vacancies."
                )

        deduped, removed = deduplicate_jobs(collected)
        if effective_query.location and len(deduped) < 20 and not want_sample:
            warnings.append(
                f"Location filter '{effective_query.location}' narrowed results to {len(deduped)} job(s). "
                "Leave Location blank or search 'Remote' to discover 20+ matching jobs."
            )
        logger.info(
            "Job discovery completed: sources=%d, raw=%d, deduped=%d, removed=%d.",
            len(statuses),
            len(collected),
            len(deduped),
            removed,
        )
        return JobResearchResult(
            jobs=deduped,
            source_statuses=statuses,
            total_before_dedup=len(collected),
            duplicates_removed=removed,
            warnings=warnings,
        )

    def add_manual_job(
        self,
        *,
        title: str = "",
        description: str = "",
        company: str | None = None,
        location: str | None = None,
        job_url: str | None = None,
        fetch_from_url: bool = False,
        existing_jobs: list[JobPosting] | None = None,
    ) -> tuple[SourceFetchResult, list[JobPosting]]:
        """Normalize a manual job entry and merge it cleanly with existing jobs."""
        res = self._manual.create_manual_job(
            title=title,
            description=description,
            company=company,
            location=location,
            job_url=job_url,
            fetch_from_url=fetch_from_url,
        )
        merged, _ = deduplicate_jobs([*(existing_jobs or []), *res.jobs])
        return res, merged


def get_jobs_storage_dir(settings: Settings | None = None) -> Path:
    active = settings or load_settings()
    jobs_dir = active.project_root / "data" / "discovered_jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    return jobs_dir


def save_discovered_jobs(
    jobs: list[JobPosting],
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> Path:
    """Persist normalized discovered jobs to local JSON prior to Phase 9 SQLite."""
    target_dir = storage_dir or get_jobs_storage_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / "jobs.json"
    serialized = [job.model_dump(mode="json") for job in jobs]
    atomic_write_text(out_path, json.dumps(serialized, indent=2))
    logger.info("Saved %d discovered jobs to local JSON.", len(jobs))
    return out_path


def load_discovered_jobs(
    storage_dir: Path | None = None,
    settings: Settings | None = None,
) -> list[JobPosting]:
    """Load persisted discovered jobs from local JSON if available."""
    target_dir = storage_dir or get_jobs_storage_dir(settings)
    in_path = target_dir / "jobs.json"
    if not in_path.is_file():
        return []
    try:
        raw = json.loads(in_path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        return [JobPosting.model_validate(item) for item in raw]
    except (OSError, ValueError, ValidationError):
        logger.warning("Failed to parse discovered jobs JSON; returning empty list.")
        return []
