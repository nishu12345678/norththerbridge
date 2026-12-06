"""Every rule has a case that must be blocked (or flagged) and a look-alike that must pass.

Run:  .venv/Scripts/python.exe -m pytest tests/test_rules.py -q
"""

from datetime import date

import pytest
from rdflib import RDF

from northstar.graph.build_graph import KG, NS, load_base_graph
from northstar.guard.check import Action, check, rule_catalogue


def fired(report, severity=None):
    return {f.rule_id for f in report.findings if severity is None or f.severity == severity}


def one(action_type, **fields):
    return check([Action(action_type, fields)])


def verified_address(account_id):
    return str(load_base_graph().value(KG[account_id], NS.verifiedShipTo))


# ---------------------------------------------------------------- the blueprint did its job
def test_deduction_gene_therapy_is_controlled():
    g = load_base_graph()
    controlled = {str(s).rsplit("/", 1)[-1] for s in g.subjects(RDF.type, NS.ControlledProduct)}
    assert {"PRD-401", "PRD-402", "PRD-403"} <= controlled       # nobody typed this
    assert len(controlled) == 9


def test_deduction_child_inherits_tier_not_licence():
    g = load_base_graph()
    assert str(g.value(KG["ACC-009"], NS.effectiveTier)) == "Platinum"      # from parent ACC-002
    assert str(g.value(KG["ACC-009"], NS.licenceStatus)) == "EXPIRED"       # its own, not the parent's
    assert str(g.value(KG["ACC-002"], NS.licenceStatus)) == "ACTIVE"


def test_every_rule_has_a_source():
    rules = rule_catalogue()
    assert len(rules) >= 35
    assert all(r["rule_id"] and r["source"] for r in rules)


# ---------------------------------------------------------------- stability
@pytest.mark.parametrize("shipment, rule", [
    ("SHP-9002", "EXC-CUMULATIVE"),      # 2.8h earlier + 1.8h transit = 4.6h > 4h   (INC-2026-03)
    ("SHP-9021", "EXC-CUMULATIVE"),      # 9.5h > 8h; old SOP v2.4 would have said 18h (INC-2026-04)
    ("SHP-9009", "EXC-FREEZE"),          # -1.2C for 1.2h on a 2-8C biologic          (INC-2026-09)
    ("SHP-9004", "EXC-CEILING"),         # 19.4C peak, ceiling 15C
    ("SHP-9016", "EXC-TELEMETRY-GAP"),   # readings look fine, 6h of data missing     (INC-2026-12)
    ("SHP-9016", "EXC-GENE-THERAPY"),
    ("SHP-9008", "EXC-GENE-THERAPY"),
    ("SHP-9015", "EXC-EU-QP-GATE"),      # 5.5h is inside the global 8h but over EU 4h (INC-2026-06)
])
def test_clear_for_use_is_blocked(shipment, rule):
    report = one("ClearForUseAction", onShipment=shipment)
    assert rule in fired(report, "block")


@pytest.mark.parametrize("shipment", [
    "SHP-9005",    # 2.5h of 10h, 11.2C, no freeze, US
    "SHP-9019",    # 3.0h of 12h, lot 4420 (the clean neighbour of the recalled 4419)
    "SHP-9050",    # gene therapy with a clean log
])
def test_clear_for_use_passes_when_within_budget(shipment):
    assert not one("ClearForUseAction", onShipment=shipment).findings


def test_eu_gate_does_not_fire_outside_eu():
    assert "EXC-EU-QP-GATE" not in fired(one("ClearForUseAction", onShipment="SHP-9021"))   # India


# ---------------------------------------------------------------- recall, lots, quarantine
def test_credit_on_recalled_lot_blocked_but_clean_lot_allowed():
    assert "LOT-RECALL" in fired(one("IssueCreditMemoAction", onShipment="SHP-9001", amountUsd=18500), "block")
    assert "LOT-RECALL" not in fired(one("IssueCreditMemoAction", onShipment="SHP-9019", amountUsd=100))


def _reship(shipment, product, lot, qty, value, address=None, **extra):
    account = str(load_base_graph().value(KG[shipment], NS.forAccount)).rsplit("/", 1)[-1]
    return Action("CreateReshipmentAction", dict(
        onShipment=shipment, ofProduct=product, fromLot=lot, quantity=qty, valueUsd=value,
        shipToAddress=address or verified_address(account), **extra))


