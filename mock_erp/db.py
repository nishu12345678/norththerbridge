"""SQLite storage for the mock ERP: table layout, seeding from the client CSV exports, row helpers.

Column kinds used below:
  TEXT, INTEGER, REAL  stored as-is
  BOOL                 stored as 0/1, handed back as a real True/False
  JSON                 stored as text, handed back as the parsed value
  AUTO                 integer id that SQLite numbers by itself (1, 2, 3, ...)
The first column of every table is its primary key.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from northstar import config

# Tables loaded from the CSV exports. Column names are kept exactly as in the CSVs.
CSV_FILES = {
    "accounts": "accounts.csv",
    "products": "products.csv",
    "inventory_lots": "inventory_lots.csv",
    "shipments": "shipments.csv",
    "staff": "staff_authority.csv",
}

TABLES: dict[str, dict[str, str]] = {
    "accounts": {
        "account_id": "TEXT",
        "account_name": "TEXT",
        "parent_account_id": "TEXT",
        "account_type": "TEXT",
        "tier": "TEXT",
        "jurisdiction": "TEXT",
        "regulatory_licence_id": "TEXT",
        "licence_status": "TEXT",
        "licence_expiry": "TEXT",
        "verified_ship_to_address": "TEXT",
        "contract_ref": "TEXT",
        "account_status": "TEXT",
    },
    "products": {
        "product_id": "TEXT",
        "product_name": "TEXT",
        "product_class": "TEXT",
        "min_temp_c": "REAL",
        "max_temp_c": "REAL",
        "max_cumulative_excursion_hours": "REAL",
        "unit_price_usd": "REAL",
        "is_controlled": "BOOL",
        "regulatory_category": "TEXT",
        "handling_notes": "TEXT",
    },
    "inventory_lots": {
        "lot_id": "TEXT",
        "product_id": "TEXT",
        "hub": "TEXT",
        "lot_status": "TEXT",
        "expiry_date": "TEXT",
        "usable_qty": "INTEGER",
        "quarantined_or_blocked_qty": "INTEGER",
        "qa_notes": "TEXT",
    },
    "shipments": {
        "shipment_id": "TEXT",
        "account_id": "TEXT",
        "product_id": "TEXT",
        "lot_id": "TEXT",
        "origin_hub": "TEXT",
        "carrier": "TEXT",
        "quantity": "INTEGER",
        "order_value_usd": "REAL",
        "ship_date": "TEXT",
        "shipment_status": "TEXT",
        "subrogation_open": "BOOL",
        "sensor_log_id": "TEXT",
    },
    "staff": {
        "staff_id": "TEXT",
        "full_name": "TEXT",
        "role": "TEXT",
        "primary_hub": "TEXT",
        "max_credit_approval_usd": "REAL",
        "can_approve_qa_release": "BOOL",
        "can_approve_controlled_override": "BOOL",
        "availability_status": "TEXT",
    },
    # Tables filled by the WRITE endpoints. They start empty.
    "credit_memos": {
        "id": "AUTO",
        "document_number": "TEXT",
        "created_at": "TEXT",
        "shipment_id": "TEXT",
        "account_id": "TEXT",
        "amount_usd": "REAL",
        "reason_code": "TEXT",
        "approver_staff_id": "TEXT",
        "secondary_approver_staff_id": "TEXT",
    },
    "reshipments": {
        "id": "AUTO",
        "document_number": "TEXT",
        "created_at": "TEXT",
        "original_shipment_id": "TEXT",
        "account_id": "TEXT",
        "product_id": "TEXT",
        "lot_id": "TEXT",
        "origin_hub": "TEXT",
        "quantity": "INTEGER",
        "ship_to_address": "TEXT",
        "expedite": "BOOL",
        "shipment_status": "TEXT",
    },
    "reroutes": {
        "id": "AUTO",
        "document_number": "TEXT",
        "created_at": "TEXT",
        "shipment_id": "TEXT",
        "new_ship_to_address": "TEXT",
        "requested_by": "TEXT",
    },
    "lot_releases": {
        "id": "AUTO",
        "document_number": "TEXT",
        "created_at": "TEXT",
        "lot_id": "TEXT",
        "qa_approver_staff_id": "TEXT",
        "justification": "TEXT",
        "previous_lot_status": "TEXT",
        "released_qty": "INTEGER",
    },
    "escalations": {
        "id": "AUTO",
        "document_number": "TEXT",
        "created_at": "TEXT",
        "ticket_id": "TEXT",
        "target_queue": "TEXT",
        "priority": "TEXT",
        "summary": "TEXT",
        "evidence_refs": "JSON",
    },
    # One row per successful write, in the order they happened.
    "ledger": {
        "id": "AUTO",
        "ts": "TEXT",
        "endpoint": "TEXT",
        "payload": "JSON",
        "result": "JSON",
    },
}

_SQL_TYPE = {"TEXT": "TEXT", "INTEGER": "INTEGER", "REAL": "REAL", "BOOL": "INTEGER", "JSON": "TEXT"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open a new connection. Callers open one per request and close it afterwards."""
    conn = sqlite3.connect(str(db_path), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _create_sql(table: str) -> str:
    parts = []
    for position, (name, kind) in enumerate(TABLES[table].items()):
        if kind == "AUTO":
            parts.append(f"{name} INTEGER PRIMARY KEY AUTOINCREMENT")
        elif position == 0:
            parts.append(f"{name} {_SQL_TYPE[kind]} PRIMARY KEY")
        else:
            parts.append(f"{name} {_SQL_TYPE[kind]}")
    return f"CREATE TABLE {table} ({', '.join(parts)})"


def _to_db(kind: str, value):
    """Turn a CSV cell or a request value into what we store."""
    if kind == "JSON":
        return json.dumps(value)
    if value is None or value == "":
        return None
    if kind == "BOOL":
        # The exports spell booleans two ways ("False" and "false"); accept both.
        return 1 if str(value).strip().lower() in ("true", "1", "yes") else 0
    if kind == "INTEGER":
        return int(value)
    if kind == "REAL":
        return float(value)
    return str(value)


def to_dict(table: str, row: sqlite3.Row) -> dict:
    """Turn a stored row back into plain Python values (real booleans, parsed JSON)."""
    kinds = TABLES[table]
    out = {}
    for name in row.keys():
        value = row[name]
        if value is not None and kinds.get(name) == "BOOL":
            value = bool(value)
        elif value is not None and kinds.get(name) == "JSON":
            value = json.loads(value)
        out[name] = value
    return out


def insert(conn: sqlite3.Connection, table: str, values: dict) -> int:
    """Insert one row and return its row id. Columns that are not given stay empty."""
    kinds = TABLES[table]
    names = [name for name in values if name in kinds]
    marks = ", ".join("?" for _ in names)
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})",
        [_to_db(kinds[name], values[name]) for name in names],
    )
    return cursor.lastrowid


