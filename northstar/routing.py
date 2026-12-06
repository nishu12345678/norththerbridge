"""Who does a case go to? Always a named, ACTIVE person, worked out from staff records.

Rules name a role ("QA", "OPS_LEAD", "FINANCE" ...). This module turns the role into people
for the customer's jurisdiction on the given date. Someone on leave is never chosen, and the
cover comes from the records, not from a memo: move the clock past the leave date and the
original person is back.
"""

from __future__ import annotations

from datetime import date

from northstar import config
from northstar.graph.build_graph import LEAVE_UNTIL, availability_on
from northstar.tools import data_client

QUEUE = {  # route role -> ERP escalation queue name
    "QA": "QA", "COMPLIANCE": "Compliance", "FINANCE": "Finance", "CARRIER_CLAIMS": "Finance",
    "OPS_LEAD": "Ops Lead", "VP": "Ops Lead", "SECURITY": "Compliance",
}


def staff_on(as_of: date | None = None) -> list[dict]:
    as_of = as_of or config.AS_OF
    out = []
    for s in data_client.list_staff()["staff"]:
        person = dict(s)
        person["availability"] = availability_on(s["staff_id"], s["availability_status"], as_of)
        person["jurisdiction"] = s["primary_hub"][:2]
        person["back_on"] = str(LEAVE_UNTIL[s["staff_id"]]) if s["staff_id"] in LEAVE_UNTIL and person["availability"] != "ACTIVE" else ""
        out.append(person)
    return out


def _pick(people: list[dict], jurisdiction: str, hub: str = "") -> list[dict]:
    active = [p for p in people if p["availability"] == "ACTIVE"]
    local = [p for p in active if p["jurisdiction"] == jurisdiction]
    pool = local or active                      # no one in the region: fall back to another region
    return sorted(pool, key=lambda p: (p["primary_hub"] != hub, p["staff_id"]))


def resolve(role: str, jurisdiction: str, hub: str = "", as_of: date | None = None) -> list[dict]:
    """People for a route role. May return more than one (for example EU compliance)."""
    staff = staff_on(as_of)
    by_role = lambda r: [p for p in staff if p["role"] == r]  # noqa: E731
    if role == "QA":
        return _pick(by_role("QA_Qualified_Person"), jurisdiction, hub)[:1]
    if role == "OPS_LEAD":
        return _pick(by_role("Ops_Team_Lead"), jurisdiction, hub)[:1]
    if role == "FINANCE":
        return _pick(by_role("Finance_Controller"), jurisdiction, hub)[:1]
    if role == "CARRIER_CLAIMS":
        return _pick(by_role("Carrier_Claims_Specialist"), jurisdiction, hub)[:1]
    if role == "VP":
        return _pick(by_role("VP_Operations"), jurisdiction, hub)[:1]
    if role == "SECURITY":
        return _pick(by_role("Compliance_Officer"), jurisdiction, hub)[:1]
    if role == "COMPLIANCE":      # licence and controlled-product matters: whoever holds the override right locally
        local = [p for p in staff if p["can_approve_controlled_override"] and p["availability"] == "ACTIVE"
                 and p["jurisdiction"] == jurisdiction]
        return sorted(local, key=lambda p: p["staff_id"]) or _pick(by_role("Compliance_Officer"), jurisdiction, hub)[:1]
    return []


APPROVAL_ROLE = {  # approval role named by a rule -> staff role in the records
    "Tier1_Support_Agent": "Tier1_Support_Agent", "Ops_Team_Lead": "Ops_Team_Lead",
    "Finance_Controller": "Finance_Controller", "VP_Operations": "VP_Operations",
}


def approvers(approval_roles: list[str], jurisdiction: str, hub: str = "", as_of: date | None = None) -> list[dict]:
    """The named people who can approve a preview, one per required role."""
    staff = staff_on(as_of)
    out = []
    for role in approval_roles:
        pool = _pick([p for p in staff if p["role"] == APPROVAL_ROLE.get(role, role)], jurisdiction, hub)
        if pool:
            out.append(pool[0])
    return out


def brief(person: dict) -> dict:
    return {"staff_id": person["staff_id"], "name": person["full_name"], "role": person["role"], "hub": person["primary_hub"]}


def directory(jurisdiction: str, as_of: date | None = None) -> list[dict]:
    """Who is who for a region today, for 'who handles this?' questions."""
    return [{**brief(p), "availability": p["availability"], "back_after": p["back_on"],
             "max_credit_approval_usd": p["max_credit_approval_usd"]}
            for p in staff_on(as_of) if p["jurisdiction"] == jurisdiction or p["role"] in ("VP_Operations", "Carrier_Claims_Specialist")]