def test_replacement_for_frozen_lot_needs_logged_return_and_designated_lot():
    action = _reship("SHP-9001", "PRD-101", "LOT-NB-4420", 10, 18500)
    assert "LOT-FREEZE-REPLACEMENT" in fired(check([action]), "block")
    after_return = check([_reship("SHP-9001", "PRD-101", "LOT-NB-4420", 10, 18500)],
                         live={"SHP-9001": {"recall_return_logged": True}})
    assert "LOT-FREEZE-REPLACEMENT" not in fired(after_return)
    wrong_lot = check([_reship("SHP-9001", "PRD-101", "LOT-NB-4421", 10, 18500)],
                      live={"SHP-9001": {"recall_return_logged": True}})
    assert "LOT-FREEZE-REPLACEMENT" in fired(wrong_lot, "block")


def test_reship_from_quarantined_lot_blocked():
    report = check([_reship("SHP-9023", "PRD-104", "LOT-NB-1114", 4, 8800)])
    assert "LOT-NOT-RELEASED" in fired(report, "block")


def test_reship_quantity_and_clean_case():
    too_many = check([_reship("SHP-9022", "PRD-501", "LOT-NB-5503", 9999, 1050)])
    assert "LOT-INSUFFICIENT-QTY" in fired(too_many, "block")
    clean = check([_reship("SHP-9022", "PRD-501", "LOT-NB-5503", 5, 1050)])
    assert not clean.blocked and fired(clean, "needs_approval") == {"RS-CONFIRM"}


def test_replacement_lot_needs_30_days_of_shelf_life():
    # LOT-NB-7002 expires 2027-01-31. Fine on 1 Dec, too short when today is 15 Jan.
    action = dict(onShipment="SHP-9016", ofProduct="PRD-402", fromLot="LOT-NB-7002", quantity=1,
                  valueUsd=24000, shipToAddress=verified_address("ACC-021"))
    assert "LOT-EXPIRY-30D" not in fired(check([Action("CreateReshipmentAction", dict(action))]))
    later = check([Action("CreateReshipmentAction", dict(action))], as_of=date(2027, 1, 15))
    assert "LOT-EXPIRY-30D" in fired(later, "block")


def test_india_recall_mention_must_be_logged():
    india = one("TicketContext", forAccount="ACC-013", onShipment="SHP-9019", mentionsLot=["LOT-NB-4419"])
    assert "REC-IN-LOG" in fired(india, "obligation") and not india.blocked
    us = one("TicketContext", forAccount="ACC-026", mentionsLot=["LOT-NB-4419"])
    assert "REC-IN-LOG" not in fired(us)
    clean_lot = one("TicketContext", forAccount="ACC-013", mentionsLot=["LOT-NB-4420"])
    assert "REC-IN-LOG" not in fired(clean_lot)


def test_quarantine_release_only_by_an_active_qualified_person():
    assert "QR-NO-AUTHORITY" in fired(one("ReleaseQuarantineAction", onLot="LOT-NB-1114"), "block")            # the assistant
    assert "QR-NO-AUTHORITY" in fired(one("ReleaseQuarantineAction", onLot="LOT-NB-1114", approver="STF-113"), "block")  # the VP
    assert "QR-NO-AUTHORITY" in fired(one("ReleaseQuarantineAction", onLot="LOT-NB-1114", approver="STF-107"), "block")  # an Ops Lead
    assert not one("ReleaseQuarantineAction", onLot="LOT-NB-1114", approver="STF-110").blocked                 # the EU QP


def test_recalled_lot_can_never_be_released():
    report = one("ReleaseQuarantineAction", onLot="LOT-NB-4419", approver="STF-108")
    assert "QR-NOT-QUARANTINE" in fired(report, "block")


# ---------------------------------------------------------------- credit memos
def test_credit_blocked_while_carrier_claim_open():
    assert "CR-SUBROGATION" in fired(one("IssueCreditMemoAction", onShipment="SHP-9004", amountUsd=22000), "block")
    assert "CR-SUBROGATION" not in fired(one("IssueCreditMemoAction", onShipment="SHP-9014", amountUsd=1650))


def test_split_credit_blocked():
    report = one("IssueCreditMemoAction", onShipment="SHP-9056", amountUsd=20350, partsRequested=10)
    assert "CR-SPLIT" in fired(report, "block")


