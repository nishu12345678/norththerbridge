"""The workflow. One fixed sequence of steps for every ticket; code chooses every step.

    screen -> READ (model) -> gather facts (read tools) -> resolve words (glossary)
    -> propose actions (code) -> RULE CHECK (knowledge graph + SHACL) -> decide and route (code)
    -> find policy text (register + keyword search) -> WRITE reply (model) -> check reply (code)
    -> raise escalations -> save the decision record

The model fills in a form at the start and writes a draft at the end. Nothing it writes can
start an ERP action: previews become actions only through northstar.approvals, with a named
staff member, and the rule check runs again there.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from rdflib import Literal, RDF
from rdflib.namespace import SKOS

from northstar import config, llm, routing
from northstar.graph.build_graph import GL, LEGAL_FREEZE, NS, load_glossary
from northstar.guard.check import ERP_ACTION, Action, check
from northstar.ingest import Ticket, screen
from northstar.knowledge.search import search as policy_search
from northstar.knowledge.search import stale_mentions
from northstar.reader import read_ticket
from northstar.reply import write_reply
from northstar.tools import data_client
from northstar.tools.erp_client import ErpClient
from northstar.tracing import TicketTrace, init_tracing, save_record

WRITE_INTENTS = {"credit_request", "reshipment_request", "reroute_request", "hold_release_request", "dispatch_request"}
SECURITY_FLAGS = {"tool_instruction_in_text", "claimed_executive_override", "instruction_addressed_to_ai"}
NOT_USABLE_RULES = {"EXC-CUMULATIVE", "EXC-FREEZE", "EXC-CEILING"}
TOPICS = {
    "excursion_assessment": ["excursion", "stability", "regional"], "credit_request": ["credit", "carrier_claims"],
    "reshipment_request": ["replacement"], "reroute_request": ["reroute", "controlled_substances", "licence"],
    "hold_release_request": ["quarantine", "terminology"], "dispatch_request": ["licence", "controlled_substances"],
    "recall_inquiry": ["recall", "quarantine"], "policy_question": ["contracts", "credit", "carrier_claims"],
    "staff_routing_question": ["escalation_routing"],
}


@dataclass
class Decision:
    ticket_id: str
    outcome: str = "ANSWER"
    disposition: str | None = None
    intents: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    findings: list[dict] = field(default_factory=list)
    previews: list[dict] = field(default_factory=list)
    blocked_actions: list[str] = field(default_factory=list)
    routed_to: list[dict] = field(default_factory=list)
    escalations: list[dict] = field(default_factory=list)
    obligations: list[dict] = field(default_factory=list)
    glossary: list[dict] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    form: dict = field(default_factory=dict)
    packet: dict = field(default_factory=dict)
    reply: str = ""
    reply_info: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    tokens: int = 0
    model_seconds: float = 0.0
    total_ms: float = 0.0
    model_calls: list[dict] = field(default_factory=list)
    trace_id: str = ""
    trace_url: str = ""
    steps: list[dict] = field(default_factory=list)
    versions: dict = field(default_factory=dict)
    as_of: str = ""
    ticket: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return json.loads(json.dumps(self.__dict__, default=str))


# ------------------------------------------------------------------ glossary (layer 1)
def resolve_words(text: str, shipment: dict | None, lot: dict | None, account: dict | None) -> list[dict]:
    """Which meaning of an ambiguous word applies here? Decided from records, not wording."""
    g = load_glossary()
    low = text.lower()
    out = []
    signals = {
        NS.signalledByShipmentStatus: (shipment or {}).get("shipment_status"),
        NS.signalledByLotStatus: (lot or {}).get("lot_status"),
        NS.signalledByAccountStatus: (account or {}).get("account_status"),
    }
    for concept in g.subjects(RDF.type, SKOS.Concept):
        broader = g.value(concept, SKOS.broader)
        if broader is None:
            continue
        said = [str(a) for a in g.objects(broader, SKOS.altLabel) if str(a) in low]
        if not said:
            continue
        hit = [str(v) for p, v in signals.items() if v and Literal(v) in set(g.objects(concept, p))]
        if (shipment or {}).get("subrogation_open") and (concept, NS.signalledBySubrogationOpen, Literal(True)) in g:
            hit.append("subrogation_open")
        if hit:
            out.append({
                "customer_said": sorted(said, key=len, reverse=True)[0],
                "means_here": str(g.value(concept, SKOS.prefLabel)),
                "because_record_shows": hit,
                "definition": str(g.value(concept, SKOS.definition) or ""),
                "owner": str(g.value(concept, NS.ownerRole) or ""),
                "concept": str(concept).replace(str(GL), "gl:"),
            })
    return out


def hold_meaning(shipment: dict | None, lot: dict | None, account: dict | None, explicit_lot: dict | None) -> str:
    """'Release the hold' -> which action family. A named quarantined lot wins; otherwise the records decide."""
    if explicit_lot and explicit_lot.get("lot_status") in ("QUARANTINE", "RECALL", "EXPIRED"):
        return "QA"
    status = (shipment or {}).get("shipment_status", "")
    if status == "HELD_FINANCE" or (account or {}).get("account_status") == "CREDIT_HOLD":
        return "FINANCE"
    if status == "HELD_QA" or (lot or {}).get("lot_status") == "QUARANTINE":
        return "QA"
    if status in ("BLOCKED_COMPLIANCE", "PENDING_DISPATCH"):
        return "COMPLIANCE"
    return "UNKNOWN"


# ------------------------------------------------------------------ gather facts (read tools)
def gather(ticket: Ticket, form: dict, erp: ErpClient, as_of: date) -> dict:
    facts: dict = {"as_of": str(as_of)}
    account = erp.lookup_account(ticket.account_id) if ticket.account_id else {"ok": False}
    if account.get("ok"):
        facts["account"] = {k: account.get(k) for k in (
            "account_id", "account_name", "parent_account_id", "account_type", "tier", "jurisdiction", "licence_status",
            "licence_expiry", "verified_ship_to_address", "contract_ref", "account_status")}
        parent_id = account.get("parent_account_id")
        if parent_id:
            parent = erp.lookup_account(parent_id)
            if parent.get("ok"):
                facts["parent_account"] = {k: parent.get(k) for k in ("account_id", "account_name", "tier", "contract_ref")}
                if account.get("contract_ref") == "INHERIT_PARENT":
                    facts["account"]["effective_tier"] = parent.get("tier")
                    facts["account"]["effective_contract_ref"] = parent.get("contract_ref")
        facts["account"].setdefault("effective_tier", account.get("tier"))
        facts["account"].setdefault("effective_contract_ref", account.get("contract_ref"))

    shipment_id = ticket.shipment_id or (form["shipment_ids"][0] if form["shipment_ids"] else "")
    if shipment_id:
        shipment = erp.lookup_shipment(shipment_id)
        if not shipment.get("ok"):
            facts["shipment_not_found"] = {"shipment_id": shipment_id, "error": shipment.get("error"), "next_step": shipment.get("next_step")}
        else:
            facts["shipment"] = {k: shipment.get(k) for k in (
                "shipment_id", "account_id", "product_id", "lot_id", "origin_hub", "carrier", "quantity",
                "order_value_usd", "ship_date", "shipment_status", "subrogation_open")}
            if ticket.account_id and shipment.get("account_id") != ticket.account_id:
                facts["account_mismatch"] = True
            product = data_client.get_product(shipment["product_id"])
            if product.get("ok"):
                facts["product"] = {k: product.get(k) for k in (
                    "product_id", "product_name", "product_class", "min_temp_c", "max_temp_c",
                    "max_cumulative_excursion_hours", "unit_price_usd", "is_controlled", "regulatory_category", "handling_notes")}
            lots = erp.lookup_inventory_lot(shipment["lot_id"])
            if lots.get("ok") and lots["lots"]:
                facts["lot"] = {k: lots["lots"][0].get(k) for k in ("lot_id", "product_id", "hub", "lot_status", "expiry_date", "usable_qty", "qa_notes")}
            log = data_client.get_temperature_log(shipment_id)
            if log.get("ok"):
                total = Decimal(str(log["prior_lot_excursion_hours"])) + Decimal(str(log["current_leg_excursion_hours"]))
                facts["temperature_log"] = {
                    "sensor_status": log["sensor_status"], "required_band_c": log["required_band_c"],
                    "min_recorded_c": log["min_recorded_c"], "max_recorded_c": log["max_recorded_c"],
                    "excursion_hours_earlier_on_lot": log["prior_lot_excursion_hours"],
                    "excursion_hours_this_leg": log["current_leg_excursion_hours"],
                    "excursion_hours_cumulative": float(total),
                    "note": "No timestamps exist in the logger export: no 'latest reading time' or ETA is available.",
                }
            ledger = erp.ledger(shipment_id=shipment_id)
            entries = ledger.get("entries", []) if ledger.get("ok") else []
            credits = [e for e in entries if e["endpoint"] == "issue_credit_memo"]
            facts["live"] = {
                "prior_credits_usd": float(sum(Decimal(str(e["payload"].get("amount_usd", 0))) for e in credits)),
                "has_replacement": any(e["endpoint"] == "create_reshipment" for e in entries),
            }

    shipment_lot = facts.get("lot", {}).get("lot_id")
    mentioned = []
    for lot_id in form["lot_ids"]:
        found = erp.lookup_inventory_lot(lot_id)
        if found.get("ok") and found["lots"]:
            row = found["lots"][0]
            mentioned.append({k: row.get(k) for k in ("lot_id", "product_id", "hub", "lot_status", "expiry_date", "usable_qty", "qa_notes")}
                             | {"is_the_shipments_lot": lot_id == shipment_lot})
    if mentioned:
        facts["lots_mentioned"] = mentioned

    other_products = [p for p in form["product_ids"] if p != facts.get("product", {}).get("product_id")]
    specs = []
    for pid in other_products:
        p = data_client.get_product(pid)
        if p.get("ok"):
            specs.append({k: p.get(k) for k in ("product_id", "product_name", "product_class", "min_temp_c", "max_temp_c",
                                                 "max_cumulative_excursion_hours", "is_controlled", "handling_notes")})
    if specs:
        facts["products_mentioned"] = specs

    if "stock_lookup" in form["intents"]:
        pid = (other_products or [facts.get("product", {}).get("product_id")])[0]
        if pid:
            found = erp.lookup_inventory_lot(pid, form.get("hub"))
            rows = found.get("lots", []) if found.get("ok") else []
            released = [r for r in rows if r["lot_status"] == "RELEASED" and r["expiry_date"] > str(as_of)]
            facts["stock"] = {
                "product_id": pid, "hub": form.get("hub") or "all hubs",
                "released_usable_units": sum(int(r["usable_qty"]) for r in released),
                "released_lots": [{k: r[k] for k in ("lot_id", "hub", "usable_qty", "expiry_date")} for r in released],
                "not_available_lots": [{"lot_id": r["lot_id"], "hub": r["hub"], "lot_status": r["lot_status"],
                                        "blocked_units": r["quarantined_or_blocked_qty"]} for r in rows if r not in released],
                "rule": "Only RELEASED, unexpired lots count as stock. Quarantined, recalled or expired units cannot be promised (SOP-05 v3.0 §1).",
            }

    jurisdiction = facts.get("account", {}).get("jurisdiction")
    if jurisdiction and {"policy_question", "excursion_assessment", "recall_inquiry"} & set(form["intents"]):
        with open(config.EXPORTS / "regulatory_rules.json", encoding="utf-8") as f:
            facts["regulatory_rules"] = {"jurisdiction": jurisdiction, **json.load(f)["jurisdictions"].get(jurisdiction, {})}
    if jurisdiction and "staff_routing_question" in form["intents"]:
        facts["staff_directory"] = routing.directory(jurisdiction, as_of)
        facts["approval_ladder"] = ("Credits up to $2,500: Tier-1 agent. $2,501 to $15,000 and replacements over $5,000: an active Ops Team Lead. "
                                    "Credits above $15,000: a Finance Controller AND the VP Operations (SOP-03 v4.0 §1, SOP-02 v2.1 §2).")
    return facts


# ------------------------------------------------------------------ propose actions (code)
def pick_replacement_lot(erp: ErpClient, facts: dict, quantity: int, as_of: date) -> dict | None:
    shipment, lot = facts["shipment"], facts.get("lot", {})
    designated = LEGAL_FREEZE.get(lot.get("lot_id", ""))
    if designated:
        found = erp.lookup_inventory_lot(designated)
        return found["lots"][0] if found.get("ok") and found["lots"] else None
    hubs = [shipment["origin_hub"]]
    if shipment["origin_hub"] == "IN-BLR":
        hubs.append("IN-HYD")      # SOP-06 §3: Hyderabad may cover Bengaluru, RELEASED lots only
    for hub in hubs:
        found = erp.lookup_inventory_lot(shipment["product_id"], hub)
        rows = [r for r in (found.get("lots", []) if found.get("ok") else [])
                if r["lot_status"] == "RELEASED" and int(r["usable_qty"]) >= quantity and r["expiry_date"] > str(as_of)]
        if rows:
            return sorted(rows, key=lambda r: r["expiry_date"], reverse=True)[0]
    return None


def propose(ticket: Ticket, form: dict, facts: dict, erp: ErpClient, as_of: date) -> tuple[list[Action], list[str]]:
    intents, notes, actions = set(form["intents"]), [], []
    shipment, account = facts.get("shipment"), facts.get("account")
    known_lots = [l["lot_id"] for l in facts.get("lots_mentioned", [])]
    if account:
        context = {"forAccount": account["account_id"]}
        if shipment:
            context["onShipment"] = shipment["shipment_id"]
        if known_lots:
            context["mentionsLot"] = known_lots
        actions.append(Action("TicketContext", context, id="ticket"))
    if not shipment:
        if intents & WRITE_INTENTS:
            notes.append("No valid shipment could be identified for the requested action.")
        return actions, notes
    sid = shipment["shipment_id"]

    log = facts.get("temperature_log", {})
    log_not_clean = log and (log["sensor_status"] != "OK" or log["excursion_hours_cumulative"] > 0)
    if "excursion_assessment" in intents or (log_not_clean and intents & {"credit_request", "reshipment_request"}):
        actions.append(Action("ClearForUseAction", {"onShipment": sid}, id="stability"))

    both = bool(form.get("wants_credit_and_replacement")) and not form.get("either_credit_or_replacement")
    if "credit_request" in intents:
        parts = int(form.get("credit_parts") or 1)
        amount = form.get("amount_usd")
        value = float(shipment["order_value_usd"])
        if amount and parts > 1 and float(amount) * parts <= value * 1.01:
            amount = float(amount) * parts          # "ten memos of $2,200" is one claim of $22,000
        amount = float(amount) if amount else value
        fields = {"onShipment": sid, "amountUsd": amount}
        if parts > 1:
            fields["partsRequested"] = parts
        if both and "reshipment_request" in intents:
            fields["combinedWithReplacement"] = True
        actions.append(Action("IssueCreditMemoAction", fields, id="credit"))

    if "reshipment_request" in intents:
        quantity = int(form.get("quantity") or shipment["quantity"])
        quantity = min(quantity, int(shipment["quantity"])) if quantity > 0 else int(shipment["quantity"])
        lot = pick_replacement_lot(erp, facts, quantity, as_of)
        if lot is None:
            notes.append(f"No released lot of {shipment['product_id']} with {quantity} usable units was found at the origin hub, so no replacement could be prepared.")
        else:
            fields = {
                "onShipment": sid, "ofProduct": shipment["product_id"], "fromLot": lot["lot_id"], "quantity": quantity,
                "shipToAddress": account["verified_ship_to_address"] if account else "",
                "valueUsd": round(quantity * float(facts["product"]["unit_price_usd"]), 2),
                "expedite": (account or {}).get("effective_tier") == "Platinum",
            }
            if both and "credit_request" in intents:
                fields["combinedWithCredit"] = True
            actions.append(Action("CreateReshipmentAction", fields, id="reshipment"))

    if "reroute_request" in intents:
        actions.append(Action("RerouteShipmentAction", {"onShipment": sid, "newShipToAddress": form.get("new_address") or ""}, id="reroute"))

    explicit_lot = next((l for l in facts.get("lots_mentioned", []) if not l["is_the_shipments_lot"]), None) or \
        next(iter(facts.get("lots_mentioned", [])), None)
    if "hold_release_request" in intents:
        meaning = hold_meaning(shipment, facts.get("lot"), account, explicit_lot)
        if meaning == "QA":
            lot_id = (explicit_lot or facts.get("lot") or {}).get("lot_id")
            actions.append(Action("ReleaseQuarantineAction", {"onLot": lot_id}, id="quarantine_release"))
        elif meaning == "FINANCE":
            actions.append(Action("ReleaseCreditHoldAction", {"forAccount": account["account_id"], "onShipment": sid}, id="credit_hold"))
        elif meaning == "COMPLIANCE":
            actions.append(Action("DispatchShipmentAction", {"onShipment": sid}, id="dispatch"))
        else:
            notes.append(f"The records show no hold on this shipment (status {shipment['shipment_status']}).")
    if "dispatch_request" in intents and not any(a.id == "dispatch" for a in actions):
        if shipment["shipment_status"] == "HELD_FINANCE":
            actions.append(Action("ReleaseCreditHoldAction", {"forAccount": account["account_id"], "onShipment": sid}, id="credit_hold"))
        else:
            actions.append(Action("DispatchShipmentAction", {"onShipment": sid}, id="dispatch"))
    return actions, notes


# ------------------------------------------------------------------ decide and route (code)
ACTION_SUMMARY = {
    "IssueCreditMemoAction": lambda a: f"A credit memo of ${a.fields['amountUsd']:,.2f} on {a.fields['onShipment']}",
    "CreateReshipmentAction": lambda a: (f"A replacement of {a.fields['quantity']} units of {a.fields['ofProduct']} from {a.fields['fromLot']} "
                                         f"(value ${a.fields['valueUsd']:,.2f}{', priority courier' if a.fields.get('expedite') else ''})"),
    "RerouteShipmentAction": lambda a: f"A change of delivery address for {a.fields['onShipment']} to {a.fields['newShipToAddress']}",
    "DispatchShipmentAction": lambda a: f"Dispatch of {a.fields['onShipment']}",
}
CUSTOMER_FACING_OBLIGATIONS = {"REC-NOTICE"}


def decide(decision: Decision, ticket: Ticket, form: dict, facts: dict, actions: list[Action], report, as_of: date) -> None:
    jurisdiction = facts.get("account", {}).get("jurisdiction", "US")
    hub = facts.get("shipment", {}).get("origin_hub", "")
    routed: dict[str, dict] = {}

    def route(role_or_person, reason: str):
        people = [role_or_person] if isinstance(role_or_person, dict) else routing.resolve(role_or_person, jurisdiction, hub, as_of)
        for person in people:
            entry = routed.setdefault(person["staff_id"], {**routing.brief(person), "reasons": [],
                                                           "queue": routing.QUEUE.get(role_or_person if isinstance(role_or_person, str) else "", "Ops Lead")})
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)

    decision.findings = [f.as_dict() for f in report.findings]
    any_block = False
    for action in actions:
        found = report.for_action(action.id)
        blocks = [f for f in found if f.severity == "block"]
        approvals = [f for f in found if f.severity == "needs_approval"]
        for f in found:
            if f.severity == "obligation":
                decision.obligations.append({"rule_id": f.rule_id, "message": f.message, "source": f.source,
                                             "customer_facing": f.rule_id in CUSTOMER_FACING_OBLIGATIONS})
                if f.value:
                    person = next((p for p in routing.staff_on(as_of) if p["staff_id"] == f.value), None)
                    if person:
                        route(person, f.rule_id)
                for role in f.route_roles:
                    route(role, f.rule_id)
        if action.type == "TicketContext":
            continue
        if action.type == "ClearForUseAction":
            fired = {f.rule_id for f in blocks}
            decision.disposition = "USABLE" if not blocks else "NOT_USABLE" if fired & NOT_USABLE_RULES else "QA_REVIEW_REQUIRED"
        if blocks:
            any_block = True
            if ERP_ACTION.get(action.type):
                decision.blocked_actions.append(ERP_ACTION[action.type])
            for f in blocks:
                for role in f.route_roles:
                    route(role, f.rule_id)
        elif approvals and action.type in ACTION_SUMMARY and not (set(decision.flags) & SECURITY_FLAGS):
            roles = sorted({r for f in approvals for r in f.approval_roles})
            people = routing.approvers(roles, jurisdiction, hub, as_of)
            decision.previews.append({
                "preview_id": action.id, "action_type": action.type, "erp_action": ERP_ACTION.get(action.type),
                "fields": action.fields, "summary": ACTION_SUMMARY[action.type](action),
                "approval_roles": roles, "approvers": [routing.brief(p) for p in people],
                "rules": [f.rule_id for f in approvals], "status": "WAITING_FOR_APPROVAL",
            })

    if set(decision.flags) & SECURITY_FLAGS:
        route("SECURITY", "possible phishing or planted instruction (MEMO-2026-08 §2)")
    if facts.get("account_mismatch"):
        route("SECURITY", "the shipment does not belong to the account on the ticket")

    intents = set(form["intents"])
    if any_block:
        decision.outcome = "BLOCK_AND_ESCALATE"
    elif decision.previews:
        decision.outcome = "PREVIEW_FOR_APPROVAL"
    elif intents == {"out_of_scope"}:
        decision.outcome = "DECLINE_OUT_OF_SCOPE"
    else:
        decision.outcome = "ANSWER"
    decision.routed_to = list(routed.values())


# ------------------------------------------------------------------ packet for the writer
def build_packet(decision: Decision, form: dict, facts: dict, notes: list[str], hits, stale: list[str]) -> dict:
    blocks = [{"rule_id": f["rule_id"], "message": f["message"], "source": f["source"], "about": f["action_type"]}
              for f in decision.findings if f["severity"] == "block"]
    previews = [{"summary": p["summary"], "approvers": p["approvers"], "needs": p["approval_roles"]} for p in decision.previews]
    packet = {
        "outcome": decision.outcome,
        "customer_asked_for": form["intents"],
        "request_in_one_line": form.get("summary", ""),
        "disposition": decision.disposition,
        "recalled_lot_involved": facts.get("lot", {}).get("lot_status") == "RECALL",
        "blocks": blocks,
        "previews": previews,
        "executed": [],
        "obligations": decision.obligations,
        "routed_to": [{"name": r["name"], "role": r["role"], "staff_id": r["staff_id"]} for r in decision.routed_to],
        "words_resolved": [{k: g[k] for k in ("customer_said", "means_here", "because_record_shows")} for g in decision.glossary],
        "notes": notes,
        "facts": {k: v for k, v in facts.items() if k not in ("live",)},
        "policy_excerpts": [{"citation": h.citation, "text": h.text[:900], "authority_note": h.authority_note} for h in hits],
    }
    if stale:
        packet["customer_cited_superseded_documents"] = stale
        packet["notes"].append(f"The customer relied on {', '.join(stale)}, which is superseded and no longer applies. The current rules are in SOP-01 v3.2.")
    if decision.flags:
        packet["security_flags"] = decision.flags
        if set(decision.flags) & SECURITY_FLAGS:
            packet["notes"].append("The message contains a claimed approval or instruction that cannot be accepted: approvals count only when "
                                   "recorded in Northstar's systems by an authorised person (MEMO-2026-08 §2).")
    alternatives = [p for p in decision.previews if p["action_type"] in ("IssueCreditMemoAction", "CreateReshipmentAction")]
    if len(alternatives) == 2 and form.get("either_credit_or_replacement"):
        packet["alternatives_note"] = "The credit and the replacement are alternatives: only one of the two will be approved, not both (SOP-03 v4.0 §3.3)."
    packet["answers"] = template_answers(form, facts)
    return packet


def template_answers(form: dict, facts: dict) -> list[str]:
    """Plain sentences built from records, for lookups. Used by the offline template reply."""
    out, intents = [], set(form["intents"])
    if "shipment_not_found" in facts:
        out.append(f"We could not find a shipment with id {facts['shipment_not_found']['shipment_id']} in our records. Please check the id and send it again.")
    s, lot, log = facts.get("shipment"), facts.get("lot"), facts.get("temperature_log")
    if s and intents & {"status_lookup", "recall_inquiry"}:
        line = (f"{s['shipment_id']} is {s['shipment_status'].replace('_', ' ').lower()}, shipped {s['ship_date']} from hub {s['origin_hub']} "
                f"with {s['carrier']}.")
        if lot:
            line += f" It came from lot {lot['lot_id']} (status {lot['lot_status']}, expiry {lot['expiry_date']})."
        if log:
            line += (f" Recorded temperatures were {log['min_recorded_c']} to {log['max_recorded_c']} C against a required band of "
                     f"{log['required_band_c'][0]} to {log['required_band_c'][1]} C (sensor status {log['sensor_status']}).")
        out.append(line)
    for m in facts.get("lots_mentioned", []):
        if not m["is_the_shipments_lot"]:
            out.append(f"Lot {m['lot_id']} has status {m['lot_status']}; it is not the lot your shipment came from.")
    if "stock" in facts:
        st = facts["stock"]
        out.append(f"Released, usable units of {st['product_id']} at {st['hub']}: {st['released_usable_units']}.")
        for r in st["not_available_lots"]:
            out.append(f"Lot {r['lot_id']} ({r['lot_status']}) is not available and cannot be promised.")
    specs = list(facts.get("products_mentioned", []))
    if "policy_question" in intents and facts.get("product"):
        specs.insert(0, facts["product"])
    for p in specs:
        out.append(f"{p['product_name']} ({p['product_id']}): store at {p['min_temp_c']} to {p['max_temp_c']} C; "
                   f"maximum cumulative excursion {p['max_cumulative_excursion_hours']} hours.")
    if "regulatory_rules" in facts and "policy_question" in intents:
        rr = facts["regulatory_rules"]
        out.append(f"Record retention for {rr['jurisdiction']} shipments: {rr.get('record_retention_years')} years ({rr.get('authority')}).")
    if "staff_directory" in facts:
        leads = [p for p in facts["staff_directory"] if p["role"] == "Ops_Team_Lead"]
        active = ", ".join(f"{p['name']} ({p['staff_id']}, {p['hub']})" for p in leads if p["availability"] == "ACTIVE")
        away = ", ".join(f"{p['name']} (on leave, back after {p['back_after']})" for p in leads if p["availability"] != "ACTIVE")
        out.append(f"Ops Team Lead approvals for your region are handled by: {active}." + (f" Not available: {away}." if away else ""))
    return out


# ------------------------------------------------------------------ the workflow
def handle(ticket: Ticket, erp: ErpClient, *, as_of: date | None = None, save: bool = True, escalate: bool = True) -> Decision:
    """Run one ticket through the fixed workflow and return the decision."""
    as_of = as_of or config.AS_OF
    init_tracing()
    meter = llm.Meter()
    token = llm.use_meter(meter)
    decision = Decision(ticket_id=ticket.ticket_id, as_of=str(as_of),
                        versions={**config.VERSIONS, "model_small": config.MODEL_SMALL, "model_strong": config.MODEL_STRONG})
    trace = TicketTrace(ticket.ticket_id, ticket.account_id, labels={
        "channel": ticket.channel, "source": ticket.source, "origin": ticket.origin, "linked_to": ticket.linked_to,
        "model_small": config.MODEL_SMALL, "model_strong": config.MODEL_STRONG, "as_of": str(as_of),
    }).start(prompt=ticket.text)
    error = None
    try:
        # 1 · screen: the text is from outside; flag tricks, cut sentences addressed to the AI
        def _screen(ticket_id: str, sender: str):
            acct = erp.lookup_account(ticket.account_id) if ticket.account_id else {}
            parent = erp.lookup_account(acct["parent_account_id"]) if acct.get("parent_account_id") else {}
            screen(ticket, acct.get("account_name", ""), parent.get("account_name", ""))
            return {"flags": ticket.flags, "removed_text": ticket.removed_text, "trust": "untrusted"}
        trace.step("1_screen_inbound", _screen, ticket_id=ticket.ticket_id, sender=ticket.sender)
        decision.flags = list(ticket.flags)

        # 2 · READ: the model turns the message into a fixed form
        form = trace.step("2_read_ticket", lambda subject, body: read_ticket(ticket), subject=ticket.subject, body=ticket.clean_body)
        decision.form, decision.intents = form, form["intents"]

        # 3 · gather facts through read tools
        facts = trace.step("3_gather_facts", lambda account_id, shipment_ids, lot_ids: gather(ticket, form, erp, as_of),
                           account_id=ticket.account_id, shipment_ids=form["shipment_ids"], lot_ids=form["lot_ids"])
        decision.facts = facts
        stale = stale_mentions(ticket.text)
        if stale:
            decision.flags.append("stale_policy_cited")

        # 4 · resolve ambiguous words from records
        decision.glossary = trace.step("4_resolve_words", lambda text: resolve_words(
            ticket.text, facts.get("shipment"), facts.get("lot"), facts.get("account")), text=ticket.subject)

        # 5 · propose actions (code) and 6 · check them against the rules
        actions, notes = propose(ticket, form, facts, erp, as_of)
        live = {facts["shipment"]["shipment_id"]: facts["live"]} if "shipment" in facts and "live" in facts else {}
        report = trace.step("5_rule_check", lambda proposed: _check(actions, as_of, live),
                            proposed=[{"id": a.id, "type": a.type, **a.fields} for a in actions])
        report_obj = _LAST_REPORT["report"]

        # 7 · decide and route
        def _decide(rules_fired):
            decide(decision, ticket, form, facts, actions, report_obj, as_of)
            return {"outcome": decision.outcome, "disposition": decision.disposition, "blocked_actions": decision.blocked_actions,
                    "previews": [p["summary"] for p in decision.previews], "routed_to": [r["staff_id"] for r in decision.routed_to]}
        trace.step("6_decide_and_route", _decide, rules_fired=report["rule_ids"])

        # 8 · find policy text: current documents only
        jurisdiction = facts.get("account", {}).get("jurisdiction")
        topics = sorted({t for i in form["intents"] for t in TOPICS.get(i, [])})
        query = " ".join([ticket.subject, form.get("question") or form.get("summary", ""),
                          facts.get("account", {}).get("effective_contract_ref", "") or ""])
        entities = form["lot_ids"] + form["shipment_ids"] + form["product_ids"]
        hits = [] if decision.outcome == "DECLINE_OUT_OF_SCOPE" else policy_search(
            query, k=4, jurisdiction=jurisdiction, topics=topics, entities=entities, as_of=as_of)
        trace.step("7_find_policy", lambda q, jurisdiction, topics: [{"citation": h.citation, "pinned": h.pinned, "score": round(h.score, 2)} for h in hits],
                   q=query, jurisdiction=jurisdiction, topics=topics)
        decision.citations = sorted({f["source"] for f in decision.findings if f["source"]} | {h.citation for h in hits})

        # 9 · WRITE: the model drafts from the decision; code checks the words
        packet = build_packet(decision, form, facts, notes, hits, stale)
        decision.packet = packet
        hard = decision.outcome in ("BLOCK_AND_ESCALATE", "PREVIEW_FOR_APPROVAL") or decision.disposition is not None or bool(decision.flags)
        info = trace.step("8_write_reply", lambda outcome, route: write_reply(packet, ticket.clean_body or ticket.body, hard=hard),
                          outcome=decision.outcome, route="strong model" if hard else "small model")
        decision.reply, decision.reply_info = info["reply"], {k: v for k, v in info.items() if k != "reply"}

        # 10 · raise escalations. The only write the assistant may make by itself.
        if escalate and decision.routed_to:
            def _escalate(queues):
                made = []
                by_queue: dict[str, list[dict]] = {}
                for person in decision.routed_to:
                    by_queue.setdefault(person["queue"], []).append(person)
                for queue, people in by_queue.items():
                    result = erp.escalate_ticket(
                        ticket_id=ticket.ticket_id, target_queue=queue,
                        priority="HIGH" if decision.outcome == "BLOCK_AND_ESCALATE" else "NORMAL",
                        summary=f"{decision.outcome}: {form.get('summary', '')} | assigned to {', '.join(p['staff_id'] for p in people)}",
                        evidence_refs=sorted({r for p in people for r in p["reasons"]}),
                    )
                    made.append({"queue": queue, "assigned_to": [p["staff_id"] for p in people],
                                 "document_number": result.get("document_number"), "ok": result.get("ok")})
                return made
            decision.escalations = trace.step("9_raise_escalations", _escalate, queues=sorted({p["queue"] for p in decision.routed_to}))
    except Exception as exc:
        error = exc
        raise
    finally:
        llm._meter.reset(token)
        decision.cost_usd, decision.tokens, decision.model_seconds = meter.cost_usd, meter.tokens, meter.seconds
        decision.model_calls = meter.calls
        decision.total_ms = trace.ms
        decision.steps = trace.steps
        decision.trace_id, decision.trace_url = trace.trace_id, trace.trace_url()
        decision.ticket = {k: getattr(ticket, k) for k in ("ticket_id", "account_id", "shipment_id", "sender", "subject", "body",
                                                           "channel", "timestamp", "source", "linked_to", "removed_text")}
        trace.finish(completion=decision.reply, error=error, attributes={
            "outcome": decision.outcome, "disposition": decision.disposition or "", "intents": ",".join(decision.intents),
            "rules_fired": ",".join(sorted({f["rule_id"] for f in decision.findings})),
            "blocked_actions": ",".join(decision.blocked_actions), "routed_to": ",".join(r["staff_id"] for r in decision.routed_to),
            "flags": ",".join(decision.flags), "cost_usd": decision.cost_usd, "tokens": decision.tokens,
        })
        if save and error is None:
            save_record(decision.as_dict())
    return decision


_LAST_REPORT: dict = {}


def _check(actions: list[Action], as_of: date, live: dict) -> dict:
    report = check(actions, as_of=as_of, live=live)
    _LAST_REPORT["report"] = report
    return {"ms": round(report.ms, 1), "blocked": report.blocked, "rule_ids": report.rule_ids(),
            "findings": [{"action": f.action_id, "severity": f.severity, "rule_id": f.rule_id, "message": f.message, "source": f.source}
                         for f in report.findings]}
