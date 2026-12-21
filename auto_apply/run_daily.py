from __future__ import annotations

import argparse
import logging

from agents import ManagerAgent
from config import get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily multi-agent job discovery & application pipeline.")
    parser.add_argument("--dry-run", action="store_true", help="Run full pipeline without sending emails or submitting forms.")
    parser.add_argument("--discover-only", action="store_true", help="Only discover and store new jobs.")
    parser.add_argument("--limit", type=int, default=None, help="Override max applications for this run.")
    args = parser.parse_args()

    settings = get_settings()
    manager = ManagerAgent(settings)
    manager.run(dry_run=args.dry_run, discover_only=args.discover_only, limit=args.limit)


if __name__ == "__main__":
    main()
