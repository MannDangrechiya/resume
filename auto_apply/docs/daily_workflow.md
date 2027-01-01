# Daily Auto-Apply Workflow

This guide covers the daily operating routine, verification checks, and troubleshooting for the Auto Apply system (`c:\Users\dipak\Downloads\resume\auto_apply`).

---

## 1. Daily Routine

### Morning Routine (10:00 AM) — Review, Approve & Apply
1. Start the approval dashboard:
   ```powershell
   .\.venv\Scripts\python.exe serve_dashboard.py
   ```
2. Open `http://127.0.0.1:8765/` in your browser:
   - Review `AWAITING_APPROVAL` requests and approve valid, high-match roles.
   - Reject low-quality, irrelevant, or mismatched roles.
   - For `MANUAL_REVIEW` jobs (`ERR_NO_FORM`, `ERR_OTP_MFA`, or login-gated portals like Wellfound), open their links manually in a logged-in browser if desired.
3. Run the application pipeline for approved jobs:
   ```powershell
   .\.venv\Scripts\python.exe run_daily.py --mode full --limit 20
   ```

### Mid-Day Routine (11:00 AM) — Job Discovery
Run discovery across ATS APIs (`greenhouse`, `smartrecruiters`, `keka`, `ashby`), official career pages, and `simplyhired_in`:
```powershell
.\.venv\Scripts\python.exe run_daily.py --discover-only --limit 100
```
*(Use `--dry-run` first whenever testing new providers or `.env` changes.)*

### Evening Routine (6:00 PM) — Monitoring & Health Check
Check pipeline metrics, ATS coverage, discovery rate, and alerts:
```powershell
.\.venv\Scripts\python.exe monitor.py --json
```

---

## 2. Quick Reference Commands

| Task | Command |
|---|---|
| Start dashboard UI | `.\.venv\Scripts\python.exe serve_dashboard.py` |
| Discovery only (dry-run) | `.\.venv\Scripts\python.exe run_daily.py --discover-only --limit 10 --dry-run` |
| Discovery only (live) | `.\.venv\Scripts\python.exe run_daily.py --discover-only --limit 100` |
| Full pipeline (approved jobs) | `.\.venv\Scripts\python.exe run_daily.py --mode full --limit 20` |
| JSON health metrics | `.\.venv\Scripts\python.exe monitor.py --json` |
| Full test suite | `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` |
| Check DB counts | `.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('state.db').cursor(); print('jobs:', c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 'companies:', c.execute('SELECT COUNT(*) FROM companies').fetchone()[0])"` |

---

## 3. Troubleshooting Common Errors

### `ALERT: BOUNCED email count is N (> 5)` in `monitor.py --json`
- **Cause:** Historical bounced emails are recorded in `jobs` (`status='BOUNCED'`) and blacklisted in `invalid_emails`.
- **Action:** Verify those domains are present in `invalid_emails` so they are never retried; no action needed for historical rows.

### `ERR_NO_FORM` or `ERR_OTP_MFA` in `MANUAL_REVIEW`
- **Cause:** The target page either has no standard application form (`file`/`textarea`/`email` inputs) or requires OTP/MFA/login (e.g., Wellfound).
- **Action:** These cannot be auto-submitted by `form_applier.py`. Apply manually via browser or mark as `REJECTED` in the dashboard.

### `403 Forbidden` / `404 Not Found` / Timeouts in `official_career_page`
- **Cause:** Enterprise career portals (e.g., TCS, Infosys, Cognizant, PwC) block automated scrapers (`403`), or URLs have changed (`404`).
- **Action:** Prefer ATS APIs (`greenhouse`, `lever`, `smartrecruiters`, `keka`, `ashby`) by ensuring `ats_provider` and `ats_slug` are populated in `companies`.

### `REQUIRE_EXPLICIT_APPROVAL=true` blocks sending
- **Cause:** Safety gate prevents sending emails or submitting forms without an `APPROVED` entry in `approval_requests`.
- **Action:** Approve the job in `http://127.0.0.1:8765/` before running `run_daily.py --mode full`.

---

## 4. Optional Expansion Providers (`.env`)

To enable additional job boards, add credentials to `.env` and test with `--dry-run`:
- **Google Jobs:** `SERPAPI_KEY=<your_serpapi_key>`
- **LinkedIn Jobs:** `LINKEDIN_ACCESS_TOKEN=<your_oauth_token>`
- **Naukri:** `ENABLE_NAUKRI_DISCOVERY=true`
