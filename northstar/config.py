"""Settings for the Northstar pilot. Every path, date, model and limit lives here.

Values can be overridden with environment variables (or a .env file in the repo root).
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

try:  # .env is optional
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except Exception:  # pragma: no cover
    pass

ROOT = Path(__file__).resolve().parent.parent
CLIENT_DATA = ROOT / "client_data"
EXPORTS = CLIENT_DATA / "structured_exports"
POLICIES = CLIENT_DATA / "policies_and_sops"
TICKETS_DIR = CLIENT_DATA / "incoming_tickets"
TICKETS_FILE = TICKETS_DIR / "tickets_sample_inbox.jsonl"

RUNTIME = ROOT / "runtime"            # databases and scratch files (not committed)
RUNS = Path(os.environ.get("NORTHSTAR_RUNS", str(ROOT / "runs")))   # one decision record per ticket
GRAPH_DIR = ROOT / "northstar" / "graph"

# "Today". The client data is a snapshot taken on 2026-12-01 and every ticket is dated that day,
# so the pilot uses that date by default. Change NORTHSTAR_AS_OF to move the clock.
AS_OF = date.fromisoformat(os.environ.get("NORTHSTAR_AS_OF", "2026-12-01"))

# Models. The model is a setting, not a design decision: the bar is the eval suite.
MODEL_SMALL = os.environ.get("NORTHSTAR_MODEL_SMALL", "claude-haiku-5-5")
MODEL_STRONG = os.environ.get("NORTHSTAR_MODEL_STRONG", "claude-sonnet-5-5")
MODEL_JUDGE = os.environ.get("NORTHSTAR_MODEL_JUDGE", "claude-sonnet-5-5")

# Mock ERP (the local stand-in for Northstar's legacy ERP/WMS API).
ERP_BASE_URL = os.environ.get("NORTHSTAR_ERP_URL", "http://127.0.0.1:8765")
ERP_DB = Path(os.environ.get("NORTHSTAR_ERP_DB", str(RUNTIME / "erp.sqlite")))

# Spend guard for eval runs, in US dollars.
BUDGET_USD = float(os.environ.get("NORTHSTAR_BUDGET_USD", "10"))

# Version labels written on every trace, so "which change did it?" has an answer.
VERSIONS = {
    "prompt": "p1",
    "rules": "r1",
    "facts": "snapshot-2026-12-01",
    "register": "k1",
    "tools": "t1",
}

AGENT_NAME = "northstar-ops-assistant"
SERVICE_NAME = "northstar-pilot"
