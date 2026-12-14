"""Streamlit Match Results page: deterministic ranking, explanations, and job selection."""

from __future__ import annotations

import streamlit as st

from agents.job_matcher import (
    JobMatchingAgent,
    MatchBatchResult,
    MatchFilter,
    RankedJobMatch,
    load_match_results,
    save_match_results,
)
from config.settings import Settings
from frontend.ui_helpers import (
    get_active_workflow_state,
    get_confirmed_candidate,
    get_discovered_jobs,
    get_tracker_safe,
    navigate_to,
    render_journey_banner,
)
from orchestrator.workflow import save_workflow_state


def _render_match_card(item: RankedJobMatch, settings: Settings, section_tag: str) -> None:
    job = item.job
    match = item.match

    with st.container(border=True):
        if job.is_sample:
            st.warning("SAMPLE JOB (`is_sample=True`) — Fictional demo fixture, not a live vacancy.")

        top_l, top_r = st.columns([4, 1])
        with top_l:
            st.markdown(f"### {job.title} — {job.company or 'Unknown Company'}")
            st.caption(
                f"Source: `{job.source.value}` | Location: `{job.location or 'Unspecified'}` | "
                f"Scoring v`{match.scoring_version}` | Data Completeness: `{int(match.data_completeness * 100)}%`"
            )
        with top_r:
            st.metric("Match Score", f"{match.score:.1f}%")

        c1, c2, c3 = st.columns(3)
        with c1:
            st.write("**Matched Required Skills:**")
            st.write(", ".join(match.matched_required_skills) if match.matched_required_skills else "None")
            if match.matched_preferred_skills:
                st.write("**Matched Preferred Skills:**")
                st.write(", ".join(match.matched_preferred_skills))
        with c2:
            st.write("**Missing Required Skills:**")
            st.write(", ".join(match.missing_required_skills) if match.missing_required_skills else "None")
            if match.related_skills:
                st.write("**Related (Non-Exact) Skills:**")
                st.write(", ".join(match.related_skills))
        with c3:
            st.write(f"**Experience Fit:** {match.experience_fit}")
            st.write(f"**Location Fit:** {match.location_fit}")
            st.write(f"**Role Fit:** {match.role_fit}")

        st.markdown(f"**Explanation:** {match.explanation}")

        if match.warnings:
            with st.expander(f"Scoring Notes & Warnings ({len(match.warnings)})"):
                for warn in match.warnings:
                    st.caption(f"- {warn}")

        act_l, act_r = st.columns(2)
        with act_l:
            if job.job_url:
                st.link_button("Open Original Job Listing", url=job.job_url)
            else:
                st.caption("No external URL available for this listing.")
        with act_r:
            is_selected = st.session_state.get("selected_job_id_for_docs") == job.job_id
            if st.button(
                "Select for Documents & Approval",
                key=f"select_job_{section_tag}_{job.job_id}",
                type="primary" if not is_selected else "secondary",
            ):
                st.session_state["selected_job_id_for_docs"] = job.job_id
                wf_state = get_active_workflow_state(settings)
                if wf_state is not None:
                    updated_wf = wf_state.model_copy(update={"selected_job_id": job.job_id})
                    save_workflow_state(updated_wf, settings=settings)
                    st.session_state["active_workflow_state"] = updated_wf
                st.success(
                    f"Selected `{job.title}` (`{job.job_id}`). Go to **Documents & Approval** to draft & review documents."
                )
            if st.session_state.get("selected_job_id_for_docs") == job.job_id:
                if st.button(
                    "Open in Documents & Approval →",
                    key=f"go_docs_{section_tag}_{job.job_id}",
                    type="primary",
                ):
                    navigate_to("Documents & Approval")


def render_matching_page(settings: Settings) -> None:
    """Render the Match Results (Job Matching) page."""
    st.header("Match Results")
    st.caption(
        "Job Matching — Deterministic weighted fit scoring (Skills 50%, Experience 20%, Role 15%, Location 10%, Education 5%). "
        "Scores estimate fit — never a hiring probability."
    )
    tracker, _ = get_tracker_safe(settings)
    render_journey_banner(settings=settings, tracker=tracker, current_page="Match Results")

    candidate = get_confirmed_candidate(settings)
    jobs = get_discovered_jobs(settings)

    if candidate is None:
        st.warning(
            "No candidate profile found. Upload, review, and confirm your resume on the **Candidate Profile** page first."
        )
        if st.button("Go to Candidate Profile →", type="primary", key="match_need_cand"):
            navigate_to("Candidate Profile")
        return

    if not candidate.is_verified:
        st.warning(
            "Your active candidate profile has not been confirmed yet. Confirm it on **Candidate Profile** for reliable matching."
        )

    if not jobs:
        st.info(
            "No discovered jobs available yet. Search or add jobs on the **Discover Jobs** page first."
        )
        if st.button("Go to Discover Jobs →", type="primary", key="match_need_jobs"):
            navigate_to("Discover Jobs")
        return

    with st.form("match_filter_form"):
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            min_score = st.slider("Minimum Match %", min_value=0, max_value=100, value=0, step=5)
        with c2:
            role_filter = st.text_input("Role Filter", autocomplete="off")
        with c3:
            location_filter = st.text_input("Location Filter", autocomplete="off")
        with c4:
            exp_filter = st.text_input("Experience Filter", autocomplete="off")
        include_sample = st.checkbox("Show sample jobs in separate section", value=True)
        run_clicked = st.form_submit_button("Compute & Rank Matches", type="primary")

    if run_clicked or "match_batch_result" not in st.session_state:
        loaded_batch = None if run_clicked else load_match_results(settings=settings)
        current_job_ids = {j.job_id for j in jobs}
        loaded_job_ids = (
            {m.job.job_id for m in [*loaded_batch.real_matches, *loaded_batch.sample_matches]}
            if loaded_batch is not None
            else set()
        )
        batch_matches_context = (
            loaded_batch is not None
            and loaded_batch.candidate_id == candidate.candidate_id
            and loaded_job_ids == current_job_ids
        )
        if not run_clicked and batch_matches_context:
            st.session_state["match_batch_result"] = loaded_batch
        else:
            agent = JobMatchingAgent()
            batch = agent.rank_and_filter(
                candidate=candidate,
                jobs=jobs,
                match_filter=MatchFilter(
                    min_score=float(min_score),
                    role_query=role_filter,
                    location_query=location_filter,
                    experience_query=exp_filter,
                    include_sample=include_sample,
                ),
            )
            st.session_state["match_batch_result"] = batch
            save_match_results(batch, settings=settings)

    batch_result: MatchBatchResult | None = st.session_state.get("match_batch_result")
    if batch_result is None:
        st.info("Click **Compute & Rank Matches** above to evaluate your discovered jobs.")
        return

    st.subheader(f"Genuine & Manual Job Matches ({len(batch_result.real_matches)})")
    if not batch_result.real_matches:
        st.info("No genuine/manual job postings matched the current filters.")
    else:
        for item in batch_result.real_matches:
            _render_match_card(item, settings, "real")

    if include_sample and batch_result.sample_matches:
        st.divider()
        st.subheader(f"Sample Job Matches — Demo Only ({len(batch_result.sample_matches)})")
        st.warning(
            "These results are fictional sample jobs (`is_sample=True`) kept separate from real vacancies."
        )
        for item in batch_result.sample_matches:
            _render_match_card(item, settings, "sample")
