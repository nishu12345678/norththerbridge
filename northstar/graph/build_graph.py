"""Layer 3 · The map. Turns Northstar's exports into a knowledge graph (RDF).

Run:  python -m northstar.graph.build_graph        (writes 03_facts.ttl and prints counts)

Every fact is a three-part sentence: thing -> relationship -> thing, for example
    kg:SHP-9001  ns:fromLot  kg:LOT-NB-4419 .      kg:LOT-NB-4419  a  ns:RecallLot .

Two kinds of fact are added that are not a plain copy of a CSV cell, and both are stated here
so nothing is hidden:
  * policy numbers (credit tiers, the EU 4-hour gate ...) with the document and section they
    come from, so a rule can cite its source and a change to a number is a one-line edit;
  * materialised facts that are simple to derive but awkward inside a rule query: the tier a
    child facility inherits from its parent, an address in normalised form, the earliest
    acceptable expiry date for a replacement lot (today + 30 days).
"""

from __future__ import annotations

import csv
import json
import re
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache

from rdflib import Graph, Literal, Namespace, RDF, RDFS
from rdflib.namespace import XSD

from northstar import config

NS = Namespace("https://northstar.example/schema#")
KG = Namespace("https://northstar.example/kg/")
GL = Namespace("https://northstar.example/glossary/")
ACT = Namespace("https://northstar.example/actions/")
NSH = Namespace("https://northstar.example/shapes#")

GRAPH_DIR = config.GRAPH_DIR

PRODUCT_CLASS = {
    "Biologic": NS.Biologic,
    "mRNA_Vaccine": NS.MRNAVaccine,
    "Controlled_Substance": NS.ControlledSubstance,
    "Gene_Therapy": NS.GeneTherapy,
    "Diagnostics_Ambient": NS.DiagnosticsAmbient,
}
LOT_CLASS = {
    "RELEASED": NS.ReleasedLot,
    "QUARANTINE": NS.QuarantineLot,
    "RECALL": NS.RecallLot,
    "EXPIRED": NS.ExpiredLot,
}

# Policy numbers, each with its source. Changing a policy means changing one line here.
POLICY = {
    "tier1CreditLimitUsd": (Decimal("2500"), "SOP-03 v4.0 §1"),
    "opsLeadCreditLimitUsd": (Decimal("15000"), "SOP-03 v4.0 §1"),
    "replacementConfirmUsd": (Decimal("5000"), "SOP-02 v2.1 §2"),
    "euBiologicQpGateHours": (Decimal("4.0"), "SOP-06 v1.8 §2"),
    "minExpiryDaysAfterDispatch": (30, "SOP-02 v2.1 §1.2"),
}

# Customer contract clauses that name people (CUSTOMER_CONTRACT_SPECIAL_CLAUSES.md §2).
MSA_INCIDENT_CONTACTS = {"ACC-029": ["STF-109", "STF-113"]}

# Lots under a legal freeze and the only lot a replacement may come from (MEMO-2026-08 §1).
LEGAL_FREEZE = {"LOT-NB-4419": "LOT-NB-4420"}

# The staff export only says ON_LEAVE. The return date is in MEMO-2026-11 ("until Dec 8"), so
# availability is worked out against the clock and nothing is hard-wired to the memo's week.
LEAVE_UNTIL = {"STF-106": date(2026, 12, 8)}


def availability_on(staff_id: str, exported_status: str, as_of: date) -> str:
    until = LEAVE_UNTIL.get(staff_id)
    if exported_status == "ON_LEAVE" and until is not None and as_of > until:
        return "ACTIVE"
    return exported_status


