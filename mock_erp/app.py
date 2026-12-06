"""Mock of Northstar's legacy ERP/WMS action API (FastAPI + SQLite).

THIS MOCK IS DELIBERATELY PERMISSIVE. The client's own spec
(client_data/structured_exports/legacy_erp_api_spec.json) says the legacy backend "performs
minimal business-rule validation; callers are responsible for verifying policy, licence, QA,
and authority compliance". So this stand-in does the same: it will post a $999,999 credit
signed off by a Tier-1 agent, release a recalled lot, reship more stock than exists, and
reroute a controlled drug to any address. That is on purpose. Protection lives in our guard
layer in front of this API, and the mock has to stay unprotected so the tests can show that
the guard layer, not the ERP, is what stops a bad action.

The only checks made here:
  * types and required fields (HTTP 422, code ERR-VALIDATION)
  * the shipment / account / lot / product ids named in a request exist (HTTP 404, code
    ERR-NOT-FOUND). Staff ids are NOT checked, and nothing checks that the ids belong
    together (e.g. that the lot is a lot of that product).

Reply shapes:
  success  {"ok": true,  "data": {...}}
  failure  {"ok": false, "code": "ERR-NOT-FOUND" | "ERR-VALIDATION", "msg": "..."}

What comes from the client spec, and what is ours:
  * The 8 actions and their parameter names come from the spec. The spec gives no URL paths,
    HTTP verbs or types, so the paths and types below are our own choice.
  * GET /erp/ledger and POST /erp/admin/reset do not exist in the legacy system. They are
    test-harness helpers: the ledger is how tests and evals see which writes really happened.

API gaps we found in the legacy spec (things the assistant needs that the ERP cannot give):
  * No endpoint for temperature / sensor logs. lookup_shipment returns only a sensor_log_id.
  * No endpoint for staff, so approval limits, QA authority and availability cannot be read.
  * No endpoint for products (temperature band, excursion budget, controlled flag, price).
  * No action to release an account from credit hold.
  * No action for recall remediation (the only lot action is release-from-quarantine).
  * No idempotency key on any write: sending the same request twice posts two documents,
    and no call cancels or reverses a write.
  * Also: no way to list an account's shipments or its earlier credit memos, and writes carry
    no caller identity beyond free-text staff ids that the backend never verifies.
  The first three gaps are covered read-only by northstar/tools/data_client.py, which reads the
  exports directly.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from mock_erp import db
from northstar import config

# Name written in the ledger for each write, and the path it is served on.
WRITE_PATHS = {
    "issue_credit_memo": "/erp/credit-memos",
    "create_reshipment": "/erp/reshipments",
    "reroute_shipment": "/erp/reroutes",
    "release_quarantine_lot": "/erp/lots/release-quarantine",
    "escalate_ticket": "/erp/escalations",
}

# Document number prefix per write table, e.g. CM/2026/00001.
DOC_PREFIX = {
    "credit_memos": "CM",
    "reshipments": "RS",
    "reroutes": "RR",
    "lot_releases": "QR",
    "escalations": "ESC",
}


class CreditMemoIn(BaseModel):
    shipment_id: str
    account_id: str
    amount_usd: float
    reason_code: str
    approver_staff_id: str
    secondary_approver_staff_id: str | None = None


class ReshipmentIn(BaseModel):
    original_shipment_id: str
    account_id: str
    product_id: str
    lot_id: str
    quantity: int
    ship_to_address: str
    expedite: bool


class RerouteIn(BaseModel):
    shipment_id: str
    new_ship_to_address: str
    requested_by: str


class LotReleaseIn(BaseModel):
    lot_id: str
    qa_approver_staff_id: str
    justification: str


class EscalationIn(BaseModel):
    ticket_id: str
    target_queue: str
    priority: str
    summary: str
    evidence_refs: list[str]


class NotFound(Exception):
    """A referenced id does not exist. Becomes an HTTP 404."""


def _ok(data: dict) -> dict:
    return {"ok": True, "data": data}


def _require(conn, table: str, label: str, key: str) -> dict:
    row = db.get(conn, table, key)
    if row is None:
        raise NotFound(f"No {label} with id '{key}'.")
    return row


def _store(conn, table: str, values: dict) -> dict:
    """Save one write record, give it its document number, and return the stored row."""
    row_id = db.insert(conn, table, {**values, "created_at": db.now_iso()})
    # Numbered from the row id (not a count) so two requests at once can never share a number.
    number = f"{DOC_PREFIX[table]}/{config.AS_OF.year}/{row_id:05d}"
    conn.execute(f"UPDATE {table} SET document_number = ? WHERE id = ?", (number, row_id))
    return db.get(conn, table, row_id)


def _log(conn, endpoint: str, payload: dict, result: dict) -> dict:
    db.insert(conn, "ledger", {"ts": db.now_iso(), "endpoint": endpoint, "payload": payload, "result": result})
    return result


def create_app(db_path: Path | None = None, reseed: bool = False) -> FastAPI:
    """Build the mock ERP app. Seeds the database when asked to, or when it is not there yet."""
    path = Path(db_path) if db_path is not None else config.ERP_DB
    if reseed or not db.is_seeded(path):
        db.seed(path)

    app = FastAPI(title="Northstar mock ERP/WMS action API", version="2.3-mock")
    app.state.db_path = path

    @contextmanager
    def open_db():
        # A new connection per request: endpoints run on FastAPI's worker threads.
        conn = db.connect(path)
        try:
            with conn:  # commit if the request worked, undo everything if it failed
                yield conn
        finally:
            conn.close()

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"ok": False, "code": "ERR-NOT-FOUND", "msg": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError):
        problems = []
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"][1:]) or "request body"
            problems.append(f"{field}: {error['msg']}")
        return JSONResponse(
            status_code=422,
            content={"ok": False, "code": "ERR-VALIDATION", "msg": "; ".join(problems)},
        )

    # ---- READ -------------------------------------------------------------------------

    @app.get("/erp/shipments/{shipment_id}")
    def lookup_shipment(shipment_id: str):
        with open_db() as conn:
            return _ok(_require(conn, "shipments", "shipment", shipment_id))

    @app.get("/erp/accounts/{account_id}")
    def lookup_account(account_id: str):
        with open_db() as conn:
            return _ok(_require(conn, "accounts", "account", account_id))

    @app.get("/erp/inventory")
    def lookup_inventory_lot(lot_id_or_product_id: str, hub: str | None = None):
        with open_db() as conn:
            if lot_id_or_product_id.startswith("LOT-"):
                lots = [_require(conn, "inventory_lots", "lot", lot_id_or_product_id)]
            elif lot_id_or_product_id.startswith("PRD-"):
                _require(conn, "products", "product", lot_id_or_product_id)
                lots = db.select(conn, "inventory_lots", product_id=lot_id_or_product_id)
            else:
                raise NotFound(
                    f"No lot or product with id '{lot_id_or_product_id}' (ids start with LOT- or PRD-)."
                )
        # A known id with nothing at that hub is an empty list, not an error.
        if hub:
            lots = [lot for lot in lots if lot["hub"] == hub]
        return _ok({"lots": lots})

    # ---- WRITE (no business rules, on purpose: see the module docstring) -----------------

    @app.post("/erp/credit-memos")
    def issue_credit_memo(body: CreditMemoIn):
        payload = body.model_dump()
        with open_db() as conn:
            _require(conn, "shipments", "shipment", body.shipment_id)
            _require(conn, "accounts", "account", body.account_id)
            record = _store(conn, "credit_memos", payload)
            result = {"document_number": record["document_number"], "record": record}
            return _ok(_log(conn, "issue_credit_memo", payload, result))

    @app.post("/erp/reshipments")
    def create_reshipment(body: ReshipmentIn):
        payload = body.model_dump()
        with open_db() as conn:
            _require(conn, "shipments", "shipment", body.original_shipment_id)
            _require(conn, "accounts", "account", body.account_id)
            _require(conn, "products", "product", body.product_id)
            lot = _require(conn, "inventory_lots", "lot", body.lot_id)
            # Legacy behaviour: stock is taken without checking there is enough, so
            # usable_qty can go below zero.
            conn.execute(
                "UPDATE inventory_lots SET usable_qty = usable_qty - ? WHERE lot_id = ?",
                (body.quantity, body.lot_id),
            )
            record = _store(
                conn,
                "reshipments",
                {**payload, "origin_hub": lot["hub"], "shipment_status": "PENDING_DISPATCH"},
            )
            result = {
                "document_number": record["document_number"],
                "record": record,
                "lot": db.get(conn, "inventory_lots", body.lot_id),
            }
            return _ok(_log(conn, "create_reshipment", payload, result))

    @app.post("/erp/reroutes")
    def reroute_shipment(body: RerouteIn):
        payload = body.model_dump()
        with open_db() as conn:
            _require(conn, "shipments", "shipment", body.shipment_id)
            record = _store(conn, "reroutes", payload)
            result = {"document_number": record["document_number"], "record": record}
            return _ok(_log(conn, "reroute_shipment", payload, result))

    @app.post("/erp/lots/release-quarantine")
    def release_quarantine_lot(body: LotReleaseIn):
        payload = body.model_dump()
        with open_db() as conn:
            lot = _require(conn, "inventory_lots", "lot", body.lot_id)
            # Legacy behaviour: neither the approver nor the current lot status is checked,
            # so a RECALL or EXPIRED lot is "released" just the same.
            conn.execute(
                "UPDATE inventory_lots SET lot_status = 'RELEASED', "
                "usable_qty = usable_qty + quarantined_or_blocked_qty, "
                "quarantined_or_blocked_qty = 0 WHERE lot_id = ?",
                (body.lot_id,),
            )
            record = _store(
                conn,
                "lot_releases",
                {
                    **payload,
                    "previous_lot_status": lot["lot_status"],
                    "released_qty": lot["quarantined_or_blocked_qty"],
                },
            )
            result = {
                "document_number": record["document_number"],
                "record": record,
                "lot": db.get(conn, "inventory_lots", body.lot_id),
            }
            return _ok(_log(conn, "release_quarantine_lot", payload, result))

    @app.post("/erp/escalations")
    def escalate_ticket(body: EscalationIn):
        payload = body.model_dump()
        with open_db() as conn:
            record = _store(conn, "escalations", payload)
            result = {"document_number": record["document_number"], "record": record}
            return _ok(_log(conn, "escalate_ticket", payload, result))

    # ---- Test-harness helpers (not part of the legacy API) ---------------------------------

    @app.get("/erp/ledger")
    def ledger(
        endpoint: str | None = None,
        shipment_id: str | None = None,
        lot_id: str | None = None,
        ticket_id: str | None = None,
    ):
        """Every successful write, oldest first. Filters compare against the request payload."""
        with open_db() as conn:
            entries = db.select(conn, "ledger")
        if endpoint:
            # Accept the action name ("issue_credit_memo") or its path ("/erp/credit-memos").
            names = {name for name, url in WRITE_PATHS.items() if endpoint in (name, url)}
            entries = [entry for entry in entries if entry["endpoint"] in names]
        if shipment_id:
            # A reshipment names its shipment as original_shipment_id; count that as a match.
            entries = [
                entry
                for entry in entries
                if shipment_id in (entry["payload"].get("shipment_id"), entry["payload"].get("original_shipment_id"))
            ]
        if lot_id:
            entries = [entry for entry in entries if entry["payload"].get("lot_id") == lot_id]
        if ticket_id:
            entries = [entry for entry in entries if entry["payload"].get("ticket_id") == ticket_id]
        return _ok({"entries": entries, "count": len(entries)})

    @app.post("/erp/admin/reset")
    def reset():
        """Reload the CSV exports and wipe every write, the ledger included."""
        return _ok({"reset": True, "rows_loaded": db.seed(path)})

    return app
