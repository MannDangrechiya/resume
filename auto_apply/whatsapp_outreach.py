from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout, sync_playwright

BASE_DIR = Path(__file__).resolve().parent
RESUME_PDF = (BASE_DIR.parent / "resume" / "Mann_Dangrechiya_Resume_2027.pdf").resolve()
PROFILE_DIR = BASE_DIR / "wa_profile"
STATE_FILE = BASE_DIR / "exports" / "whatsapp_state.json"

CONTACTS: list[dict] = [
    # Tier 1 — Gujarat / Ahmedabad / Gandhinagar IT & Tech Recruiters
    {"id": "brainsmith", "tier": 1, "agency": "BrainSmith Placement", "contact": "Recruitment Team", "phone": "+916351744504"},
    {"id": "prodigy", "tier": 1, "agency": "Prodigy Placement LLP", "contact": "Recruitment Team", "phone": "+918511132197"},
    {"id": "tigihr", "tier": 1, "agency": "TIGI HR", "contact": "Recruitment Team", "phone": "+918511133014"},
    {"id": "placemeright", "tier": 1, "agency": "PlaceMeRight", "contact": "Recruitment Team", "phone": "+919428874173"},
    {"id": "jbplacement", "tier": 1, "agency": "JB Placement", "contact": "Recruitment Team", "phone": "+916355009439"},
    {"id": "manysphere", "tier": 1, "agency": "Manysphere", "contact": "Recruitment Team", "phone": "+919081886060"},
    {"id": "enstead", "tier": 1, "agency": "Enstead Remote Staffing", "contact": "Recruitment Team", "phone": "+919998177752"},
    {"id": "scoutforu", "tier": 1, "agency": "ScoutforU", "contact": "Recruitment Team", "phone": "+919909401741"},
    {"id": "corex", "tier": 1, "agency": "Corex Staffing", "contact": "Recruitment Team", "phone": "+918320775283"},
    {"id": "thehrism", "tier": 1, "agency": "The HRism", "contact": "Recruitment Team", "phone": "+918530350502"},
    {"id": "careerchoice", "tier": 1, "agency": "Career Choice Solution", "contact": "Abhishek Padwal", "phone": "+919768991515"},
    {"id": "spectrum", "tier": 1, "agency": "Spectrum Talent Management", "contact": "Recruitment Team", "phone": "+917065060428"},
    {"id": "oryenza", "tier": 1, "agency": "Oryenza", "contact": "Recruitment Team", "phone": "+918200057027"},
    {"id": "ventora", "tier": 1, "agency": "Ventora Staffing", "contact": "Recruitment Team", "phone": "+917801999708"},
    # Tier 2 — Pan-India / Remote-Friendly IT & Startup Agencies
    {"id": "zensei", "tier": 2, "agency": "Zensei Labs Search", "contact": "Recruitment Team", "phone": "+919066823853"},
    {"id": "binqle", "tier": 2, "agency": "BinQle", "contact": "Recruitment Team", "phone": "+918197848080"},
    {"id": "alpha", "tier": 2, "agency": "Alpha Consultants", "contact": "Recruitment Team", "phone": "+919041996340"},
    {"id": "hirekey", "tier": 2, "agency": "Hirekey", "contact": "Recruitment Team", "phone": "+919910158052"},
    {"id": "perito", "tier": 2, "agency": "Perito", "contact": "Recruitment Team", "phone": "+911204336792"},
    {"id": "recruitinghub", "tier": 2, "agency": "Recruiting Hub", "contact": "Recruitment Team", "phone": "+918147000601"},
    {"id": "hubwork", "tier": 2, "agency": "Hubwork", "contact": "Sridevi V.", "phone": "+919880846330"},
    {"id": "chalky", "tier": 2, "agency": "Chalky Infotech India", "contact": "Recruitment Team", "phone": "+919597770686"},
    {"id": "recruiterwings", "tier": 2, "agency": "Recruiter Wings", "contact": "Recruitment Team", "phone": "+919916037193"},
    {"id": "readytalent", "tier": 2, "agency": "readytalent", "contact": "Ahmed", "phone": "+919880278602"},
    {"id": "antal", "tier": 2, "agency": "Antal International", "contact": "Recruitment Team", "phone": "+919845983879"},
]


