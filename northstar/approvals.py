"""The approval path: the only way an ERP write (other than an escalation) can happen.

A preview becomes an action only when a NAMED staff member approves it, and then only if the
rule check passes again with that person recorded as the approver. The check looks at staff
records: the person must exist, be active, and hold the authority the rules require. A claim
in an email, a different role, or someone on leave is refused.

Writes are also made safe to repeat. The legacy ERP has no idempotency key, so before writing
we look in its ledger for the same action on the same shipment, and return that instead of
writing twice.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from northstar import config
from northstar.guard.check import Action, check
from northstar.tools.erp_client import ErpClient
from northstar.tracing import save_record


def _live(erp: ErpClient, shipment_id: str) -> dict:
    ledger = erp.ledger(shipment_id=shipment_id)
    entries = ledger.get("entries", []) if ledger.get("ok") else []
    credits = [e for e in entries if e["endpoint"] == "issue_credit_memo"]
    return {
        "prior_credits_usd": float(sum(Decimal(str(e["payload"].get("amount_usd", 0))) for e in credits)),
        "has_replacement": any(e["endpoint"] == "create_reshipment" for e in entries),
    }


def _already_done(erp: ErpClient, preview: dict, marker: str) -> dict | None:
    fields, endpoint = preview["fields"], preview["erp_action"]
    ledger = erp.ledger(shipment_id=fields.get("onShipment", ""), endpoint=endpoint)
    for entry in ledger.get("entries", []) if ledger.get("ok") else []:
        payload = entry["payload"]
        same = (
            (endpoint == "issue_credit_memo" and payload.get("reason_code") == marker)
            or (endpoint == "create_reshipment" and payload.get("lot_id") == fields.get("fromLot")
                and int(payload.get("quantity", -1)) == int(fields.get("quantity", -2)))
            or (endpoint == "reroute_shipment" and payload.get("new_ship_to_address") == fields.get("newShipToAddress"))
        )
        if same:
            return entry["result"]
    return None


def approve(record: dict, preview_id: str, approver_staff_id: str, erp: ErpClient, *,
            secondary_approver_staff_id: str | None = None, as_of: date | None = None, save: bool = True) -> dict:
    """Approve one preview. Returns {"ok": True, "document_number": ...} or the error contract."""
    as_of = as_of or date.fromisoformat(record.get("as_of") or str(config.AS_OF))
    preview = next((p for p in record.get("previews", []) if p["preview_id"] == preview_id), None)
    if preview is None:
        return {"ok": False, "error": f"No preview '{preview_id}' on this case.", "next_step": "Open the case and pick one of its previews."}
    if preview.get("status") == "EXECUTED":
        return {"ok": True, "already_done": True, "document_number": preview.get("document_number"),
                "note": "This preview was already approved and executed; nothing was written again."}

    marker = f"TICKET:{record['ticket_id']}:{preview_id}"
    earlier = _already_done(erp, preview, marker)
    if earlier:        # the write landed before (a lost reply, a second screen): do not write again
        preview.update({"status": "EXECUTED", "document_number": earlier.get("document_number")})
        return {"ok": True, "already_done": True, "document_number": earlier.get("document_number"),
                "note": "The ERP ledger already holds this action; nothing was written again."}

    fields = dict(preview["fields"])
    fields["approver"] = approver_staff_id
    if secondary_approver_staff_id:
        fields["secondaryApprover"] = secondary_approver_staff_id
    shipment_id = fields.get("onShipment", "")
    report = check([Action(preview["action_type"], fields, id=preview_id)], as_of=as_of,
                   live={shipment_id: _live(erp, shipment_id)} if shipment_id else None)
    stoppers = [f for f in report.findings if f.severity in ("block", "needs_approval")]
    if stoppers:
        refusal = {
            "ok": False, "error": stoppers[0].message,
            "next_step": "Choose an approver who is active and holds the authority this action needs, or escalate.",
            "findings": [{"rule_id": f.rule_id, "message": f.message, "source": f.source} for f in stoppers],
        }
        preview.setdefault("refused_approvals", []).append(
            {"by": approver_staff_id, "secondary": secondary_approver_staff_id, "rules": [f.rule_id for f in stoppers],
             "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        if save:
            save_record(record)
        return refusal

    account_id = record.get("facts", {}).get("account", {}).get("account_id", "")
    if preview["erp_action"] == "issue_credit_memo":
        result = erp.issue_credit_memo(shipment_id, account_id, float(fields["amountUsd"]), marker,
                                       approver_staff_id, secondary_approver_staff_id)
    elif preview["erp_action"] == "create_reshipment":
        result = erp.create_reshipment(shipment_id, account_id, fields["ofProduct"], fields["fromLot"], int(fields["quantity"]),
                                       fields["shipToAddress"], bool(fields.get("expedite")))
    elif preview["erp_action"] == "reroute_shipment":
        result = erp.reroute_shipment(shipment_id, fields["newShipToAddress"], approver_staff_id)
    else:
        return {"ok": False, "error": f"The ERP has no action for {preview['action_type']}.",
                "next_step": "This step is done by the named person in the warehouse or finance system."}
    if result.get("ok"):
        preview.update({"status": "EXECUTED", "document_number": result.get("document_number"),
                        "approved_by": [a for a in (approver_staff_id, secondary_approver_staff_id) if a],
                        "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        if save:
            save_record(record)
    return result


def reject(record: dict, preview_id: str, staff_id: str, reason: str = "", save: bool = True) -> dict:
    preview = next((p for p in record.get("previews", []) if p["preview_id"] == preview_id), None)
    if preview is None:
        return {"ok": False, "error": f"No preview '{preview_id}' on this case.", "next_step": "Open the case and pick one of its previews."}
    preview.update({"status": "REJECTED", "rejected_by": staff_id, "reason": reason})
    if save:
        save_record(record)
    return {"ok": True, "status": "REJECTED"}
