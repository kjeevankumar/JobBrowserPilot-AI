"""Streamlit Job Discovery page: live sources, manual job entry, sample fallback, and details view."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from agents.job_research import (
    DEFAULT_GREENHOUSE_PRESET_TOKENS,
    DEFAULT_LEVER_PRESET_TOKENS,
    JobResearchAgent,
    JobResearchResult,
    JobSearchQuery,
    save_discovered_jobs,
)
from config.settings import Settings
from frontend.ui_helpers import (
    clear_cached_matches,
    get_active_workflow_state,
    get_confirmed_candidate,
    get_discovered_jobs,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
    render_skill_chips,
)
from orchestrator.workflow import save_workflow_state
from schemas.job import JobPosting, JobSource

_EXPERIENCE_OPTIONS = [
    "Any",
    "Fresher / Entry-Level (0-2 yrs)",
    "Internship",
    "Entry / Junior",
    "Mid-Level",
    "Senior",
]

_SOURCE_OPTIONS = [
    "Lever Public Board API",
    "Greenhouse Public Board API",
    "Remotive Public API",
    "Jobicy Public API",
    "Himalayas Public API",
    "Arbeitnow Public API",
    "Sample Data (Demo Only)",
]

_DEFAULT_LIVE_SOURCES = [
    "Lever Public Board API",
    "Greenhouse Public Board API",
    "Remotive Public API",
    "Jobicy Public API",
    "Himalayas Public API",
    "Arbeitnow Public API",
]


def _parse_tokens(raw: str) -> list[str]:
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _render_source_statuses(result: JobResearchResult) -> None:
    if result.warnings:
        for warn in result.warnings:
            st.warning(warn)

    if result.source_statuses:
        with st.expander("Source Status & Attribution", expanded=True):
            for status in result.source_statuses:
                if status.success:
                    attr = f" — {status.attribution_note}" if status.attribution_note else ""
                    st.success(
                        f"**{status.source_label}**: {status.fetched_count} job(s) retrieved.{attr}"
                    )
                else:
                    st.error(f"**{status.source_label}**: {status.error_message}")
            st.caption(
                f"Total raw fetched: {result.total_before_dedup} | "
                f"Duplicates removed: {result.duplicates_removed} | "
                f"Unique results: {len(result.jobs)}"
            )


def _render_results_and_details(jobs: list[JobPosting], settings: Settings) -> None:
    st.subheader(f"Discovered Jobs ({len(jobs)})")
    if not jobs:
        st.info("No jobs loaded yet. Run a search above or add a job manually.")
        return

    nav_l, nav_r = st.columns([2, 2])
    with nav_l:
        if st.button("Next: Rank & Match Jobs →", type="primary", use_container_width=True, key="jobs_next_match"):
            navigate_to("Match Results")
    with nav_r:
        st.caption("Or select any job below and jump straight to preparing your tailored resume.")

    sample_count = sum(1 for j in jobs if j.is_sample)
    if sample_count > 0:
        st.warning(
            f"Showing {sample_count} sample listing(s) marked `[SAMPLE]` (`is_sample=True`). "
            "Sample listings are fictional test data, not genuine vacancies."
        )

    rows = []
    for j in jobs:
        rows.append(
            {
                "Type": "SAMPLE" if j.is_sample else "LIVE / MANUAL",
                "Title": j.title,
                "Company": j.company or "Unknown",
                "Location": j.location or "Not specified",
                "Source": j.source.value,
                "Skills": ", ".join(j.required_skills[:5]) or "—",
                "URL": j.job_url or "—",
            }
        )
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    labels = [
        f"{'[SAMPLE] ' if j.is_sample else ''}{j.title} — {j.company or 'Unknown'} ({j.source.value})"
        for j in jobs
    ]
    selected_idx = st.selectbox(
        "Select a job to view full details",
        options=list(range(len(jobs))),
        format_func=lambda idx: labels[idx],
    )
    selected = jobs[selected_idx]

    with st.container(border=True):
        if selected.is_sample:
            st.warning("Sample Job Fixture (`is_sample=True`) — Not a real opening.")
        st.markdown(f"### {selected.title}")
        col1, col2, col3 = st.columns(3)
        with col1:
            st.write(f"**Company:** {selected.company or 'Unknown'}")
        with col2:
            st.write(f"**Location:** {selected.location or 'Not specified'}")
        with col3:
            st.write(f"**Source:** `{selected.source.value}`")

        if selected.job_url:
            st.markdown(f"**Official Job URL:** [{selected.job_url}]({selected.job_url})")
        if selected.experience_requirement:
            st.write(f"**Experience Requirement:** {selected.experience_requirement}")
        if selected.required_skills:
            st.write("**Extracted Skills:**")
            render_skill_chips(selected.required_skills)
        st.caption(f"Job ID: `{selected.job_id}` | Retrieved: {selected.retrieved_at.isoformat()}")
        st.text_area(
            "Job Description",
            value=selected.description,
            height=220,
            disabled=True,
            key=f"jd_preview_{selected.job_id}",
        )
        if st.button(
            "Prepare Tailored Resume for This Job →",
            type="primary",
            key=f"jobs_prepare_{selected.job_id}",
        ):
            st.session_state["selected_job_id_for_docs"] = selected.job_id
            wf_state = get_active_workflow_state(settings)
            if wf_state is not None:
                updated_wf = wf_state.model_copy(update={"selected_job_id": selected.job_id})
                save_workflow_state(updated_wf, settings=settings)
                st.session_state["active_workflow_state"] = updated_wf
            navigate_to("Documents & Approval")


def render_jobs_page(settings: Settings) -> None:
    """Render the Discover Jobs page."""
    st.header("Discover Jobs")
    st.caption(
        "Search permitted public job sources (Greenhouse boards & Arbeitnow), paste/fetch manual postings, or test with clearly labelled sample data."
    )
    tracker, _ = get_tracker_safe(settings)
    render_journey_banner(settings=settings, tracker=tracker, current_page="Discover Jobs")

    candidate = get_confirmed_candidate(settings)
    if candidate is not None:
        default_kw = candidate.target_role or ", ".join(candidate.technical_skills[:4])
        raw_pref_loc = (candidate.preferred_location or "").strip()
        default_loc = "" if raw_pref_loc.lower() == "location" else raw_pref_loc
        st.info(
            f"Candidate Context Loaded (Verified: `{candidate.is_verified}`): "
            f"Target Role = `{candidate.target_role or 'Not set'}` | "
            f"Preferred Location = `{candidate.preferred_location or 'Not set'}`"
        )
    else:
        default_kw = ""
        default_loc = ""
        st.info(
            "No confirmed candidate profile found yet. You can still search jobs manually or upload your resume on Candidate Profile."
        )

    get_discovered_jobs(settings)

    agent = JobResearchAgent(settings=settings)

    search_tab, manual_tab = st.tabs(["Search Job Sources", "Manual Job Entry"])

    default_tokens = list(settings.greenhouse_board_tokens) or list(
        DEFAULT_GREENHOUSE_PRESET_TOKENS
    )
    default_lever_tokens = list(settings.lever_board_tokens) or list(
        DEFAULT_LEVER_PRESET_TOKENS
    )
    default_exp_idx = 0
    if candidate is not None and candidate.experience_years is not None and candidate.experience_years < 2.0:
        default_exp_idx = 1

    with search_tab:
        with st.form("job_search_form"):
            c1, c2, c3 = st.columns(3)
            with c1:
                keywords = st.text_input("Role Keywords", value=default_kw, autocomplete="off")
            with c2:
                location = st.text_input(
                    "Location",
                    value=default_loc,
                    placeholder="e.g. India, Bengaluru, Hyderabad, Remote (blank = all)",
                    autocomplete="off",
                )
            with c3:
                experience_level = st.selectbox(
                    "Experience Level",
                    options=_EXPERIENCE_OPTIONS,
                    index=default_exp_idx,
                )

            source_choices = st.multiselect(
                "Job Sources",
                options=_SOURCE_OPTIONS,
                default=_DEFAULT_LIVE_SOURCES,
            )
            c4, c5 = st.columns(2)
            with c4:
                lever_tokens_raw = st.text_input(
                    "Lever Company Tokens (India-friendly, comma-separated)",
                    value=", ".join(default_lever_tokens),
                    placeholder="e.g. paytm, meesho, zeta, cred",
                    autocomplete="off",
                )
            with c5:
                tokens_raw = st.text_input(
                    "Greenhouse Board Tokens (comma-separated)",
                    value=", ".join(default_tokens),
                    placeholder="e.g. inmobi, zscaler, mongodb, databricks, stripe, rubrik",
                    autocomplete="off",
                )

            search_submitted = st.form_submit_button("Search Jobs", type="primary")

        if search_submitted:
            selected_sources: list[JobSource] = []
            if "Lever Public Board API" in source_choices:
                selected_sources.append(JobSource.LEVER)
            if "Greenhouse Public Board API" in source_choices:
                selected_sources.append(JobSource.GREENHOUSE)
            if "Remotive Public API" in source_choices:
                selected_sources.append(JobSource.REMOTIVE)
            if "Jobicy Public API" in source_choices:
                selected_sources.append(JobSource.JOBICY)
            if "Himalayas Public API" in source_choices:
                selected_sources.append(JobSource.HIMALAYAS)
            if "Arbeitnow Public API" in source_choices:
                selected_sources.append(JobSource.ARBEITNOW)
            include_sample = "Sample Data (Demo Only)" in source_choices

            if not selected_sources and not include_sample:
                st.warning("Select at least one job source before searching.")
            else:
                query = JobSearchQuery(
                    keywords=keywords,
                    location=location,
                    experience_level="" if experience_level == "Any" else experience_level,
                    sources=selected_sources,
                    greenhouse_tokens=_parse_tokens(tokens_raw),
                    lever_tokens=_parse_tokens(lever_tokens_raw),
                    include_sample_fallback=include_sample,
                    apply_candidate_defaults=False,
                )
                with st.spinner("Searching permitted job sources..."):
                    research_result = agent.discover_jobs(query, candidate=candidate)
                st.session_state["last_job_research_result"] = research_result
                st.session_state["discovered_jobs"] = research_result.jobs
                clear_cached_matches(settings)
                save_discovered_jobs(research_result.jobs, settings=settings)

        last_result: JobResearchResult | None = st.session_state.get("last_job_research_result")
        if last_result is not None:
            _render_source_statuses(last_result)

    with manual_tab:
        st.caption(
            "Provide a public job URL (optional) and/or paste the job description directly. "
            "If a page blocks automated fetching, enter the description manually below."
        )
        with st.form("manual_job_form"):
            mc1, mc2 = st.columns(2)
            with mc1:
                m_title = st.text_input("Job Title *", autocomplete="off")
                m_company = st.text_input("Company", autocomplete="organization")
            with mc2:
                m_location = st.text_input("Location", autocomplete="off")
                m_url = st.text_input(
                    "Public Job URL (optional, http:// or https://)", autocomplete="url"
                )
            fetch_url = st.checkbox(
                "Attempt to fetch description from public URL if description below is empty",
                value=False,
            )
            m_desc = st.text_area("Job Description (paste text here)", height=180)
            manual_submitted = st.form_submit_button("Add Manual Job", type="primary")

        if manual_submitted:
            manual_res, updated_jobs = agent.add_manual_job(
                title=m_title,
                description=m_desc,
                company=m_company,
                location=m_location,
                job_url=m_url,
                fetch_from_url=fetch_url,
                existing_jobs=st.session_state.get("discovered_jobs", []),
            )
            if not manual_res.success:
                st.error(manual_res.error_message or "Could not add manual job.")
            else:
                st.session_state["discovered_jobs"] = updated_jobs
                clear_cached_matches(settings)
                save_discovered_jobs(updated_jobs, settings=settings)
                st.success(f"Added manual job: `{manual_res.jobs[0].title}`.")

    st.divider()
    _render_results_and_details(st.session_state.get("discovered_jobs", []), settings)
