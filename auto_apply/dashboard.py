from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), "IST")

CITY_COORDS: dict[str, tuple[float, float]] = {
    "Ahmedabad": (23.0225, 72.5714),
    "Gandhinagar": (23.2156, 72.6369),
    "GIFT City": (23.1620, 72.6845),
    "Surat": (21.1702, 72.8311),
    "Vadodara": (22.3072, 73.1812),
    "Mumbai": (19.0760, 72.8777),
    "Pune": (18.5204, 73.8567),
    "Bengaluru": (12.9716, 77.5946),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Delhi NCR": (28.6139, 77.2090),
    "Noida": (28.5355, 77.3910),
    "Gurgaon": (28.4595, 77.0266),
    "Indore": (22.7196, 75.8577),
    "Jaipur": (26.9124, 75.7873),
    "Kolkata": (22.5726, 88.3639),
    "Remote/Unknown": (22.9734, 78.6569),
}

CITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GIFT City", re.compile(r"\bgift\s*city\b", re.IGNORECASE)),
    ("Gandhinagar", re.compile(r"\bgandhinagar\b", re.IGNORECASE)),
    ("Ahmedabad", re.compile(r"\bahmedabad|\bamdavad\b|\bahm\b|\bsg\s*highway\b|\bnavrangpura\b|\bprahlad\s*nagar\b", re.IGNORECASE)),
    ("Surat", re.compile(r"\bsurat\b", re.IGNORECASE)),
    ("Vadodara", re.compile(r"\bvadodara\b|\bbaroda\b", re.IGNORECASE)),
    ("Mumbai", re.compile(r"\bmumbai\b|\bnavi\s*mumbai\b|\bthane\b|\bandheri\b|\bbandra\b", re.IGNORECASE)),
    ("Pune", re.compile(r"\bpune\b|\bhinjewadi\b", re.IGNORECASE)),
    ("Bengaluru", re.compile(r"\bbengaluru\b|\bbangalore\b|\bblr\b", re.IGNORECASE)),
    ("Hyderabad", re.compile(r"\bhyderabad\b|\bhitech\s*city\b|\bgachibowli\b", re.IGNORECASE)),
    ("Chennai", re.compile(r"\bchennai\b", re.IGNORECASE)),
    ("Noida", re.compile(r"\bnoida\b", re.IGNORECASE)),
    ("Gurgaon", re.compile(r"\bgurgaon\b|\bgurugram\b", re.IGNORECASE)),
    ("Delhi NCR", re.compile(r"\bdelhi\b|\bnew\s*delhi\b|\bncr\b|\bfaridabad\b|\bghaziabad\b", re.IGNORECASE)),
    ("Indore", re.compile(r"\bindore\b", re.IGNORECASE)),
    ("Jaipur", re.compile(r"\bjaipur\b", re.IGNORECASE)),
    ("Kolkata", re.compile(r"\bkolkata\b", re.IGNORECASE)),
]


def _parse_to_ist(raw_ts: str | None) -> tuple[str, str]:
    """Return (display_ist, date_iso_yyyy_mm_dd) for an ISO timestamp string."""
    s = (raw_ts or "").strip()
    if not s:
        return "—", ""
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        if len(iso) >= 5 and iso[-5] in ("+", "-") and iso[-3] != ":":
            iso = f"{iso[:-2]}:{iso[-2:]}"
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ist_dt = dt.astimezone(IST)
        return ist_dt.strftime("%Y-%m-%d %H:%M IST"), ist_dt.strftime("%Y-%m-%d")
    except ValueError:
        return s, s[:10] if len(s) >= 10 else ""


def _infer_city(row: dict[str, Any]) -> str:
    haystack = " ".join(
        str(row.get(k, "") or "")
        for k in ("company", "role", "url", "hr_email", "source", "qa_notes", "error")
    )
    for city, pattern in CITY_PATTERNS:
        if pattern.search(haystack):
            return city
    return "Remote/Unknown"