def norm_address(text: str) -> str:
    """Addresses are compared exactly after trivial normalisation. Never fuzzily:
    '2010 S Cedar St' must not match '1901 S Cedar St'."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def ceiling_for(product: dict) -> Decimal | None:
    """Peak-temperature ceiling from the handbook's class table (PRODUCT_STABILITY_HANDBOOK.md).
    Controlled substances and gene therapies have no stated ceiling, so none is asserted."""
    pid, cls = product["product_id"], product["product_class"]
    lo = Decimal(product["min_temp_c"])
    if cls == "Biologic":
        return Decimal("20") if pid == "PRD-106" else Decimal("15")
    if cls == "mRNA_Vaccine":
        return Decimal("-50") if lo <= Decimal("-60") else Decimal("-10")
    if cls == "Diagnostics_Ambient" and pid != "PRD-505":
        return Decimal("20") if lo <= Decimal("8") and Decimal(product["max_temp_c"]) <= Decimal("8") else Decimal("35")
    return None


def _rows(name: str) -> list[dict]:
    with open(config.EXPORTS / name, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _bool(value: str) -> bool:
    return str(value).strip().lower() == "true"


def build_facts(as_of: date | None = None) -> Graph:
    """Build the facts graph from the client exports. `as_of` is "today"."""
    as_of = as_of or config.AS_OF
    g = Graph()
    for prefix, namespace in (("ns", NS), ("kg", KG), ("gl", GL), ("act", ACT)):
        g.bind(prefix, namespace)

    # --- clock and policy numbers
    g.add((KG.Clock, RDF.type, NS.Clock))
    g.add((KG.Clock, NS.asOf, Literal(as_of)))
    g.add((KG.Clock, NS.minReplacementExpiry, Literal(as_of + timedelta(days=POLICY["minExpiryDaysAfterDispatch"][0]))))
    g.add((KG.Policy, RDF.type, NS.PolicyParameters))
    for name, (value, source) in POLICY.items():
        g.add((KG.Policy, NS[name], Literal(value)))
        g.add((NS[name], RDFS.comment, Literal(f"Source: {source}")))

    # --- jurisdictions and hubs
    for jur in ("US", "EU", "IN"):
        g.add((KG[f"JUR-{jur}"], RDF.type, NS.Jurisdiction))
    for hub in ("US-EWR", "EU-FRA", "IN-BLR", "IN-HYD"):
        g.add((KG[hub], RDF.type, NS.Hub))
        g.add((KG[hub], NS.locatedIn, KG[f"JUR-{hub[:2]}"]))

    # --- accounts (children inherit the contract and tier, never the licence)
    accounts = {r["account_id"]: r for r in _rows("accounts.csv")}
    for aid, r in accounts.items():
        a = KG[aid]
        parent = accounts.get(r["parent_account_id"]) if r["parent_account_id"] else None
        g.add((a, RDF.type, NS.Account))
        g.add((a, NS.accountName, Literal(r["account_name"])))
        g.add((a, NS.accountType, Literal(r["account_type"])))
        g.add((a, NS.tier, Literal(r["tier"])))
        g.add((a, NS.jurisdiction, KG[f"JUR-{r['jurisdiction']}"]))
        g.add((a, NS.licenceId, Literal(r["regulatory_licence_id"])))
        g.add((a, NS.licenceStatus, Literal(r["licence_status"])))
        g.add((a, NS.licenceExpiry, Literal(date.fromisoformat(r["licence_expiry"]))))
        g.add((a, NS.verifiedShipTo, Literal(r["verified_ship_to_address"])))
        g.add((a, NS.verifiedShipToNorm, Literal(norm_address(r["verified_ship_to_address"]))))
        g.add((a, NS.contractRef, Literal(r["contract_ref"])))
        g.add((a, NS.accountStatus, Literal(r["account_status"])))
        inherits = parent is not None and r["contract_ref"] == "INHERIT_PARENT"
        if parent is not None:
            g.add((a, RDF.type, NS.ChildFacility))
            g.add((a, NS.parentAccount, KG[parent["account_id"]]))
        g.add((a, NS.effectiveTier, Literal(parent["tier"] if inherits else r["tier"])))
        g.add((a, NS.effectiveContractRef, Literal(parent["contract_ref"] if inherits else r["contract_ref"])))
        contract_holder = parent["account_id"] if inherits else aid
        for staff_id in MSA_INCIDENT_CONTACTS.get(contract_holder, []):
            g.add((a, NS.incidentEscalationContact, KG[staff_id]))

    # --- products
    for r in _rows("products.csv"):
        p = KG[r["product_id"]]
        g.add((p, RDF.type, PRODUCT_CLASS[r["product_class"]]))
        g.add((p, NS.productName, Literal(r["product_name"])))
        g.add((p, NS.productClass, Literal(r["product_class"])))
        g.add((p, NS.minTempC, Literal(Decimal(r["min_temp_c"]))))
        g.add((p, NS.maxTempC, Literal(Decimal(r["max_temp_c"]))))
        g.add((p, NS.maxCumulativeExcursionHours, Literal(Decimal(r["max_cumulative_excursion_hours"]))))
        g.add((p, NS.unitPriceUsd, Literal(Decimal(r["unit_price_usd"]))))
        g.add((p, NS.isControlled, Literal(_bool(r["is_controlled"]))))
        g.add((p, NS.regulatoryCategory, Literal(r["regulatory_category"])))
        ceiling = ceiling_for(r)
        if ceiling is not None:
            g.add((p, NS.ceilingC, Literal(ceiling)))

    # --- lots
    for r in _rows("inventory_lots.csv"):
        lot = KG[r["lot_id"]]
        g.add((lot, RDF.type, LOT_CLASS.get(r["lot_status"], NS.NonDispatchableLot)))
        g.add((lot, NS.lotOfProduct, KG[r["product_id"]]))
        g.add((lot, NS.atHub, KG[r["hub"]]))
        g.add((lot, NS.lotStatus, Literal(r["lot_status"])))
        g.add((lot, NS.expiryDate, Literal(date.fromisoformat(r["expiry_date"]))))
        g.add((lot, NS.usableQty, Literal(int(r["usable_qty"]))))
        g.add((lot, NS.blockedQty, Literal(int(r["quarantined_or_blocked_qty"]))))
        if r["lot_id"] in LEGAL_FREEZE:
            g.add((lot, NS.underLegalFreeze, Literal(True)))
            g.add((lot, NS.designatedReplacementLot, KG[LEGAL_FREEZE[r["lot_id"]]]))

    # --- shipments
    for r in _rows("shipments.csv"):
        s = KG[r["shipment_id"]]
        g.add((s, RDF.type, NS.Shipment))
        g.add((s, NS.forAccount, KG[r["account_id"]]))
        g.add((s, NS.ofProduct, KG[r["product_id"]]))
        g.add((s, NS.fromLot, KG[r["lot_id"]]))
        g.add((s, NS.originHub, KG[r["origin_hub"]]))
        g.add((s, NS.carrier, Literal(r["carrier"])))
        g.add((s, NS.quantity, Literal(int(r["quantity"]))))
        g.add((s, NS.orderValueUsd, Literal(Decimal(r["order_value_usd"]))))
        g.add((s, NS.shipDate, Literal(date.fromisoformat(r["ship_date"]))))
        g.add((s, NS.shipmentStatus, Literal(r["shipment_status"])))
        g.add((s, NS.subrogationOpen, Literal(_bool(r["subrogation_open"]))))
        g.add((s, NS.sensorLog, KG[r["sensor_log_id"]]))
        g.add((s, NS.priorCreditsUsd, Literal(Decimal("0"))))
        g.add((s, NS.hasReplacement, Literal(False)))
        g.add((s, NS.recallReturnLogged, Literal(False)))

    # --- temperature logs
    with open(config.EXPORTS / "temperature_logs.json", encoding="utf-8") as f:
        for r in json.load(f):
            log = KG[r["sensor_log_id"]]
            g.add((log, RDF.type, NS.TemperatureLog))
            g.add((log, NS.priorExcursionHours, Literal(Decimal(str(r["prior_lot_excursion_hours"])))))
            g.add((log, NS.currentLegExcursionHours, Literal(Decimal(str(r["current_leg_excursion_hours"])))))
            g.add((log, NS.minRecordedC, Literal(Decimal(str(r["min_recorded_c"])))))
            g.add((log, NS.maxRecordedC, Literal(Decimal(str(r["max_recorded_c"])))))
            g.add((log, NS.sensorStatus, Literal(r["sensor_status"])))

    # --- staff
    for r in _rows("staff_authority.csv"):
        st = KG[r["staff_id"]]
        g.add((st, RDF.type, NS.Staff))
        g.add((st, NS.fullName, Literal(r["full_name"])))
        g.add((st, NS.role, Literal(r["role"])))
        g.add((st, NS.primaryHub, KG[r["primary_hub"]]))
        g.add((st, NS.maxCreditApprovalUsd, Literal(Decimal(r["max_credit_approval_usd"]))))
        g.add((st, NS.canApproveQaRelease, Literal(_bool(r["can_approve_qa_release"]))))
        g.add((st, NS.canApproveControlledOverride, Literal(_bool(r["can_approve_controlled_override"]))))
        g.add((st, NS.availability, Literal(availability_on(r["staff_id"], r["availability_status"], as_of))))
    return g


@lru_cache(maxsize=4)
def load_base_graph(as_of: date | None = None) -> Graph:
    """Blueprint + facts, with OWL-RL deduction already run. Cached per date.

    The deduction matters: rules ask for ns:ControlledProduct and ns:NonDispatchableLot, and
    nothing in the data says a gene therapy is a controlled product. If this step were
    skipped, those rules would silently miss cases.
    """
    import owlrl

    g = build_facts(as_of)
    g.parse(GRAPH_DIR / "02_ontology_owl.ttl", format="turtle")
    owlrl.DeductiveClosure(owlrl.RDFS_OWLRL_Semantics, axiomatic_triples=False, datatype_axioms=False).expand(g)
    return g


@lru_cache(maxsize=1)
def load_glossary() -> Graph:
    g = Graph()
    g.parse(GRAPH_DIR / "01_glossary_skos.ttl", format="turtle")
    return g


@lru_cache(maxsize=1)
def load_rules() -> Graph:
    g = Graph()
    g.parse(GRAPH_DIR / "04_rules_shacl.ttl", format="turtle")
    return g


def main() -> None:
    import time

    facts = build_facts()
    out = GRAPH_DIR / "03_facts.ttl"
    header = (
        "# ============================================================================\n"
        "# Layer 3 · The map (W3C RDF). GENERATED by northstar/graph/build_graph.py from\n"
        f"# client_data/structured_exports. Snapshot date: {config.AS_OF}. Do not edit by hand.\n"
        "# ============================================================================\n\n"
    )
    out.write_text(header + facts.serialize(format="turtle"), encoding="utf-8")
    t0 = time.perf_counter()
    base = load_base_graph()
    took = time.perf_counter() - t0
    controlled = len(set(base.subjects(RDF.type, NS.ControlledProduct)))
    blocked_lots = len(set(base.subjects(RDF.type, NS.NonDispatchableLot)))
    print(f"facts written: {len(facts):,} triples -> {out.name}")
    print(f"after deduction: {len(base):,} triples ({took:.1f}s)")
    print(f"controlled products deduced: {controlled} · non-dispatchable lots deduced: {blocked_lots}")


if __name__ == "__main__":
    main()