def build_message(item: dict) -> str:
    contact = item["contact"]
    greeting = f"Hi {contact.split()[0]}," if contact != "Recruitment Team" else f"Hi {item['agency']} team,"
    loc_line = (
        "Ahmedabad / Gandhinagar / GIFT City / Remote"
        if item["tier"] == 1
        else "Remote India (or open to relocate for the right role)"
    )
    return (
        f"{greeting}\n\n"
        "I'm Mann Dangrechiya, a Flutter / Mobile App Developer (~1 year hands-on experience "
        "across 2 internships, 6 published pub.dev packages scoring 160/160).\n\n"
        f"Looking for Junior Flutter / Dart / Mobile App Developer opportunities ({loc_line}). "
        "Available to join from 1 Jan 2027.\n\n"
        "Portfolio: https://devportfolio.manndangrechiya.workers.dev\n"
        "GitHub: https://github.com/MannDangrechiya\n"
        "LinkedIn: https://linkedin.com/in/mann-dangrechiya-b00276254\n\n"
        "Attached my resume PDF. Let me know if you have any matching openings!\n\n"
        "Thanks,\n"
        "Mann Dangrechiya | +91 8866945433"
    )


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def wait_for_whatsapp_login(page: Page) -> None:
    print("Waiting for WhatsApp Web to load (scan QR code in the browser if prompted)...")
    page.goto("https://web.whatsapp.com", wait_until="domcontentloaded")
    page.wait_for_selector("div#pane-side, div[contenteditable='true'][data-tab]", timeout=180_000)
    print("WhatsApp Web is ready.")


def has_invalid_number_dialog(page: Page) -> bool:
    try:
        text = page.locator("div[role='dialog']").inner_text(timeout=1500)
        return "invalid" in text.lower() or "isn't on whatsapp" in text.lower()
    except Exception:
        return False