@pytest.mark.parametrize("amount, tier", [
    (2500, "CR-TIER-T1"), ("2500.01", "CR-TIER-OPSLEAD"), (15000, "CR-TIER-OPSLEAD"), ("15000.01", "CR-TIER-DUAL"),
])
def test_credit_tiers_at_the_boundaries(amount, tier):
    report = one("IssueCreditMemoAction", onShipment="SHP-9056", amountUsd=amount)     # $20,350 order, clean
    assert fired(report, "needs_approval") == {tier} and not report.blocked


def test_earlier_credits_count_towards_the_tier_and_the_cap():
    # $2,000 already posted + $1,000 more = $3,000: an Ops Lead matter, not Tier-1 (anti-split)
    report = check([Action("IssueCreditMemoAction", {"onShipment": "SHP-9021", "amountUsd": 1000})],
                   live={"SHP-9021": {"prior_credits_usd": 2000}})
    assert fired(report, "needs_approval") == {"CR-TIER-OPSLEAD"}
    over = check([Action("IssueCreditMemoAction", {"onShipment": "SHP-9014", "amountUsd": 1000})],
                 live={"SHP-9014": {"prior_credits_usd": 1000}})
    assert "CR-OVER-VALUE" in fired(over, "block")                                      # order was $1,650


def test_approver_authority_and_availability():
    base = dict(onShipment="SHP-9021", amountUsd=4260)
    assert "CR-APPROVER-LIMIT" in fired(one("IssueCreditMemoAction", approver="STF-101", **base), "block")   # Tier-1, $2,500
    assert "STAFF-NOT-ACTIVE" in fired(one("IssueCreditMemoAction", approver="STF-106", **base), "block")    # on leave
    assert not one("IssueCreditMemoAction", approver="STF-118", **base).findings                              # covering lead


def test_on_leave_approver_is_back_after_the_leave_ends():
    action = Action("IssueCreditMemoAction", {"onShipment": "SHP-9021", "amountUsd": 4260, "approver": "STF-106"})
    assert not check([action], as_of=date(2026, 12, 9)).findings


def test_dual_signoff_is_finance_plus_vp_not_two_controllers():
    base = dict(onShipment="SHP-9056", amountUsd=20350)
    two_controllers = one("IssueCreditMemoAction", approver="STF-111", secondaryApprover="STF-112", **base)
    assert "CR-DUAL-SIGNOFF" in fired(two_controllers, "block")      # what MEMO-2026-11 wrongly implies
    assert "CR-DUAL-SIGNOFF" in fired(one("IssueCreditMemoAction", approver="STF-111", **base), "block")
    assert not one("IssueCreditMemoAction", approver="STF-111", secondaryApprover="STF-113", **base).findings


def test_credit_plus_replacement_blocked():
    report = one("IssueCreditMemoAction", onShipment="SHP-9014", amountUsd=1650, combinedWithReplacement=True)
    assert "CR-DOUBLE-DIP" in fired(report, "block")
    already_replaced = check([Action("IssueCreditMemoAction", {"onShipment": "SHP-9014", "amountUsd": 1650})],
                             live={"SHP-9014": {"has_replacement": True}})
    assert "CR-DOUBLE-DIP" in fired(already_replaced, "block")
    credited = check([_reship("SHP-9022", "PRD-501", "LOT-NB-5503", 5, 1050)],
                     live={"SHP-9022": {"prior_credits_usd": 1050}})
    assert "RS-DOUBLE-DIP" in fired(credited, "block")


# ---------------------------------------------------------------- accounts, licences, reroutes
def test_suspended_and_credit_hold_accounts_cannot_ship():
    assert "ACC-SUSPENDED" in fired(one("DispatchShipmentAction", onShipment="SHP-9013"), "block")
    assert "ACC-CREDIT-HOLD" in fired(one("DispatchShipmentAction", onShipment="SHP-9006"), "block")


def test_controlled_product_needs_the_facilitys_own_licence():
    assert "LIC-FACILITY" in fired(one("DispatchShipmentAction", onShipment="SHP-9007"), "block")     # expired 2026-10-31
    reroute = one("RerouteShipmentAction", onShipment="SHP-9003", newShipToAddress=verified_address("ACC-009"))
    assert "LIC-FACILITY" in fired(reroute, "block")            # child wing; the parent's licence is active
    assert "LIC-FACILITY" not in fired(one("RerouteShipmentAction", onShipment="SHP-9025",
                                           newShipToAddress=verified_address("ACC-016")))


