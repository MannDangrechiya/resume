from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / "browser_profile"
STATUS_FILE = BASE_DIR / "browser_profile_status.json"

PLATFORMS: dict[str, str] = {
    "linkedin": "https://www.linkedin.com/login",
    "naukri": "https://www.naukri.com/nlogin/login",
    "indeed": "https://secure.indeed.com/auth",
    "wellfound": "https://wellfound.com/login",
    "internshala": "https://internshala.com/login/student",
    "cutshort": "https://cutshort.io/login",
}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Open a persistent Chromium profile so you can log in once to job platforms."
    )
    parser.add_argument(
        "platforms",
        nargs="*",
        help=f"Optional subset of platforms ({', '.join(PLATFORMS)}). Default: all.",
    )
    args = parser.parse_args()

    selected = [p.lower() for p in args.platforms] if args.platforms else list(PLATFORMS.keys())
    unknown = [p for p in selected if p not in PLATFORMS]
    if unknown:
        raise SystemExit(f"Unknown platform(s): {', '.join(unknown)}. Valid: {', '.join(PLATFORMS)}")

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Using persistent profile: {PROFILE_DIR}")
    print(f"Opening {len(selected)} login tab(s): {', '.join(selected)}")
    print("Log in directly in the browser window (including OTP/2FA/CAPTCHA).")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            viewport={"width": 1280, "height": 860},
        )
        try:
            first = True
            for name in selected:
                url = PLATFORMS[name]
                if first and context.pages:
                    page = context.pages[0]
                    first = False
                else:
                    page = context.new_page()
                print(f"  -> {name}: {url}")
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:
                    print(f"     (warn) could not finish loading {name}: {exc}")

            input("\nJab sab login complete ho jaye, yaha terminal me Enter dabao to save & close... ")

            # Save non-sensitive status only (domain + cookie count, NEVER cookie values).
            cookies = context.cookies()
            domain_counts: dict[str, int] = {}
            for c in cookies:
                dom = str(c.get("domain") or "").lstrip(".").lower()
                if dom:
                    domain_counts[dom] = domain_counts.get(dom, 0) + 1

            summary = {
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "platforms_opened": selected,
                "cookie_domains": {
                    name: sum(cnt for dom, cnt in domain_counts.items() if name in dom)
                    for name in PLATFORMS
                },
            }
            STATUS_FILE.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            print("\nSession saved locally! Cookie count per platform:")
            for name, cnt in summary["cookie_domains"].items():
                status = "READY" if cnt > 0 else "not logged in"
                print(f"  - {name:12s}: {cnt:3d} cookies ({status})")
        finally:
            context.close()


if __name__ == "__main__":
    main()
