# Security Architecture and Controls

JobPilot AI is designed as a single-user, human-in-the-loop local application with strict safeguards around API secrets, untrusted external inputs, local storage, SQLite integrity, and application submission.

## 1. Secret Management & Log Redaction

Implemented in `config/settings.py`:

- **Environment-based secrets**: `Settings` loads `GEMINI_API_KEY`, `GEMINI_MODEL`, and configuration from `.env` (via `python-dotenv`, ignored by `.gitignore`) and OS environment variables. `.env.example` contains placeholders only.
- **`repr=False` protection**: `Settings.gemini_api_key` is marked `field(default="", repr=False)` so printing or logging a `Settings` instance never reveals the key.
- **No silent hardcoded credentials**: Empty configuration disables Gemini cleanly (`Settings.is_gemini_configured()` returns `False`) without crashing startup or falling back to embedded keys.
- **Automated log & traceback redaction**: `SecretRedactingFilter` and `_SecretRedactingFormatter` scrub:
  - Google-style API keys matching `AIza[0-9A-Za-z_-]{20,}` -> `[REDACTED_API_KEY]`
  - Bearer tokens matching `Bearer <token>` -> `Bearer [REDACTED_TOKEN]`
  - Exact configured secret values -> `[REDACTED]`
  This applies to both log messages/arguments and formatted exception tracebacks written to console and `logs/browserpilot.log`.

## 2. Prompt / Fact Integrity & Anti-Fabrication

- **Resume Analysis (`agents/resume_analyzer.py`)**: Uses Pydantic structured outputs (`CandidateProfile`) and rejects/flags missing details rather than inventing skills, dates, titles, or experience years.
- **Human Verification Gate (`is_verified`)**: Extracted profiles must be explicitly confirmed by the candidate before downstream matching or document generation.
- **Tailored Documents (`agents/document_generator.py`, `services/document_service.py`)**: Enforces grounded wording against `CandidateProfile` via verification checks and fingerprints (`compute_candidate_fingerprint`, `compute_job_fingerprint`), automatically invalidating documents (`is_stale=True`) if candidate facts or job details change.

## 3. Input Validation & SSRF Prevention

- **Public URL Guard (`services/job_sources.py` — `is_safe_public_url`)**:
  - Allows `http://` and `https://` schemes only (`javascript:`, `file://`, `ftp://` rejected).
  - Blocks embedded URL credentials (`user:pass@host`).
  - Blocks `localhost`, `localhost.localdomain`, and `.local`, `.internal`, `.localhost` hostnames.
  - Rejects private, loopback, link-local, multicast, reserved, and unspecified IP addresses both directly and after DNS resolution (`socket.getaddrinfo`).
- **Upload Validation (`services/resume_parser.py`)**:
  - Enforces extension allowlist (`{".pdf", ".docx"}`) and expected MIME types.
  - Enforces a 10 MB maximum upload size (`MAX_RESUME_BYTES = 10 * 1024 * 1024`).
  - Rejects legacy binary `.doc` files (OLE2 magic header check), encrypted/password-protected PDFs, empty files, corrupted archives, and scanned image-only PDFs (`OCR_REQUIRED`).
- **Path Containment (`config/settings.py` — `ensure_contained_path`)**:
  - Ensures generated DOCX download paths stay strictly inside the configured `generated_documents_dir`, and `reset_demo_workspace()` resolves `data/demo/` strictly inside `<project_root>/data/`.
  - `atomic_write_text()` writes via `tempfile.mkstemp` in the target parent directory followed by `os.fsync` and `os.replace`.

## 4. SQLite Safety

Implemented in `services/database.py` and `services/application_tracker.py`:

- Uses parameterized `?` SQL queries exclusively (no dynamic string-interpolated user values in SQL statements).
- Enables `PRAGMA foreign_keys = ON;` and `PRAGMA busy_timeout = 5000;` per connection and `PRAGMA journal_mode = WAL;` for file-backed databases.
- Wraps multi-step state updates in `DatabaseManager.transaction()` with automatic rollback on exceptions.

## 5. Human-in-the-Loop Approval & Anti-Bypass Submission Gates

Implemented in `services/approval_service.py` and `agents/application_submitter.py`:

- **Content & Version Binding**: Every `ApprovalRecord` is bound to exact `workflow_id`, `candidate_id`, `job_id`, `document_id`, and `content_version`, while `GeneratedDocuments` binds `candidate_fingerprint`, `job_fingerprint`, and SHA-256 content versioning (`v-<hash>`) to the candidate facts, job details, and drafted text.
- **Two Separate Human Gates Before Any Submission**:
  1. **Document Approval**: Explicit approval of the exact unedited/reviewed document version transitions workflow to `READY_TO_SUBMIT`. Any subsequent edit to candidate facts, job details, or document files invalidates approval (`INVALIDATED`).
  2. **Final Submission Confirmation (`SubmissionConfirmation`)**: An explicit checkbox confirmation bound to `candidate_id`, `job_id`, `document_id`, `content_version`, `approval_id`, and fingerprints (`validate_submission_preconditions` checks all preconditions).
- **Sample Job Protection**: Jobs marked `is_sample=True` are blocked from real external API or browser submission (`error_category="sample_job_no_external_submission"`) and routed safely to `MANUAL_HANDOFF`.
- **Playwright Guardrails (`PlaywrightSubmissionAdapter`)**:
  - Only runs for explicitly allowlisted `permitted_domains`; all other domains route to `MANUAL_HANDOFF`.
  - Runs `is_safe_public_url` before opening any page.
  - Detects CAPTCHA, Turnstile, login walls, password prompts, and paywalls via page text markers and immediately halts with `MANUAL_HANDOFF` — **never** attempts to solve or bypass anti-bot protections.
- **Uncertain Outcome Handling**: HTTP 5xx, missing confirmation evidence, or post-send timeouts record `SubmissionStatus.UNKNOWN` rather than falsely claiming `SUBMITTED` or auto-retrying duplicates.

## 6. Demo Workspace Isolation

Implemented in `services/demo_service.py`:

- Demo Mode isolates all state inside `data/demo/` (`browserpilot_demo.db`, `candidate_profiles/`, `discovered_jobs/`, `match_results/`, `workflows/`, `approvals/`, `generated_docx/`).
- `reset_demo_workspace()` verifies path containment inside `<project_root>/data/` and deletes `data/demo/` only — never touching real user files under `data/` or `storage/`.

## 7. Known Residual Security Considerations

- Local JSON files, SQLite database (`data/browserpilot.db`), and DOCX files store candidate PII in plaintext on the local workstation; users should protect host OS disk permissions and backups accordingly.
- No authentication layer exists on the Streamlit UI itself because it is intended strictly for local loopback single-user execution (`localhost`). Do not expose the Streamlit port to untrusted networks.