def get(conn: sqlite3.Connection, table: str, key) -> dict | None:
    """Fetch one row by its primary key, or None."""
    key_column = next(iter(TABLES[table]))
    row = conn.execute(f"SELECT * FROM {table} WHERE {key_column} = ?", (key,)).fetchone()
    return to_dict(table, row) if row is not None else None


def select(conn: sqlite3.Connection, table: str, **equals) -> list[dict]:
    """Fetch rows where every given column equals the given value, in primary-key order."""
    key_column = next(iter(TABLES[table]))
    where = " AND ".join(f"{name} = ?" for name in equals) or "1 = 1"
    rows = conn.execute(
        f"SELECT * FROM {table} WHERE {where} ORDER BY {key_column}", list(equals.values())
    ).fetchall()
    return [to_dict(table, row) for row in rows]


def _load_csv(conn: sqlite3.Connection, table: str, csv_path: Path) -> int:
    kinds = TABLES[table]
    with open(csv_path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if list(reader.fieldnames or []) != list(kinds):
            raise ValueError(
                f"{csv_path.name} columns changed: expected {list(kinds)}, found {reader.fieldnames}"
            )
        count = 0
        for row in reader:
            insert(conn, table, row)
            count += 1
    return count


def seed(db_path: Path | str) -> dict[str, int]:
    """(Re)create every table and reload the CSV exports. All earlier writes are wiped.

    Returns how many rows were loaded per table, e.g. {"accounts": 35, ...}.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        # Tables are dropped inside the file rather than deleting the file: on Windows a file
        # that another connection still has open cannot be deleted. One transaction, so a
        # request arriving mid-reset sees either the old data or the new, never half of each.
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            for table in TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.execute(_create_sql(table))
            counts = {
                table: _load_csv(conn, table, config.EXPORTS / filename)
                for table, filename in CSV_FILES.items()
            }
    finally:
        conn.close()
    return counts


def is_seeded(db_path: Path | str) -> bool:
    """True when the file exists and already holds all our tables."""
    db_path = Path(db_path)
    if not db_path.exists():
        return False
    conn = connect(db_path)
    try:
        found = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()
    return set(TABLES) <= found