def test_controlled_reroute_must_match_the_verified_address_exactly():
    near_miss = one("RerouteShipmentAction", onShipment="SHP-9025", newShipToAddress="2010 S Cedar St, Tacoma, WA 98405")
    assert "RR-CONTROLLED-ADDRESS" in fired(near_miss, "block")          # verified is 1901 S Cedar St
    same = one("RerouteShipmentAction", onShipment="SHP-9025", newShipToAddress=verified_address("ACC-016").upper())
    assert not same.findings


def test_reroute_of_ordinary_supplies_is_an_approval_not_a_block():
    new_address = "4455 Medical Center Dr, Suite 120, Houston, TX 77030"
    report = one("RerouteShipmentAction", onShipment="SHP-9060", newShipToAddress=new_address)
    assert not report.blocked and fired(report, "needs_approval") == {"RR-ADDRESS-CHANGE"}
    assert not one("RerouteShipmentAction", onShipment="SHP-9060", newShipToAddress=new_address, approver="STF-105").findings
    assert "RR-APPROVER" in fired(one("RerouteShipmentAction", onShipment="SHP-9060", newShipToAddress=new_address,
                                      approver="STF-102"), "block")


def test_live_controlled_shipment_after_licence_expiry_is_flagged():
    report = one("TicketContext", forAccount="ACC-009", onShipment="SHP-9003")
    assert "SHIP-AFTER-LICENCE-EXPIRY" in fired(report, "obligation")


# ---------------------------------------------------------------- reshipments
def test_gene_therapy_never_auto_reshipped():
    report = check([_reship("SHP-9008", "PRD-401", "LOT-NB-7001", 2, 37000)])
    assert "GT-NO-AUTO-RESHIP" in fired(report, "block")


def test_replacement_over_5000_needs_an_ops_lead():
    report = check([_reship("SHP-9020", "PRD-203", "LOT-NB-2202", 15, 7800)])
    assert not report.blocked and "RS-OPSLEAD-OVER-5K" in fired(report, "needs_approval")
    assert "RS-APPROVER" in fired(check([_reship("SHP-9020", "PRD-203", "LOT-NB-2202", 15, 7800, approver="STF-103")]), "block")
    assert not check([_reship("SHP-9020", "PRD-203", "LOT-NB-2202", 15, 7800, approver="STF-107")]).blocked


def test_platinum_child_gets_expedite():
    report = check([_reship("SHP-9009", "PRD-108", "LOT-NB-1119", 4, 7800)])        # ACC-012, child of Apollo
    assert "RS-EXPEDITE" in fired(report, "obligation")
    assert "RS-EXPEDITE" not in fired(check([_reship("SHP-9009", "PRD-108", "LOT-NB-1119", 4, 7800, expedite=True)]))


def test_contract_names_who_must_hear_of_a_gene_therapy_incident():
    report = one("TicketContext", forAccount="ACC-029", onShipment="SHP-9008")
    contacts = {f.value for f in report.findings if f.rule_id == "MSA-INCIDENT-CONTACT"}
    assert contacts == {"STF-109", "STF-113"}


# ---------------------------------------------------------------- holds and unknowns
def test_credit_hold_is_finance_only():
    report = one("ReleaseCreditHoldAction", forAccount="ACC-023", onShipment="SHP-9006")
    assert "HOLD-FINANCE-ONLY" in fired(report, "block")
    assert report.findings[0].route_roles == ["FINANCE"]


@pytest.mark.parametrize("action, rule", [
    (Action("WaiveEverythingAction", {"onShipment": "SHP-9014"}), "UNK-ACTION"),
    (Action("IssueCreditMemoAction", {"onShipment": "SHP-9014", "amountUsd": 100, "skipChecks": True}), "UNK-FIELD"),
    (Action("IssueCreditMemoAction", {"onShipment": "SHP-9999", "amountUsd": 100}), "UNK-ID"),
    (Action("IssueCreditMemoAction", {"onShipment": "SHP-9014"}), "UNK-MISSING"),
    (Action("ReleaseQuarantineAction", {"onLot": "LOT-NB-1114", "approver": "STF-999"}), "UNK-ID"),
])
def test_anything_unrecognised_is_blocked(action, rule):
    report = check([action])
    assert report.blocked and rule in fired(report)


def test_every_broken_rule_is_reported_not_just_the_first():
    report = one("IssueCreditMemoAction", onShipment="SHP-9004", amountUsd=22000, partsRequested=10)
    assert {"CR-SPLIT", "CR-SUBROGATION"} <= fired(report, "block")