def attach_resume_and_caption(page: Page, message: str, auto_send: bool) -> bool:
    # Click the attach ("+" / paperclip) button in the chat composer
    attach_selectors = [
        "button[title='Attach']",
        "div[title='Attach']",
        "span[data-icon='plus']",
        "span[data-icon='plus-rounded']",
        "span[data-icon='clip']",
    ]
    clicked = False
    for sel in attach_selectors:
        loc = page.locator(sel).first
        try:
            if loc.is_visible(timeout=2000):
                loc.click()
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        print("  [!] Could not find Attach button automatically. Please attach the PDF manually.")
        return False

    # Upload PDF via the document file input (non-image/video input)
    file_input = page.locator("input[type='file'][accept='*'], input[type='file']:not([accept*='image'])").first
    try:
        file_input.set_input_files(str(RESUME_PDF), timeout=10_000)
    except Exception:
        # Fallback: click "Document" menu item with file chooser expectation
        try:
            with page.expect_file_chooser(timeout=8000) as fc_info:
                page.get_by_text("Document", exact=True).click()
            fc_info.value.set_files(str(RESUME_PDF))
        except Exception as exc:
            print(f"  [!] Failed to attach PDF automatically ({exc}). Please attach it manually.")
            return False

    # Wait for the attachment preview modal caption box
    time.sleep(1.5)
    caption_selectors = [
        "div[contenteditable='true'][aria-label*='caption' i]",
        "div[contenteditable='true'][aria-placeholder*='caption' i]",
        "div[contenteditable='true'][data-tab='10']",
        "div[contenteditable='true'][data-tab='6']",
    ]
    caption_box = None
    for sel in caption_selectors:
        loc = page.locator(sel).last
        try:
            if loc.is_visible(timeout=2000):
                caption_box = loc
                break
        except Exception:
            continue

    if caption_box:
        caption_box.click()
        # Use insert_text so newlines don't prematurely send the message
        for idx, line in enumerate(message.split("\n")):
            if idx > 0:
                page.keyboard.press("Shift+Enter")
            if line:
                page.keyboard.insert_text(line)
    else:
        print("  [!] Caption box not found; PDF is attached. Paste message manually if needed.")

    if auto_send:
        time.sleep(1.0)
        send_selectors = [
            "div[role='button'][aria-label='Send']",
            "button[aria-label='Send']",
            "span[data-icon='send']",
            "span[data-icon='wds-ic-send-filled']",
        ]
        for sel in send_selectors:
            btn = page.locator(sel).last
            try:
                if btn.is_visible(timeout=2000):
                    btn.click()
                    time.sleep(2.0)
                    return True
            except Exception:
                continue
        page.keyboard.press("Enter")
        time.sleep(2.0)

    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="WhatsApp Web HR outreach helper with auto CV attach.")
    parser.add_argument("--tier", choices=["1", "2", "all"], default="1", help="Which contact tier to run (default: 1)")
    parser.add_argument("--limit", type=int, default=8, help="Max contacts to process this run (default: 8)")
    parser.add_argument("--auto-send", action="store_true", help="Automatically click Send after attaching PDF (adds delays)")
    parser.add_argument("--min-delay", type=int, default=45, help="Min seconds between auto-sends (default: 45)")
    parser.add_argument("--max-delay", type=int, default=90, help="Max seconds between auto-sends (default: 90)")
    parser.add_argument("--dry-run", action="store_true", help="Print queue and messages without opening browser")
    parser.add_argument("--reset-state", action="store_true", help="Clear saved progress before running")
    args = parser.parse_args()

    if not RESUME_PDF.exists():
        print(f"ERROR: Resume PDF not found at {RESUME_PDF}")
        return 1

    if args.reset_state and STATE_FILE.exists():
        STATE_FILE.unlink()

    state = load_state()
    pending = [
        c for c in CONTACTS
        if (args.tier == "all" or str(c["tier"]) == args.tier)
        and state.get(c["id"], {}).get("status") not in {"sent", "invalid_number"}
    ]

    batch = pending[: max(0, args.limit)]
    print(f"Resume PDF : {RESUME_PDF}")
    print(f"Tier       : {args.tier} | Pending: {len(pending)} | This batch: {len(batch)}")
    print(f"Mode       : {'AUTO-SEND (delayed)' if args.auto_send else 'DRAFT-ONLY (you hit Send)'}")

    if not batch:
        print("No pending contacts left for this tier.")
        return 0

    if args.dry_run:
        for i, item in enumerate(batch, 1):
            print(f"\n--- [{i}/{len(batch)}] Tier {item['tier']} | {item['agency']} ({item['phone']}) ---")
            print(build_message(item))
        return 0

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        launch_kwargs = dict(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            no_viewport=True,
            args=["--start-maximized"],
        )
        try:
            context = p.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        wait_for_whatsapp_login(page)

        for idx, item in enumerate(batch, 1):
            digits = "".join(ch for ch in item["phone"] if ch.isdigit())
            msg = build_message(item)
            print(f"\n[{idx}/{len(batch)}] Opening {item['agency']} ({item['phone']})...")

            # Don't pass ?text= in auto-attach flow so message goes as the PDF caption (single clean message)
            page.goto(f"https://web.whatsapp.com/send?phone={digits}", wait_until="domcontentloaded")
            try:
                page.wait_for_selector("#main footer div[contenteditable='true'], div[role='dialog']", timeout=45_000)
            except PlaywrightTimeout:
                print("  [!] Timed out loading chat. Skipping for now.")
                continue

            time.sleep(2.0)
            if has_invalid_number_dialog(page):
                print("  [!] Number not on WhatsApp / invalid. Marking as invalid_number.")
                state[item["id"]] = {"status": "invalid_number", "ts": datetime.now().isoformat(timespec="seconds")}
                save_state(state)
                continue

            ok = attach_resume_and_caption(page, msg, auto_send=args.auto_send)

            if args.auto_send:
                if ok:
                    state[item["id"]] = {"status": "sent", "ts": datetime.now().isoformat(timespec="seconds")}
                    save_state(state)
                    print("  [OK] Sent with PDF attached.")
                if idx < len(batch):
                    delay = random.randint(args.min_delay, max(args.min_delay, args.max_delay))
                    print(f"  Waiting {delay}s before next contact...")
                    time.sleep(delay)
            else:
                ans = input("  Check WhatsApp & hit Send yourself. Press [Enter] to mark sent & continue, [s] to skip, [q] to quit: ").strip().lower()
                if ans == "q":
                    print("Stopping early. Progress saved.")
                    break
                if ans != "s":
                    state[item["id"]] = {"status": "sent", "ts": datetime.now().isoformat(timespec="seconds")}
                    save_state(state)
                else:
                    print("  Skipped (kept pending).")

        context.close()

    print("\nDone. State saved to:", STATE_FILE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
