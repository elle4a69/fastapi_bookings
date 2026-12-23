"""CLI tool to clone a live tenant into an isolated Lifecycle Simulation Sandbox.

Usage:
    .\.venv\Scripts\python.exe scripts/clone_sandbox_tenant.py \
        --source tori --target tori-sim --name "Tori (Simulation Sandbox)"
"""

from __future__ import annotations

import argparse
from datetime import datetime
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db.database import SessionLocal
from app.services.simulation.sandbox_cloner import clone_tenant_to_sandbox


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Clone a live tenant's static operational configuration into an isolated sandbox tenant."
    )
    parser.add_argument("--source", default="tori", help="Source tenant subdomain (default: tori)")
    parser.add_argument(
        "--target", default="tori-sim", help="Target sandbox subdomain (default: tori-sim)"
    )
    parser.add_argument(
        "--name",
        default="Tori (Simulation Sandbox)",
        help="Display name for the sandbox tenant",
    )
    parser.add_argument(
        "--start-time",
        default=None,
        help="Optional ISO-8601 UTC start timestamp for the virtual clock",
    )
    args = parser.parse_args()

    start_dt = datetime.fromisoformat(args.start_time) if args.start_time else None

    db = SessionLocal()
    try:
        sandbox = clone_tenant_to_sandbox(
            db,
            source_subdomain=args.source,
            target_subdomain=args.target,
            target_name=args.name,
            start_time=start_dt,
        )
        print(
            f"Sandbox tenant ready: id={sandbox.id} subdomain={sandbox.subdomain} "
            f"is_sandbox={sandbox.is_sandbox} timezone={sandbox.timezone}"
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
