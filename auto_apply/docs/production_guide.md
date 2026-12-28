# `auto_apply` Production Guide

## 1. Setup & Environment
```powershell
cd c:\Users\dipak\Downloads\resume\auto_apply
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```
Required `.env` variables:
- `GEMINI_API_KEY`: Google Gemini API key for scoring/tailoring/QA audit.
- `GMAIL_ADDRESS` & `GMAIL_APP_PASSWORD`: 16-character Google App Password for SMTP/IMAP.
- Safety defaults (`AUTO_SEND_EMAILS=false`, `AUTO_SUBMIT_FORMS=false`, `REQUIRE_EXPLICIT_APPROVAL=true`) are enforced in `config.py`.

## 2. Operational Commands
- **Safe Discovery Only:** `python run_daily.py --discover-only --limit 50`
- **Dry-Run Prepare (Tailor + QA + Form Prefill, no sends):** `python run_daily.py --dry-run --mode prepare --limit 10`
- **ATS Registry HTTP Verification:** `python run_daily.py --mode verify-only --limit 100`
- **Gmail Sync (Bounces & Replies):** `python run_daily.py --mode sync-gmail`
- **Full Approval-Gated Run:** `python run_daily.py --mode full --limit 100`
- **Monitoring & Alerts:** `python monitor.py --refresh-dashboard`
- **Local Dashboard Server:** `python serve_dashboard.py`

## 3. Troubleshooting
- **Lock held (`.auto_apply.lock`):** Only one `run_daily.py` instance can run at a time (`exit code 2`). Wait for the active run to finish before starting another.
- **`ERR_NO_FORM` on career pages:** `form_applier.py` automatically scrapes `mailto:` and verifies `careers@`/`hr@`/`jobs@`/`recruiting@` on non-job-board company domains and routes to `FALLBACK_EMAIL`.
- **Placeholder / Bounced Emails:** `email_verifier.py` blocks placeholder prefixes (`name@`, `john@`, `johndoe@`, `test@`, `user@`, `example@`, `info@`, `contact@`, `ceo@`, `admin@`) and `QAAgent` rejects emails with `email_quality_score < 50`.
- **Database Backups:** Always copy `state.db` to `backups/` before running `cleanup_blank_companies(..., dry_run=False)` or manual SQL updates.

## 4. Verification & Maintenance
- Run offline test suite: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`
- Check health & alert thresholds (`ERROR > 0`, `BOUNCED > 5`, `discovery_rate < 10/min`, `duplicates > 0`): `python monitor.py --json`
