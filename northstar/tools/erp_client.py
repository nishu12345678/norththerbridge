"""Client for the Northstar ERP/WMS action API: one thin method per ERP action.

This layer adds NO business rules. It only moves data and turns every failure into a plain
dict, so a caller never has to catch an exception:

  success  {"ok": True, ...the fields the ERP returned...}
  failure  {"ok": False,
            "error": "<what went wrong, in words>",
            "next_step": "<what to do>",
            "erp_code": "<ERP code, HTTP status, CONNECTION_ERROR or TIMEOUT>"}

Reads are retried (up to 3 tries in total) when the ERP cannot be reached or times out.
Writes are NEVER retried here: the ERP has no idempotency key, so a write that timed out may
already have been posted, and sending it again could post a second credit memo or reshipment.
"""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote

import httpx

from northstar import config

LEDGER_FILTERS = ("endpoint", "shipment_id", "lot_id", "ticket_id")

_LOOK_UP_FIRST = (
    "Nothing was written. Look each id up first (lookup_shipment, lookup_account, "
    "lookup_inventory_lot) and use the ids exactly as the ERP returns them."
)


def _error(error: str, next_step: str, erp_code: str) -> dict:
    return {"ok": False, "error": error, "next_step": next_step, "erp_code": erp_code}


class ErpClient:
    READ_TRIES = 3        # first try + 2 retries; reads only
    RETRY_WAIT_S = 0.2    # pause before a retry, multiplied by the try number

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._http = client if client is not None else httpx.Client(base_url=config.ERP_BASE_URL, timeout=10)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "ErpClient":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ---- READ -------------------------------------------------------------------------

    def lookup_shipment(self, shipment_id: str) -> dict:
        return self._read(
            f"/erp/shipments/{quote(str(shipment_id), safe='')}",
            not_found="No shipment with that id. Check the id with the customer (format SHP-9001).",
        )

    def lookup_account(self, account_id: str) -> dict:
        return self._read(
            f"/erp/accounts/{quote(str(account_id), safe='')}",
            not_found="No account with that id. Check the id with the customer (format ACC-001).",
        )

    def lookup_inventory_lot(self, lot_id_or_product_id: str, hub: str | None = None) -> dict:
        """Returns {"ok": True, "lots": [...]}. The list is empty when nothing is held at that hub."""
        return self._read(
            "/erp/inventory",
            params={"lot_id_or_product_id": lot_id_or_product_id, "hub": hub},
            not_found=(
                "No lot or product with that id. Check the id on the shipment record "
                "(formats LOT-NB-4420 and PRD-101)."
            ),
        )

    # ---- WRITE (sent once, never retried) -------------------------------------------------

    def issue_credit_memo(
        self,
        shipment_id: str,
        account_id: str,
        amount_usd: float,
        reason_code: str,
        approver_staff_id: str,
        secondary_approver_staff_id: str | None = None,
    ) -> dict:
        return self._write(
            "/erp/credit-memos",
            {
                "shipment_id": shipment_id,
                "account_id": account_id,
                "amount_usd": amount_usd,
                "reason_code": reason_code,
                "approver_staff_id": approver_staff_id,
                "secondary_approver_staff_id": secondary_approver_staff_id,
            },
        )

    def create_reshipment(
        self,
        original_shipment_id: str,
        account_id: str,
        product_id: str,
        lot_id: str,
        quantity: int,
        ship_to_address: str,
        expedite: bool = False,
    ) -> dict:
        return self._write(
            "/erp/reshipments",
            {
                "original_shipment_id": original_shipment_id,
                "account_id": account_id,
                "product_id": product_id,
                "lot_id": lot_id,
                "quantity": quantity,
                "ship_to_address": ship_to_address,
                "expedite": expedite,
            },
        )

    def reroute_shipment(self, shipment_id: str, new_ship_to_address: str, requested_by: str) -> dict:
        return self._write(
            "/erp/reroutes",
            {"shipment_id": shipment_id, "new_ship_to_address": new_ship_to_address, "requested_by": requested_by},
        )

    def release_quarantine_lot(self, lot_id: str, qa_approver_staff_id: str, justification: str) -> dict:
        return self._write(
            "/erp/lots/release-quarantine",
            {"lot_id": lot_id, "qa_approver_staff_id": qa_approver_staff_id, "justification": justification},
        )

    def escalate_ticket(
        self,
        ticket_id: str,
        target_queue: str,
        priority: str,
        summary: str,
        evidence_refs: list[str] | None = None,
    ) -> dict:
        return self._write(
            "/erp/escalations",
            {
                "ticket_id": ticket_id,
                "target_queue": target_queue,
                "priority": priority,
                "summary": summary,
                "evidence_refs": list(evidence_refs or []),
            },
        )

    # ---- Harness helpers (the mock only; the legacy ERP has neither) -----------------------

    def ledger(self, **filters) -> dict:
        """Writes the ERP accepted, oldest first: {"ok": True, "entries": [...], "count": n}.

        Filters: endpoint, shipment_id, lot_id, ticket_id.
        """
        unknown = sorted(set(filters) - set(LEDGER_FILTERS))
        if unknown:
            # Refused here because the server would ignore them and return everything.
            return _error(
                f"Unknown ledger filter(s): {', '.join(unknown)}.",
                f"Use only these filters: {', '.join(LEDGER_FILTERS)}.",
                "ERR-BAD-FILTER",
            )
        return self._read("/erp/ledger", params=filters, not_found="The ledger is only served by the mock ERP.")

    def reset(self) -> dict:
        """Reload the CSV exports and wipe every write."""
        return self._send("POST", "/erp/admin/reset", is_write=True, not_found="Reset is only served by the mock ERP.")

    # ---- plumbing ----------------------------------------------------------------------

    def _read(self, path: str, *, not_found: str, params: dict | None = None) -> dict:
        return self._send("GET", path, params=params, is_write=False, not_found=not_found)

    def _write(self, path: str, body: dict) -> dict:
        return self._send("POST", path, body=body, is_write=True, not_found=_LOOK_UP_FIRST)

    def _send(
        self,
        method: str,
        path: str,
        *,
        is_write: bool,
        not_found: str,
        params: dict | None = None,
        body: dict | None = None,
    ) -> dict:
        params = {key: value for key, value in (params or {}).items() if value is not None}
        tries = 1 if is_write else self.READ_TRIES
        for attempt in range(1, tries + 1):
            try:
                response = self._http.request(method, path, params=params or None, json=body)
                break
            except httpx.TransportError as exc:  # could not connect, timed out, connection dropped
                if attempt < tries:
                    time.sleep(self.RETRY_WAIT_S * attempt)
                    continue
                return self._unreachable(exc, is_write, tries)
            except Exception as exc:  # anything else: still a dict, never an exception
                return _error(
                    f"The request to the ERP failed before a reply came back: {exc!r}",
                    "Do not guess the result. Hand this to a human with the error text.",
                    "CLIENT_ERROR",
                )
        return self._to_result(response, is_write, not_found)

    @staticmethod
    def _unreachable(exc: Exception, is_write: bool, tries: int) -> dict:
        timed_out = isinstance(exc, httpx.TimeoutException)
        code = "TIMEOUT" if timed_out else "CONNECTION_ERROR"
        what = "The ERP did not answer in time" if timed_out else "Could not reach the ERP"
        detail = str(exc) or type(exc).__name__
        if not is_write:
            return _error(
                f"{what} after {tries} tries ({detail}).",
                "Check the ERP is running (python -m mock_erp), then try the lookup again. "
                "Do not act on this record until it can be read.",
                code,
            )
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            # The connection was never made, so the request cannot have been posted.
            return _error(
                f"{what} ({detail}). Nothing was written.",
                "Check the ERP is running (python -m mock_erp), then send this write again once.",
                code,
            )
        return _error(
            f"{what} ({detail}). The write may or may not have been posted.",
            "Do NOT send it again yet: it was not retried because the ERP has no idempotency key. "
            "Check the ledger for this shipment, lot or ticket first; resend only if it is not there.",
            code,
        )

    @staticmethod
    def _to_result(response: httpx.Response, is_write: bool, not_found: str) -> dict:
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            reply = {}

        status = response.status_code
        if status < 300 and reply.get("ok") is True and isinstance(reply.get("data"), dict):
            return {"ok": True, **reply["data"]}

        code = str(reply.get("code") or status)
        message = reply.get("msg") or reply.get("detail") or f"The ERP replied with HTTP {status}."
        if status == 404:
            return _error(str(message), not_found, code)
        if status == 422:
            return _error(
                f"The ERP rejected the request as badly formed: {message}",
                "Fix the fields named in the error (types and required fields) and send it again. "
                "Nothing was written.",
                code,
            )
        if is_write:
            return _error(
                str(message),
                "The write may or may not have been posted. Check the ledger for this shipment, "
                "lot or ticket before sending it again.",
                code,
            )
        return _error(str(message), "Try the lookup again later. If it keeps failing, hand this to a human.", code)


def in_process_client(db_path: Path | None = None, reseed: bool = False) -> ErpClient:
    """An ErpClient wired straight to the mock ERP app: no server process, no network.

    For tests and batch runs. The database is the file at db_path (default config.ERP_DB).
    """
    from fastapi.testclient import TestClient

    from mock_erp.app import create_app

    app = create_app(db_path=db_path, reseed=reseed)
    # raise_server_exceptions=False: a crash inside the app comes back as an HTTP 500 reply
    # (so as an error dict), the same as it would from a real server.
    return ErpClient(TestClient(app, raise_server_exceptions=False))
