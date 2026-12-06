"""Run the mock ERP.

    python -m mock_erp           serve on the host and port in config.ERP_BASE_URL
    python -m mock_erp --reset   reload the CSV exports (wipes all writes) and exit
"""

from __future__ import annotations

import argparse
from urllib.parse import urlsplit

from mock_erp import db
from mock_erp.app import create_app
from northstar import config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mock_erp", description="Northstar mock ERP/WMS API")
    parser.add_argument("--reset", action="store_true", help="reseed the database from the CSV exports and exit")
    args = parser.parse_args(argv)

    if args.reset:
        counts = db.seed(config.ERP_DB)
        loaded = ", ".join(f"{table}={rows}" for table, rows in counts.items())
        print(f"Reseeded {config.ERP_DB} ({loaded}). All earlier writes are gone.")
        return 0

    import uvicorn

    url = urlsplit(config.ERP_BASE_URL)
    uvicorn.run(create_app(), host=url.hostname or "127.0.0.1", port=url.port or 8765)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
