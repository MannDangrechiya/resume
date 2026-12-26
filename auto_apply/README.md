# Auto-Apply System (`auto_apply/`)

Automated daily job discovery, Gemini-powered matching/copywriting, Playwright form submission, and Gmail cold outreach for **Mann Dangrechiya** (Flutter / Android / Mobile App Developer).

## 1. Setup (PowerShell)

```powershell
cd c:\Users\dipak\Downloads\resume\auto_apply
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
Copy-Item .env.example .env
```

## 2. Configure `.env`

Edit `auto_apply\.env` and fill in:
- `GEMINI_API_KEY` — your Google Gemini API key
- `GMAIL_APP_PASSWORD` — 16-character Google App Password (Google Account → Security → 2-Step Verification → App passwords)

All other applicant details (`RESUME_PDF_PATH`, `APPLICANT_NAME`, `APPLICANT_PHONE`, `APPLICANT_EMAIL`, `GITHUB_URL`, `LINKEDIN_URL`, `PORTFOLIO_URL`, `NOTICE_PERIOD`) are pre-populated from your resume.

## 3. Verify Safely (`--dry-run`)

```powershell
python run_daily.py --dry-run --limit 5
```

- `--dry-run`: runs discovery, Gemini scoring/tailoring, and form pre-filling without sending any emails or submitting any forms.
- `--discover-only`: only discovers and stores new jobs in `state.db`.
- `--limit N`: caps the number of jobs processed in a single run.

Reports are saved to `auto_apply\reports\report_YYYY-MM-DD.md` and screenshots to `auto_apply\proofs\`.

## 4. Register Daily Schedule (10:00 AM)

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_schedule.ps1
```

## 5. Phase 4 + Phase 5 Discovery, Verification & Matching

`auto_apply` now includes reusable, read-only public discovery adapters and a central verification + fresher-matching pipeline:

- **Providers (`discovery_providers.py`):**
  - `GreenhouseProvider` (`https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`)
  - `LeverProvider` (`https://api.lever.co/v0/postings/{slug}?mode=json`)
  - `AshbyProvider` (`https://api.ashbyhq.com/posting-api/job-board/{slug}`)
  - `OfficialCareerPageProvider` (Schema.org `JobPosting` JSON-LD on official company career pages)
  - Note: Public feeds are read-only; no API submission credentials are assumed or used.
- **Verification, Deduplication & Matching (`job_verifier.py`):**
  - Configured via `DISCOVERY_CONFIG` and `MATCH_WEIGHTS` in `config.py` (`Ahmedabad, Gujarat, India`, `nearby_radius_km=50`, `include_india_remote=True`, `experience_level="fresher"`, `company_scope="all"`).
  - Separates `verification_status` (`VERIFIED_ACTIVE`, `VERIFIED_CLOSED`, `NEEDS_REVIEW`, `UNVERIFIED`, `INVALID_LISTING`, `DUPLICATE`) from application `status` (`APPLIED_EMAIL`, `APPLIED_FORM`, `BOUNCED`, etc.) so application history is never overwritten.
  - Strictly checks India-remote eligibility (rejects US/EU-only remote roles) and flags missing experience as `UNKNOWN`.
- **Safe Discovery-Only Command (never sends emails or submits applications):**

```powershell
python run_daily.py --discover-only
```

- **Run Offline Tests:**

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### Limitations
- Public ATS providers only return companies whose board slug is registered in the `companies` table.
- Job boards (SimplyHired, Indeed, Naukri) are treated as `NEEDS_REVIEW` leads unless confirmed on an official career page or ATS listing.
- Workday, SmartRecruiters, and Oracle Recruiting are detected by URL only and are not auto-fetched or auto-submitted.
