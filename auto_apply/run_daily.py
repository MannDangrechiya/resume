from __future__ import annotations

import argparse
import logging

from agents import ManagerAgent
from config import BASE_DIR, get_settings
from run_lock import LockAlreadyHeldError, single_instance_lock

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily multi-agent job discovery & application pipeline.")
    parser.add_argument("--dry-run", action="store_true", help="Run full pipeline without sending emails or submitting forms.")
    parser.add_argument("--discover-only", action="store_true", help="Only discover and store new jobs.")
    parser.add_argument(
        "--mode",
        choices=["discover-only", "verify-only", "prepare", "sync-gmail", "full"],
        default="full",
        help="Safe operational mode (default: full; approval gate remains enforced).",
    )
    parser.add_argument("--limit", type=int, default=None, help="Override max applications for this run.")
    parser.add_argument(
        "--target-new-qualified",
        type=int,
        default=None,
        help="Bounded MAX discovery mode: stop after finding N new unique qualified vacancies.",
    )
    parser.add_argument("--max-cycles", type=int, default=5, help="Max source-rotation cycles for --target-new-qualified.")
    parser.add_argument("--max-runtime-minutes", type=float, default=10.0, help="Max runtime budget in minutes for --target-new-qualified.")
    parser.add_argument(
        "--max-source-attempts",
        type=int,
        default=None,
        help="Max source/board attempts for --target-new-qualified (default: 80; note: redirects/Keka may issue >1 HTTP call per attempt).",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=80,
        help="Deprecated alias for --max-source-attempts (counts source/board attempts, not raw HTTP requests).",
    )
    parser.add_argument("--career-sites-per-cycle", type=int, default=8, help="Official career sites per cycle for --target-new-qualified.")
    parser.add_argument("--max-career-sites", type=int, default=40, help="Total official career sites budget for --target-new-qualified.")
    parser.add_argument(
        "--prepare-qualified",
        action="store_true",
        help="Optional incremental preparation (draft + QA + PENDING approval only; never executes) in --target-new-qualified mode.",
    )
    args = parser.parse_args()

    lock_path = BASE_DIR / ".auto_apply.lock"
    try:
        with single_instance_lock(lock_path):
            settings = get_settings()
            if args.mode == "verify-only":
                from company_registry import enrich_registry_batch
                from db import get_discovery_coverage_stats, init_db
                from source_recovery import run_staged_source_recovery

                init_db(settings.db_path)
                batch_res = enrich_registry_batch(settings.db_path, limit=args.limit or 25, workers=6)
                rec_res = run_staged_source_recovery(settings.db_path, max_companies=min(args.limit or 10, 10))
                cov = get_discovery_coverage_stats(settings.db_path)
                logger.info("Verify-only finished: %s | Recovery: %s | Coverage: %s", batch_res, rec_res, cov)
                return
            if args.mode == "sync-gmail":
                import sync_gmail_applications

                sync_gmail_applications.main([])
                return
            if args.target_new_qualified is not None:
                from max_discovery import run_max_discovery
                import json

                res = run_max_discovery(
                    settings,
                    target_new_qualified=args.target_new_qualified,
                    max_cycles=args.max_cycles,
                    max_runtime_minutes=args.max_runtime_minutes,
                    max_total_requests=(
                        args.max_source_attempts if args.max_source_attempts is not None else args.max_requests
                    ),
                    career_sites_per_cycle=args.career_sites_per_cycle,
                    max_total_career_sites=args.max_career_sites,
                    prepare_incremental=bool(args.prepare_qualified),
                )
                logger.info("MAX discovery finished: %s", json.dumps(res, sort_keys=True))
                return
            discover_only = args.discover_only or args.mode == "discover-only"
            prepare_only = args.mode == "prepare"
            dry_run = args.dry_run
            manager = ManagerAgent(settings)
            manager.run(dry_run=dry_run, discover_only=discover_only, prepare_only=prepare_only, limit=args.limit)
    except LockAlreadyHeldError as exc:
        logger.warning("%s", exc)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
