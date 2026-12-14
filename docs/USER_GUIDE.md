# User Guide

JobPilot AI guides you through a structured, human-controlled job application workflow across seven Streamlit pages.

---

## Page 1: Dashboard
- **End-to-End Journey Strip:** Shows which steps are completed, pending, and what action to take next.
- **Persisted Metrics:** Displays real counts from local storage and SQLite (candidate verification, workflow stage/status, jobs discovered, matches, document sets, submitted, awaiting action) and recent application activity.
- **Start Orchestrated Workflow:** Runs Profile Validation → Job Discovery → Deterministic Matching using your confirmed profile and selected sources.
- **Retry / Cancel:** Allows retrying a `FAILED` workflow from the failed stage or cancelling an active workflow.
- **Demo Mode Controls:** Expand **Demo Mode (Isolated Fictional Walkthrough)** at the bottom to load, reset, or exit the isolated `data/demo/` walkthrough.

---

## Page 2: Candidate Profile
1. Upload a text-based `.pdf` or `.docx` resume (`<= 10 MB`). Scanned image-only PDFs are detected and rejected with an `OCR_REQUIRED` notice.
2. Optionally enter your target role and preferred location.
3. Click **Parse & Extract Profile** (uses `PyMuPDF` / `python-docx` + Gemini).
4. Review all extracted fields and any `extraction_warnings` (unverified items, missing fields, or ambiguous dates).
5. Edit personal details, technical/soft skills, certifications, achievements, and experience/education/projects JSON.
6. Click **Confirm & Save Candidate Profile** to mark the profile **Candidate-Verified**.

---

## Page 3: Discover Jobs
- **Search Job Sources tab:**
  - Pre-fills role keywords and location from your confirmed candidate profile.
  - Supports **Arbeitnow Public API**, **Greenhouse Public Board API** (requires explicit company board tokens such as `stripe`), and **Sample Data (Demo Only)**.
- **Manual Job Entry tab:**
  - Enter a job title, company, location, and either paste the job description or fetch a publicly accessible `http(s)://` URL (SSRF-guarded; blocked/CAPTCHA pages fall back safely to manual paste).
- **Results & Details:** Sample listings are visibly marked `SAMPLE` / `[SAMPLE]` (`is_sample=True`). Select any job to inspect its full description and official URL.

---

## Page 4: Match Results
- Click **Compute & Rank Matches** with optional minimum score slider and role/location/experience filters.
- Genuine/manual jobs and `[SAMPLE]` fixtures are rendered in separate sections.
- Each card explains matched required/preferred skills, missing required skills, related (fuzzy/sibling) skills, experience/location/role compatibility, and data completeness.
- Click **Select for Documents & Approval** on a job card to bind it to your active workflow.

---

## Page 5: Documents & Approval
1. Confirm the selected job company, title, and location.
2. Click **Generate Tailored Resume & Cover Letter** (or **Generate Demo Documents (Offline Mock)** when in Demo Mode without Gemini credentials).
3. Inspect **Fact-Check Warnings** and **Missing Information Notices**, plus the preview of the tailored resume summary and cover letter.
4. Optionally edit the summary or cover letter and click **Save Edits (Creates New Version)** — saving creates a new `content_version`, regenerates `.docx` files, and invalidates any previous approval.
5. Click **Approve Exact Version**, **Needs Editing**, or **Reject**. Only explicit approval of the current, non-stale version advances the workflow to `READY_TO_SUBMIT`.
6. Download `.docx` files at any time using the download buttons.

---

## Page 6: Application Tracker
- **Final Submission Confirmation & Execution:**
  - Displays company, role, approved `document_id`, exact `content_version`, destination URL, and submission method (`Manual Handoff`, `Official Application API`, or `Permitted Playwright Flow`).
  - Requires checking the **Final Confirmation** checkbox immediately before submission.
  - Sample jobs and unsupported portals safely route to **Manual Handoff** (`MANUAL_SUBMISSION_REQUIRED`) with the official URL and approved `.docx` paths.
- **Tracked Applications Table & History:**
  - View all SQLite-tracked applications, manually update progress (`INTERVIEW`, `SUBMITTED`, `REJECTED`, `WITHDRAWN`, etc.), inspect status history, reconcile `UNKNOWN` submission attempts, or migrate legacy JSON records into SQLite.

---

## Page 7: Settings / API Status
- Displays application version (`2.0.0`), Gemini key presence (never the value), configured model, SQLite connection & schema version, Playwright Chromium status, configured submission channels, and a **Test Gemini Connection** button.