def _infer_method(row: dict[str, Any]) -> str:
    status = str(row.get("status", "") or "").upper()
    hr_email = str(row.get("hr_email", "") or "").strip()
    url = str(row.get("url", "") or "").strip()
    if status == "APPLIED_EMAIL":
        return "Email"
    if status == "APPLIED_FORM":
        return "Form"
    if hr_email:
        return "Email"
    if url.startswith(("http://", "https://")):
        return "Form"
    return "—"


def _build_proof_index(proofs_dir: Path) -> dict[int, str]:
    index: dict[int, str] = {}
    if not proofs_dir.exists():
        return index
    pat = re.compile(r"^job_(\d+)_.*\.png$", re.IGNORECASE)
    for p in sorted(proofs_dir.glob("job_*.png")):
        m = pat.match(p.name)
        if m:
            index[int(m.group(1))] = f"../proofs/{p.name}"
    return index


def _load_db_data(db_path: Path, proofs_dir: Path) -> dict[str, Any]:
    jobs_out: list[dict[str, Any]] = []
    runs_out: list[dict[str, Any]] = []
    invalid_out: list[dict[str, Any]] = []

    proof_index = _build_proof_index(proofs_dir)

    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

            invalid_set: set[str] = set()
            if "invalid_emails" in tables:
                for r in conn.execute("SELECT email, company_domain, reason, detected_at FROM invalid_emails ORDER BY detected_at DESC").fetchall():
                    email_val = str(r["email"] or "").strip()
                    invalid_set.add(email_val.lower())
                    disp_ts, _ = _parse_to_ist(r["detected_at"])
                    invalid_out.append(
                        {
                            "email": email_val,
                            "company_domain": str(r["company_domain"] or ""),
                            "reason": str(r["reason"] or ""),
                            "detected_at_ist": disp_ts,
                        }
                    )

            if "runs" in tables:
                for r in conn.execute("SELECT * FROM runs ORDER BY id DESC").fetchall():
                    runs_out.append(dict(r))

            if "jobs" in tables:
                for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall():
                    row = dict(r)
                    job_id = int(row["id"])
                    disp_ist, date_key = _parse_to_ist(row.get("updated_at") or row.get("created_at"))
                    hr_email = str(row.get("hr_email") or "").strip()
                    err_text = str(row.get("error") or "").strip()
                    qa_text = str(row.get("qa_notes") or "").strip()
                    is_bounced = (bool(hr_email) and hr_email.lower() in invalid_set) or err_text.upper().startswith("BOUNCE:")
                    tier_val = int(row.get("priority_tier") or 2)
                    if tier_val not in (1, 2, 3):
                        tier_val = 2

                    reason = err_text or qa_text
                    jobs_out.append(
                        {
                            "id": job_id,
                            "date_ist": disp_ist,
                            "date_key": date_key,
                            "company": str(row.get("company") or "").strip(),
                            "role": str(row.get("role") or "").strip(),
                            "source": str(row.get("source") or "").strip(),
                            "city": _infer_city(row),
                            "tier": tier_val,
                            "status": str(row.get("status") or "DISCOVERED").strip(),
                            "method": _infer_method(row),
                            "hr_email": hr_email,
                            "url": str(row.get("url") or "").strip(),
                            "match_score": row.get("match_score"),
                            "reason": reason,
                            "is_bounced": is_bounced,
                            "proof": proof_index.get(job_id, ""),
                        }
                    )
        finally:
            conn.close()

    return {
        "generated_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "jobs": jobs_out,
        "runs": runs_out,
        "invalid_emails": invalid_out,
        "city_coords": {k: [v[0], v[1]] for k, v in CITY_COORDS.items()},
    }


