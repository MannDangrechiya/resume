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
