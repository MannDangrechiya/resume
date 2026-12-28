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
    args = parser.parse_args()

    lock_path = BASE_DIR / ".auto_apply.lock"
    try:
        with single_instance_lock(lock_path):
            settings = get_settings()
            if args.mode == "verify-only":
                from company_registry import enrich_registry_batch
                from db import get_discovery_coverage_stats, init_db

                init_db(settings.db_path)
                batch_res = enrich_registry_batch(settings.db_path, limit=args.limit or 25, workers=6)
                cov = get_discovery_coverage_stats(settings.db_path)
                logger.info("Verify-only finished: %s | Coverage: %s", batch_res, cov)
                return
            if args.mode == "sync-gmail":
                import sync_gmail_applications

                sync_gmail_applications.main([])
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