def _render_html(payload: dict[str, Any]) -> str:
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Auto-Apply Tracker Dashboard</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    :root {{
      --bg: #0f172a;
      --surface: #111c33;
      --surface-alt: #172542;
      --border: #24355a;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --green: #22c55e;
      --amber: #f59e0b;
      --red: #ef4444;
      --purple: #a855f7;
      --slate: #64748b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    .container {{
      max-width: 1480px;
      margin: 0 auto;
      padding: 20px 22px 48px;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
    }}
    h1 {{
      margin: 0;
      font-size: 22px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      font-size: 13px;
      color: var(--muted);
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 12px;
      margin-bottom: 18px;
    }}
    .kpi-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
    }}
    .kpi-label {{
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 6px;
    }}
    .kpi-value {{
      font-size: 22px;
      font-weight: 700;
      color: var(--text);
    }}
    .kpi-value.small {{ font-size: 14px; font-weight: 600; padding-top: 6px; }}
    .kpi-green {{ color: var(--green); }}
    .kpi-amber {{ color: var(--amber); }}
    .kpi-red {{ color: var(--red); }}
    .kpi-accent {{ color: var(--accent); }}
    .panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
      margin-bottom: 16px;
    }}
    .filters-grid {{
      display: grid;
      grid-template-columns: 2fr repeat(4, 1fr);
      gap: 10px;
      align-items: end;
    }}
    @media (max-width: 1024px) {{
      .filters-grid {{ grid-template-columns: repeat(2, 1fr); }}
    }}
    @media (max-width: 640px) {{
      .filters-grid {{ grid-template-columns: 1fr; }}
    }}
    label.field {{
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 12px;
      color: var(--muted);
    }}
    input[type="text"], input[type="date"], select {{
      background: var(--surface-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 13px;
      outline: none;
    }}
    input:focus, select:focus {{ border-color: var(--accent); }}
    .controls-row {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
    }}
    .chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}
    .chip {{
      background: var(--surface-alt);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 12px;
      cursor: pointer;
    }}
    .chip.active {{
      background: rgba(56, 189, 248, 0.16);
      color: var(--accent);
      border-color: var(--accent);
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }}
    .toggle {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--text);
      cursor: pointer;
      user-select: none;
    }}
    button.btn {{
      background: var(--surface-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    button.btn:hover {{ border-color: var(--accent); color: var(--accent); }}
    button.btn-primary {{
      background: #0284c7;
      border-color: #0284c7;
      color: #fff;
    }}
    button.btn-primary:hover {{ background: #0369a1; color: #fff; }}
    .map-header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 10px;
      font-size: 13px;
    }}
    #india-map {{
      height: 360px;
      width: 100%;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: #0b1220;
    }}
    .table-meta {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 10px;
      font-size: 13px;
      color: var(--muted);
    }}
    .table-wrap {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }}
    thead th {{
      position: sticky;
      top: 0;
      background: var(--surface-alt);
      color: var(--muted);
      text-align: left;
      padding: 9px 10px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
      cursor: pointer;
      user-select: none;
    }}
    thead th:hover {{ color: var(--text); }}
    tbody td {{
      padding: 8px 10px;
      border-bottom: 1px solid rgba(36, 53, 90, 0.65);
      vertical-align: top;
      max-width: 280px;
      word-break: break-word;
    }}
    tbody tr:hover {{ background: rgba(56, 189, 248, 0.05); }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      white-space: nowrap;
    }}
    .st-APPLIED_EMAIL, .st-APPLIED_FORM {{ background: rgba(34,197,94,0.16); color: #4ade80; }}
    .st-MANUAL_REVIEW, .st-NEEDS_CAPTCHA {{ background: rgba(245,158,11,0.16); color: #fbbf24; }}
    .st-ERROR, .st-QA_REJECTED {{ background: rgba(239,68,68,0.16); color: #f87171; }}
    .st-DISCOVERED, .st-QA_APPROVED {{ background: rgba(56,189,248,0.14); color: #7dd3fc; }}
    .st-SKIPPED {{ background: rgba(100,116,139,0.22); color: #cbd5e1; }}
    .bounced-tag {{
      display: inline-block;
      margin-top: 3px;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 10px;
      font-weight: 700;
      background: rgba(239,68,68,0.22);
      color: #fca5a5;
    }}
    .pager {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 10px;
      font-size: 12px;
      color: var(--muted);
    }}
    details.panel summary {{
      cursor: pointer;
      font-weight: 600;
      font-size: 14px;
      list-style: none;
    }}
    details.panel[open] summary {{ margin-bottom: 12px; }}
    .muted {{ color: var(--muted); }}
    .legend {{
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      font-size: 12px;
      color: var(--muted);
    }}
    .dot {{
      display: inline-block;
      width: 9px;
      height: 9px;
      border-radius: 50%;
      margin-right: 4px;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Auto-Apply Tracker Dashboard</h1>
        <div class="subtitle">Combined old + new records from <code>state.db</code> (<code>jobs</code>, <code>runs</code>, <code>invalid_emails</code>)</div>
      </div>
      <div class="subtitle" id="header-meta"></div>
    </header>

    <section class="kpi-grid" id="kpi-grid"></section>

    <section class="panel">
      <div class="filters-grid">
        <label class="field">
          Search (Company / Role / Email / URL)
          <input type="text" id="f-search" placeholder="e.g. flutter, ahmedabad, @company..." />
        </label>
        <label class="field">
          Status
          <select id="f-status">
            <option value="">All Statuses</option>
          </select>
        </label>
        <label class="field">
          Priority Tier
          <select id="f-tier">
            <option value="">All Tiers</option>
            <option value="1">Tier 1</option>
            <option value="2">Tier 2</option>
            <option value="3">Tier 3</option>
          </select>
        </label>
        <label class="field">
          City / Region
          <select id="f-city">
            <option value="">All Cities</option>
          </select>
        </label>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <label class="field">
            From Date
            <input type="date" id="f-from" />
          </label>
          <label class="field">
            To Date
            <input type="date" id="f-to" />
          </label>
        </div>
      </div>

      <div class="controls-row">
        <div class="chips" id="status-chips"></div>
        <div class="actions">
          <label class="toggle">
            <input type="checkbox" id="f-hide-bad" />
            Hide Bounced / Skipped
          </label>
          <button class="btn" id="btn-reset" type="button">Reset Filters</button>
          <button class="btn btn-primary" id="btn-export" type="button">Export Filtered CSV</button>
        </div>
      </div>
    </section>

    <section class="panel">
      <div class="map-header">
        <strong>India Opportunities Map</strong>
        <div class="legend">
          <span><span class="dot" style="background:#22c55e;"></span>Applied</span>
          <span><span class="dot" style="background:#f59e0b;"></span>Manual / CAPTCHA</span>
          <span><span class="dot" style="background:#ef4444;"></span>Error / Bounced</span>
          <span><span class="dot" style="background:#38bdf8;"></span>Discovered</span>
          <span id="remote-summary" class="muted"></span>
        </div>
      </div>
      <div id="india-map"></div>
    </section>

    <section class="panel">
      <div class="table-meta">
        <span id="table-count">Showing 0 rows</span>
        <label style="display:flex; align-items:center; gap:6px;">
          Rows/page
          <select id="f-pagesize">
            <option value="50">50</option>
            <option value="100">100</option>
            <option value="99999">All</option>
          </select>
        </label>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th data-sort="date_ist">Date (IST)</th>
              <th data-sort="company">Company</th>
              <th data-sort="role">Role</th>
              <th data-sort="city">City / Tier</th>
              <th data-sort="status">Status</th>
              <th data-sort="method">Method</th>
              <th data-sort="hr_email">HR Email / URL</th>
              <th data-sort="reason">Reason / Error</th>
              <th>Proof</th>
            </tr>
          </thead>
          <tbody id="jobs-tbody"></tbody>
        </table>
      </div>
      <div class="pager">
        <span id="page-info">Page 1 / 1</span>
        <div style="display:flex; gap:8px;">
          <button class="btn" id="btn-prev" type="button">Prev</button>
          <button class="btn" id="btn-next" type="button">Next</button>
        </div>
      </div>
    </section>

    <details class="panel">
      <summary id="runs-summary">Recent Pipeline Runs</summary>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Run Date</th>
              <th>Found</th>
              <th>QA Approved</th>
              <th>QA Rejected</th>
              <th>Applied Email</th>
              <th>Applied Form</th>
              <th>Manual Review</th>
              <th>Needs CAPTCHA</th>
              <th>Errors</th>
            </tr>
          </thead>
          <tbody id="runs-tbody"></tbody>
        </table>
      </div>
    </details>

    <details class="panel">
      <summary id="invalid-summary">Bounced / Invalid Emails</summary>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Email</th>
              <th>Domain</th>
              <th>Reason</th>
              <th>Detected At (IST)</th>
            </tr>
          </thead>
          <tbody id="invalid-tbody"></tbody>
        </table>
      </div>
    </details>
  </div>

  <script id="dashboard-data" type="application/json">{safe_json}</script>
  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    (function () {{
      const DATA = JSON.parse(document.getElementById("dashboard-data").textContent);
      const JOBS = DATA.jobs || [];
      const RUNS = DATA.runs || [];
      const INVALID = DATA.invalid_emails || [];
      const COORDS = DATA.city_coords || {{}};

      const state = {{
        search: "",
        status: "",
        tier: "",
        city: "",
        dateFrom: "",
        dateTo: "",
        hideBad: false,
        sortKey: "date_ist",
        sortDir: "desc",
        page: 1,
        pageSize: 50,
      }};

      const esc = (s) =>
        String(s ?? "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");

      const countBy = (arr, fn) => arr.reduce((acc, x) => acc + (fn(x) ? 1 : 0), 0);

      function renderKPIs() {{
        const kpis = [
          {{ label: "Total Tracked", value: JOBS.length, cls: "kpi-accent" }},
          {{ label: "Applied Email", value: countBy(JOBS, j => j.status === "APPLIED_EMAIL"), cls: "kpi-green" }},
          {{ label: "Applied Form", value: countBy(JOBS, j => j.status === "APPLIED_FORM"), cls: "kpi-green" }},
          {{ label: "Manual Review", value: countBy(JOBS, j => j.status === "MANUAL_REVIEW"), cls: "kpi-amber" }},
          {{ label: "Needs CAPTCHA", value: countBy(JOBS, j => j.status === "NEEDS_CAPTCHA"), cls: "kpi-amber" }},
          {{ label: "Bounced / Invalid", value: INVALID.length, cls: "kpi-red" }},
          {{ label: "Discovered Queue", value: countBy(JOBS, j => j.status === "DISCOVERED"), cls: "" }},
          {{ label: "Last Updated IST", value: DATA.generated_at_ist || "—", cls: "small" }},
        ];
        document.getElementById("kpi-grid").innerHTML = kpis
          .map(k => `<div class="kpi-card"><div class="kpi-label">${{esc(k.label)}}</div><div class="kpi-value ${{k.cls}}">${{esc(k.value)}}</div></div>`)
          .join("");
        document.getElementById("header-meta").textContent = `${{JOBS.length}} jobs • ${{RUNS.length}} runs • ${{INVALID.length}} invalid emails`;
      }}

      function populateDropdowns() {{
        const statuses = [...new Set(JOBS.map(j => j.status))].sort();
        const statusSel = document.getElementById("f-status");
        statuses.forEach(st => {{
          const opt = document.createElement("option");
          opt.value = st;
          opt.textContent = `${{st}} (${{countBy(JOBS, j => j.status === st)}})`;
          statusSel.appendChild(opt);
        }});

        const chips = ["", "APPLIED_EMAIL", "APPLIED_FORM", "MANUAL_REVIEW", "NEEDS_CAPTCHA", "DISCOVERED", "SKIPPED", "ERROR"];
        const chipBox = document.getElementById("status-chips");
        chipBox.innerHTML = chips
          .map(st => `<button type="button" class="chip" data-chip="${{esc(st)}}">${{esc(st || "ALL")}}</button>`)
          .join("");
        chipBox.addEventListener("click", (e) => {{
          const btn = e.target.closest(".chip");
          if (!btn) return;
          state.status = btn.dataset.chip || "";
          document.getElementById("f-status").value = state.status;
          state.page = 1;
          render();
        }});

        const cities = [...new Set(JOBS.map(j => j.city))].sort();
        const citySel = document.getElementById("f-city");
        cities.forEach(c => {{
          const opt = document.createElement("option");
          opt.value = c;
          opt.textContent = `${{c}} (${{countBy(JOBS, j => j.city === c)}})`;
          citySel.appendChild(opt);
        }});
      }}

      let map = null;
      let markersLayer = null;

      function initMap() {{
        const el = document.getElementById("india-map");
        if (typeof L === "undefined") {{
          el.innerHTML = '<div style="padding:28px; color:#94a3b8; text-align:center;">Leaflet map unavailable (offline mode). Table & filters remain fully functional.</div>';
          return;
        }}
        map = L.map("india-map", {{ scrollWheelZoom: true }}).setView([22.5937, 78.9629], 5);
        L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
          attribution: "&copy; OpenStreetMap contributors",
          maxZoom: 18,
        }}).addTo(map);
        markersLayer = L.layerGroup().addTo(map);
      }}

      function updateMap(filtered) {{
        const remoteCount = countBy(filtered, j => j.city === "Remote/Unknown");
        document.getElementById("remote-summary").textContent = `Remote/Unknown in filter: ${{remoteCount}}`;
        if (!map || !markersLayer) return;
        markersLayer.clearLayers();

        const groups = {{}};
        for (const j of filtered) {{
          const city = j.city || "Remote/Unknown";
          if (!groups[city]) groups[city] = [];
          groups[city].push(j);
        }}

        Object.entries(groups).forEach(([city, items]) => {{
          const coords = COORDS[city] || COORDS["Remote/Unknown"];
          if (!coords) return;
          const applied = countBy(items, x => x.status === "APPLIED_EMAIL" || x.status === "APPLIED_FORM");
          const manual = countBy(items, x => x.status === "MANUAL_REVIEW" || x.status === "NEEDS_CAPTCHA");
          const bad = countBy(items, x => x.is_bounced || x.status === "ERROR" || x.status === "QA_REJECTED");

          let color = "#38bdf8";
          if (applied > 0) color = "#22c55e";
          else if (manual > 0) color = "#f59e0b";
          else if (bad > 0) color = "#ef4444";

          const radius = Math.min(26, Math.max(7, 6 + Math.sqrt(items.length) * 2.1));
          const topCompanies = [...new Set(items.map(x => x.company || x.role).filter(Boolean))].slice(0, 6);
          const popup = `
            <div style="font-size:12px; color:#0f172a; min-width:170px;">
              <strong>${{esc(city)}}</strong> — ${{items.length}} job(s)<br/>
              Applied: ${{applied}} | Manual/CAPTCHA: ${{manual}} | Error/Bounced: ${{bad}}
              ${{topCompanies.length ? `<hr style="margin:6px 0;"/><div style="max-height:110px; overflow:auto;">${{topCompanies.map(c => "• " + esc(c)).join("<br/>")}}</div>` : ""}}
            </div>
          `;
          L.circleMarker(coords, {{
            radius,
            color,
            fillColor: color,
            fillOpacity: city === "Remote/Unknown" ? 0.3 : 0.65,
            weight: 2,
          }})
            .bindPopup(popup)
            .addTo(markersLayer);
        }});
      }}

      function getFiltered() {{
        const q = state.search.trim().toLowerCase();
        const out = JOBS.filter(j => {{
          if (state.status && j.status !== state.status) return false;
          if (state.tier && String(j.tier) !== state.tier) return false;
          if (state.city && j.city !== state.city) return false;
          if (state.dateFrom && j.date_key && j.date_key < state.dateFrom) return false;
          if (state.dateTo && j.date_key && j.date_key > state.dateTo) return false;
          if (state.hideBad && (j.is_bounced || j.status === "SKIPPED")) return false;
          if (q) {{
            const hay = `${{j.company}} ${{j.role}} ${{j.hr_email}} ${{j.url}} ${{j.city}} ${{j.reason}}`.toLowerCase();
            if (!hay.includes(q)) return false;
          }}
          return true;
        }});

        const dir = state.sortDir === "asc" ? 1 : -1;
        out.sort((a, b) => {{
          const av = String(a[state.sortKey] ?? "").toLowerCase();
          const bv = String(b[state.sortKey] ?? "").toLowerCase();
          if (av < bv) return -1 * dir;
          if (av > bv) return 1 * dir;
          return (a.id - b.id) * dir;
        }});
        return out;
      }}

      function renderTable(filtered) {{
        const total = filtered.length;
        const totalPages = Math.max(1, Math.ceil(total / state.pageSize));
        if (state.page > totalPages) state.page = totalPages;
        const start = (state.page - 1) * state.pageSize;
        const slice = filtered.slice(start, start + state.pageSize);

        document.getElementById("table-count").textContent = `Showing ${{slice.length}} of ${{total}} filtered jobs (total ${{JOBS.length}})`;
        document.getElementById("page-info").textContent = `Page ${{state.page}} / ${{totalPages}}`;
        document.getElementById("btn-prev").disabled = state.page <= 1;
        document.getElementById("btn-next").disabled = state.page >= totalPages;

        const tbody = document.getElementById("jobs-tbody");
        if (!slice.length) {{
          tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:22px; color:#94a3b8;">No matching jobs found.</td></tr>';
          return;
        }}
        tbody.innerHTML = slice.map(j => {{
          const contact = [];
          if (j.hr_email) contact.push(`<a href="mailto:${{esc(j.hr_email)}}">${{esc(j.hr_email)}}</a>`);
          if (j.url) {{
            const shortUrl = j.url.length > 42 ? j.url.slice(0, 42) + "…" : j.url;
            contact.push(`<a href="${{esc(j.url)}}" target="_blank" rel="noopener noreferrer">${{esc(shortUrl)}}</a>`);
          }}
          const proofHtml = j.proof ? `<a href="${{esc(j.proof)}}" target="_blank" rel="noopener noreferrer">View</a>` : "—";
          return `
            <tr>
              <td style="white-space:nowrap;">${{esc(j.date_ist)}}</td>
              <td><strong>${{esc(j.company || "—")}}</strong><div class="muted" style="font-size:11px;">#${{j.id}} • ${{esc(j.source)}}</div></td>
              <td>${{esc(j.role || "—")}}</td>
              <td style="white-space:nowrap;">${{esc(j.city)}}<div class="muted" style="font-size:11px;">Tier ${{j.tier}}</div></td>
              <td>
                <span class="badge st-${{esc(j.status)}}">${{esc(j.status)}}</span>
                ${{j.is_bounced ? '<div><span class="bounced-tag">BOUNCED</span></div>' : ""}}
              </td>
              <td>${{esc(j.method)}}</td>
              <td>${{contact.join("<br/>") || "—"}}</td>
              <td class="muted">${{esc(j.reason || "—")}}</td>
              <td>${{proofHtml}}</td>
            </tr>
          `;
        }}).join("");
      }}

      function renderStaticTables() {{
        document.getElementById("runs-summary").textContent = `Recent Pipeline Runs (${{RUNS.length}})`;
        document.getElementById("runs-tbody").innerHTML = RUNS.map(r => `
          <tr>
            <td>${{esc(r.id)}}</td>
            <td>${{esc(r.run_date)}}</td>
            <td>${{esc(r.found)}}</td>
            <td>${{esc(r.qa_approved)}}</td>
            <td>${{esc(r.qa_rejected)}}</td>
            <td>${{esc(r.applied_email)}}</td>
            <td>${{esc(r.applied_form)}}</td>
            <td>${{esc(r.manual_review ?? 0)}}</td>
            <td>${{esc(r.needs_captcha)}}</td>
            <td>${{esc(r.errors)}}</td>
          </tr>
        `).join("") || '<tr><td colspan="10" class="muted">No runs recorded.</td></tr>';

        document.getElementById("invalid-summary").textContent = `Bounced / Invalid Emails (${{INVALID.length}})`;
        document.getElementById("invalid-tbody").innerHTML = INVALID.map(i => `
          <tr>
            <td>${{esc(i.email)}}</td>
            <td>${{esc(i.company_domain)}}</td>
            <td>${{esc(i.reason)}}</td>
            <td>${{esc(i.detected_at_ist)}}</td>
          </tr>
        `).join("") || '<tr><td colspan="4" class="muted">No invalid/bounced emails recorded.</td></tr>';
      }}

      function syncChips() {{
        document.querySelectorAll(".chip").forEach(btn => {{
          btn.classList.toggle("active", (btn.dataset.chip || "") === state.status);
        }});
      }}

      function render() {{
        syncChips();
        const filtered = getFiltered();
        updateMap(filtered);
        renderTable(filtered);
      }}

      function exportCsv() {{
        const filtered = getFiltered();
        const headers = ["id", "date_ist", "company", "role", "city", "tier", "status", "method", "hr_email", "url", "reason", "is_bounced", "proof"];
        const csvCell = (v) => `"${{String(v ?? "").replace(/"/g, '""')}}"`;
        const rows = [headers.join(",")].concat(
          filtered.map(j => headers.map(h => csvCell(j[h])).join(","))
        );
        const blob = new Blob([rows.join("\\n")], {{ type: "text/csv;charset=utf-8;" }});
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `auto_apply_filtered_${{new Date().toISOString().slice(0, 10)}}.csv`;
        a.click();
        URL.revokeObjectURL(a.href);
      }}

      // Wire controls
      document.getElementById("f-search").addEventListener("input", (e) => {{ state.search = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-status").addEventListener("change", (e) => {{ state.status = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-tier").addEventListener("change", (e) => {{ state.tier = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-city").addEventListener("change", (e) => {{ state.city = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-from").addEventListener("change", (e) => {{ state.dateFrom = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-to").addEventListener("change", (e) => {{ state.dateTo = e.target.value; state.page = 1; render(); }});
      document.getElementById("f-hide-bad").addEventListener("change", (e) => {{ state.hideBad = e.target.checked; state.page = 1; render(); }});
      document.getElementById("f-pagesize").addEventListener("change", (e) => {{ state.pageSize = Number(e.target.value) || 50; state.page = 1; render(); }});
      document.getElementById("btn-prev").addEventListener("click", () => {{ if (state.page > 1) {{ state.page -= 1; renderTable(getFiltered()); }} }});
      document.getElementById("btn-next").addEventListener("click", () => {{ state.page += 1; renderTable(getFiltered()); }});
      document.getElementById("btn-export").addEventListener("click", exportCsv);
      document.getElementById("btn-reset").addEventListener("click", () => {{
        state.search = ""; state.status = ""; state.tier = ""; state.city = "";
        state.dateFrom = ""; state.dateTo = ""; state.hideBad = false; state.page = 1;
        document.getElementById("f-search").value = "";
        document.getElementById("f-status").value = "";
        document.getElementById("f-tier").value = "";
        document.getElementById("f-city").value = "";
        document.getElementById("f-from").value = "";
        document.getElementById("f-to").value = "";
        document.getElementById("f-hide-bad").checked = false;
        render();
      }});

      document.querySelectorAll("thead th[data-sort]").forEach(th => {{
        th.addEventListener("click", () => {{
          const key = th.dataset.sort;
          if (state.sortKey === key) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
          else {{ state.sortKey = key; state.sortDir = key === "date_ist" ? "desc" : "asc"; }}
          renderTable(getFiltered());
        }});
      }});

      renderKPIs();
      populateDropdowns();
      initMap();
      renderStaticTables();
      render();
    }})();
  </script>
</body>
</html>
"""


def generate_dashboard(
    db_path: Path | None = None,
    output_path: Path | None = None,
    proofs_dir: Path | None = None,
) -> Path:
    base_dir = Path(__file__).resolve().parent
    resolved_db = db_path or (base_dir / "state.db")
    resolved_proofs = proofs_dir or (base_dir / "proofs")
    resolved_out = output_path or (base_dir / "exports" / "dashboard.html")

    payload = _load_db_data(resolved_db, resolved_proofs)
    html_text = _render_html(payload)

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(html_text, encoding="utf-8")
    return resolved_out


if __name__ == "__main__":
    out = generate_dashboard()
    print(f"Dashboard generated: {out}")
