# JobPilot AI — End-to-End Demo Guide

This guide walks through a complete, reproducible, offline-safe demonstration of **JobPilot AI MVP v2.0** using **isolated fictional data** inside `data/demo/`.

> [!NOTE]
> Demo Mode works **without** a `GEMINI_API_KEY`, **without** live internet job scraping, and **without** submitting any real job application. Your real user workspace under `data/` and `storage/` is untouched.

---

## Step-by-Step Demo Walkthrough

### 1. Start the Application

From the project root (`JOB ASSISTANCE`):

```powershell
.\.venv\Scripts\streamlit.exe run app.py
```

Open the local URL printed by Streamlit (typically `http://localhost:8501`).

### 2. Activate Isolated Demo Mode on the Dashboard

1. On **Dashboard**, inspect the top workflow metrics (`Verified Candidate`, `Discovered Jobs`, `Match Results`, `Generated Docs`, `Tracked Applications`).
2. Scroll to the bottom expander **Demo Mode (Isolated Fictional Walkthrough)**.
3. Click **Load Demo Mode (Fictional Data)**.
4. Observe:
   - The sidebar shows `DEMO MODE ACTIVE: Isolated fictional data under data/demo/`.
   - The Dashboard metrics immediately populate with the fictional candidate **Jordan Avery (DEMO)**, 3 `[SAMPLE]` jobs, 3 ranked matches, and workflow stage `AWAIT_JOB_SELECTION`.

### 3. Inspect Candidate Profile (Verified Fictional Data)

1. Navigate to **Candidate Profile** in the sidebar.
2. Notice the **Candidate Verified** status banner (`Jordan Avery (DEMO)`).
3. Inspect the structured skills (`Python`, `FastAPI`, `PostgreSQL`, `Docker`, `Pytest`, `Git`, `REST API`), 2.0 years experience at `ExampleSoft Demo Corp`, education (`Metro Demo University`), and extraction warning confirming it is a demo fixture.
   *(Optional: In normal mode, upload a text-based PDF/DOCX resume to see real PyMuPDF / python-docx parsing in action.)*

### 4. Inspect Sample Jobs

1. Navigate to **Discover Jobs** in the sidebar.
2. Note the prominent **SAMPLE DATA** badges/captions (`[SAMPLE]` prefix and `is_sample=True` flag) confirming these listings are local fictional demonstration jobs and cannot be submitted as real applications.

### 5. Review Deterministic Match Scores

1. Navigate to **Match Results** in the sidebar.
2. Review the ranked list computed deterministically with PRD weights (`50%` Skills + `20%` Experience + `15%` Role + `10%` Location + `5%` Education).
3. Expand a match card to inspect matched skills, missing skills, transparent per-dimension score breakdown, and selection controls.
4. Click **Select for Documents & Approval** on the top sample match (for example, `[SAMPLE] Junior Python Backend Engineer — DemoTech Systems`).

### 6. Generate Tailored Documents (Offline Demo Mock)

1. Navigate to **Documents & Approval** in the sidebar.
2. Confirm the selected `[SAMPLE]` job is pre-selected.
3. Notice two clearly labelled generation options when Gemini is not configured:
   - Live generation is safely disabled with clear guidance when `GEMINI_API_KEY` / `GEMINI_MODEL` are missing.
   - Because Demo Mode is active, the **Demo Mode Offline Mock** panel provides **Generate Demo Documents (Offline Mock)**.
4. Click **Generate Demo Documents (Offline Mock)**.
5. Verify a content-versioned document bundle (`v-<hash>`) and `.docx` files are created under `data/demo/generated_docx/` with `[DEMO MOCK FALLBACK]` notes.

### 7. Preview, Edit (Optional), and Approve Exact Version

1. Review the **Tailored Resume Draft** and **Cover Letter Draft** text tabs, or download either `.docx` file to inspect formatting.
2. If you edit any draft text, save it (incrementing content version and returning status to `NEEDS_EDITING`).
3. Click **Approve Exact Version** once ready.
4. Confirm:
   - An approval record bound to `workflow_id`, `candidate_id`, `job_id`, `document_id`, and exact `content_version` is persisted.
   - Workflow stage transitions to `READY_TO_SUBMIT`.

### 8. Final Confirmation & Safe Manual Handoff (No Real Submission)

1. Navigate to **Application Tracker** in the sidebar.
2. In the **Approved & Ready for Final Confirmation** section, verify all details: candidate name, `[SAMPLE]` job title, document ID/version, approval ID, and submission channel (`MANUAL_HANDOFF` — sample jobs are never submitted to real employers).
3. Tick the explicit checkbox confirming: *"Final Confirmation: I explicitly confirm preparing/submitting this exact job and approved document version."*
4. Click **Submit / Prepare Manual Handoff**.
5. Observe the outcome: manual handoff (`MANUAL_HANDOFF` / `MANUAL_SUBMISSION_REQUIRED`), with the handoff instructions/URL and the new application persisted in `data/demo/browserpilot_demo.db`.

### 9. Inspect SQLite Application Tracker & Status Audit Trail

1. Scroll down to **Tracked Applications (SQLite)** on the **Application Tracker** page.
2. Verify the new record appears with status `MANUAL_SUBMISSION_REQUIRED`.
3. Select an updated status (e.g., `INTERVIEW` or `WITHDRAWN`), enter a brief note, and click **Update Application Status**.
4. Confirm the status change and timestamped history entry appear in the **Status History** panel.

### 10. Check Settings / API Status

1. Navigate to **Settings / API Status** in the sidebar.
2. Confirm non-sensitive status indicators show whether `GEMINI_API_KEY` and `GEMINI_MODEL` are configured without ever revealing secret strings.

### 11. Safely Reset or Exit Demo Mode

1. Return to **Dashboard** and open **Demo Mode (Isolated Fictional Walkthrough)**.
2. Click **Reset Demo Data** to wipe `data/demo/` and re-seed fresh fictional fixtures, or click **Exit Demo Mode** to switch the UI back to your standard workspace (`data/`).
3. Verify your real files under `data/` and `storage/` remain completely unchanged.
