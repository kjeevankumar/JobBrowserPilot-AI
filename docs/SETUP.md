# Setup & Installation Guide

## 1. Prerequisites
- **OS:** Windows (tested on Windows with PowerShell)
- **Python:** Python 3.11 or 3.12 recommended per PRD v2.0; verified compatible with **Python 3.14.2** inside the workspace `.venv`.
- **Browser Runtime:** Playwright Chromium installed via Playwright CLI (`playwright install chromium`).

---

## 2. Virtual Environment & Dependencies

Create an isolated virtual environment inside the project root and install dependencies without modifying global Python packages:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

Verify installed dependencies:

```powershell
.\.venv\Scripts\python.exe -m pip check
```

---

## 3. Environment Configuration (`.env`)

Copy `.env.example` to `.env` locally (never commit `.env` to Git):

```powershell
Copy-Item .env.example .env
```

Available settings in `.env`:

| Variable | Required | Description |
|---|---|---|
| `GEMINI_API_KEY` | For live AI features | Google Gemini API key from Google AI Studio |
| `GEMINI_MODEL` | For live AI features | Model ID accessible to your key (e.g. `gemini-2.5-flash`) |
| `GREENHOUSE_BOARD_TOKENS` | Optional | Comma-separated Greenhouse public board tokens (e.g. `stripe,figma`) |
| `ARBEITNOW_ENABLED` | Optional (`true`) | Enable/disable Arbeitnow public API adapter |
| `LOG_LEVEL` | Optional (`INFO`) | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `DATABASE_PATH` | Optional | SQLite path (default: `data/browserpilot.db`) |
| `REQUEST_TIMEOUT_SECONDS` | Optional (`30`) | HTTP timeout for API and URL fetch operations |

> **Note:** The application starts and runs Demo Mode, deterministic matching, manual job entry, and SQLite tracking without live Gemini credentials.

---

## 4. Starting & Stopping the Application

### Start Streamlit
```powershell
.\.venv\Scripts\streamlit.exe run app.py
```
By default, Streamlit listens on `http://localhost:8501`.

### Stop Streamlit
Press `Ctrl+C` in the terminal running Streamlit.

---

## 5. Local Data & Storage Locations

| Path | Purpose | Tracked in Git? |
|---|---|---|
| `data/browserpilot.db` | Real user SQLite database | Ignored |
| `data/candidate_profiles/` | Verified user profile JSON | Ignored |
| `data/discovered_jobs/` | Persisted discovered job JSON | Ignored |
| `data/match_results/` | Persisted deterministic match results | Ignored |
| `data/generated_documents/` | Document metadata JSON | Ignored |
| `data/approvals/` | Approval audit JSON | Ignored |
| `data/workflows/` | Workflow state JSON | Ignored |
| `data/demo/` | Isolated Demo Mode workspace | Ignored |
| `storage/generated_documents/` | Generated `.docx` resumes & cover letters | Ignored |
| `logs/browserpilot.log` | Secret-redacted operational logs | Ignored |
