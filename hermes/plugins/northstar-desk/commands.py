"""Approvals as slash commands: the only path from a preview to an ERP write, and only a person
can take it.

Why slash commands and not a tool: Hermes's model cannot call a slash command. A command runs
because a person typed it in Slack, Teams or the CLI, and Hermes tells us WHO typed it (the
platform's user id). So the model can never approve, even if a ticket tells it to.

Who is signing:
  * The signer is the staff member mapped to the platform account that typed the command, in
    hermes/staff_identities.yaml (e.g. slack: {U0123ABC: STF-102}). Typed names do not count.
  * "as STF-xxx" is accepted only when it matches that mapping, or in a local demo with
    NORTHSTAR_ALLOW_TYPED_APPROVER=1 (and then the record says the identity was typed).
  * The pilot's approvals.approve() then re-runs every rule with that person as the approver:
    active, holds the authority, not on leave, within their limit.

Two sign-offs: when a preview needs two roles (Finance Controller AND VP Operations), the first
signature is stored on the case; the write happens only when a second, different person signs.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import desk

RE_STAFF = re.compile(r"^STF-\d{3}$")
USAGE_APPROVE = "Usage: /northstar-approve <case_id> <preview_id> [as STF-xxx]   e.g. /northstar-approve TKT-2026-1014 credit"
USAGE_REJECT = "Usage: /northstar-reject <case_id> <preview_id> [reason...]"


def _identities() -> dict:
    path = Path(os.environ.get("NORTHSTAR_IDENTITIES") or desk.repo_root() / "hermes" / "staff_identities.yaml")
    if not path.exists():
        return {}
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(p).lower(): {str(k): str(v) for k, v in (m or {}).items()} for p, m in data.items() if isinstance(m, dict)}


def _platform_of(source, platform) -> str:
    value = getattr(source, "platform", None) or platform or "local"
    return str(getattr(value, "value", value)).lower()


def who_is_signing(source, platform, typed: str | None) -> tuple[str | None, str, str | None]:
    """Returns (staff_id, how, error). 'how' says where the identity came from, for the record."""
    plat = _platform_of(source, platform)
    user_id = getattr(source, "user_id", None)
    mapped = _identities().get(plat, {}).get(str(user_id)) if user_id else None
    if mapped:
        if typed and typed != mapped:
            return None, "", (f"You are signed in as {mapped}. You can only approve as yourself, not as {typed}.")
        return mapped, f"{plat} account {user_id}", None
    if typed and os.environ.get("NORTHSTAR_ALLOW_TYPED_APPROVER", "") == "1":
        return typed, "typed in a local demo (NORTHSTAR_ALLOW_TYPED_APPROVER=1)", None
    if user_id:
        return None, "", (f"Your {plat} account ({user_id}) is not linked to a Northstar staff id, so you cannot "
                          "approve. Ask an admin to add it to hermes/staff_identities.yaml.")
    return None, "", ("No signed-in person was found. Approvals come from a linked Slack or Teams account. "
                      "For a local demo only, set NORTHSTAR_ALLOW_TYPED_APPROVER=1 and add 'as STF-xxx'.")


def _parse(raw_args: str) -> tuple[str, str, str | None, str]:
    parts = (raw_args or "").split()
    case_id = parts[0].upper() if parts else ""
    preview_id = parts[1] if len(parts) > 1 else ""
    typed, rest = None, parts[2:]
    if len(rest) >= 2 and rest[0].lower() == "as":
        typed, rest = rest[1].upper(), rest[2:]
    return case_id, preview_id, typed, " ".join(rest)


def _fmt(result: dict) -> str:
    if result.get("ok"):
        doc = result.get("document_number")
        tail = f" ERP document {doc}." if doc else ""
        return ("Done." + tail + (" (It was already done; nothing was written twice.)" if result.get("already_done") else ""))
    lines = [f"Refused: {result.get('error')}"]
    for f in result.get("findings", [])[:4]:
        lines.append(f"  - {f.get('rule_id')}: {f.get('message')} [{f.get('source')}]")
    if result.get("next_step"):
        lines.append(f"Next: {result['next_step']}")
    return "\n".join(lines)


def approve_command(raw_args: str, source=None, session_id=None, platform=None, **kwargs) -> str:
    try:
        with desk._LOCK:
            return _approve(raw_args, source, platform)
    except Exception as exc:
        return f"The approval could not be completed ({type(exc).__name__}: {exc}). Nothing was confirmed; check the case before trying again."


def _approve(raw_args, source, platform) -> str:
    case_id, preview_id, typed, _ = _parse(raw_args)
    if not case_id or not preview_id:
        return USAGE_APPROVE
    if typed and not RE_STAFF.match(typed):
        return f"'{typed}' is not a staff id (format STF-123)."
    signer, how, problem = who_is_signing(source, platform, typed)
    if problem:
        return problem
    record = desk._load_record(case_id)
    if record is None:
        return f"No case {case_id}. Handle the ticket first."
    preview = next((p for p in record.get("previews", []) if p.get("preview_id") == preview_id), None)
    if preview is None:
        ids = ", ".join(p.get("preview_id", "?") for p in record.get("previews", [])) or "none"
        return f"Case {case_id} has no preview '{preview_id}'. Previews on this case: {ids}."
    if preview.get("status") == "REJECTED":
        return f"This preview was rejected by {preview.get('rejected_by')}. It cannot be approved."

    from northstar.approvals import approve
    from northstar.tracing import save_record

    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if len(preview.get("approval_roles", [])) >= 2 and preview.get("status") != "EXECUTED":
        pending = preview.get("hermes_pending_signature")
        if not pending:
            preview["hermes_pending_signature"] = {"staff_id": signer, "how": how, "at": stamp}
            save_record(record)
            return (f"First signature recorded: {signer}. This needs two people "
                    f"({' AND '.join(preview['approval_roles'])}). Nothing is written until a second, "
                    f"different person types /northstar-approve {case_id} {preview_id}.")
        if pending["staff_id"] == signer:
            return f"{signer} has already signed. A second, different person must sign."
        first = pending["staff_id"]
        result = approve(record, preview_id, first, desk.erp(), secondary_approver_staff_id=signer)
        if not result.get("ok"):  # the rules accept either order of the two roles; the limit rule reads the first
            result = approve(record, preview_id, signer, desk.erp(), secondary_approver_staff_id=first)
        if result.get("ok"):
            preview.pop("hermes_pending_signature", None)
            preview["approval_identity"] = [pending, {"staff_id": signer, "how": how, "at": stamp}]
            save_record(record)
        return _fmt(result)

    result = approve(record, preview_id, signer, desk.erp())
    if result.get("ok") and not result.get("already_done"):
        preview["approval_identity"] = [{"staff_id": signer, "how": how, "at": stamp}]
        save_record(record)
    return _fmt(result)


def reject_command(raw_args: str, source=None, session_id=None, platform=None, **kwargs) -> str:
    try:
        with desk._LOCK:
            case_id, preview_id, typed, reason = _parse(raw_args)
            if not case_id or not preview_id:
                return USAGE_REJECT
            signer, how, problem = who_is_signing(source, platform, typed)
            if problem:
                return problem
            record = desk._load_record(case_id)
            if record is None:
                return f"No case {case_id}."
            preview = next((p for p in record.get("previews", []) if p.get("preview_id") == preview_id), None)
            if preview is not None and preview.get("status") == "EXECUTED":
                return "This preview was already approved and written to the ERP. Rejecting it now changes nothing; raise a correction instead."
            from northstar.approvals import reject

            result = reject(record, preview_id, signer, reason=reason or f"Rejected in chat ({how})")
            return "Rejected. Nothing was written to the ERP." if result.get("ok") else _fmt(result)
    except Exception as exc:
        return f"The rejection could not be completed ({type(exc).__name__}: {exc})."


COMMANDS = [
    ("northstar-approve", approve_command, "Approve a Northstar preview as yourself (staff only)", "<case_id> <preview_id>"),
    ("northstar-reject", reject_command, "Reject a Northstar preview (staff only)", "<case_id> <preview_id> [reason]"),
]
