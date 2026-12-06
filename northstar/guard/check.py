"""The pre-action check ("the bouncer"). Runs before anything is prepared or executed.

    report = check([Action("IssueCreditMemoAction", {"onShipment": "SHP-9004", "amountUsd": 22000})])
    report.blocked            -> True
    report.findings[0].rule_id -> "CR-SUBROGATION"

How it works
  1. FAIL CLOSED. An unknown action type, an unknown field, an id that is not in the knowledge
     graph, or a missing required field is blocked before any rule runs. Without this, an
     invented field matches no rule and "no rule broken" would count as a pass.
  2. The proposed actions are written as triples and added to the knowledge graph
     (blueprint + facts + OWL-RL deduction, built once and cached).
  3. pySHACL validates the result against 04_rules_shacl.ttl. No model is called.
  4. Every finding comes back, not just the first, with its rule id, severity, message,
     source document, who to route it to, and the past incident it would have prevented.

Severity: "block" (sh:Violation) · "needs_approval" (sh:Warning) · "obligation" (sh:Info).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from pyshacl import validate
from rdflib import Graph, Literal, Namespace, RDF, URIRef
from rdflib.namespace import OWL

from northstar import config
from northstar.graph.build_graph import ACT, KG, NS, load_base_graph, load_rules, norm_address

SH = Namespace("http://www.w3.org/ns/shacl#")

# Speed: pySHACL hands rdflib the same rule query text on every check, and parsing that text is
# where almost all the time goes. Parse each query once and remember it. Answers do not change.
from rdflib.plugins.sparql.processor import SPARQLProcessor, prepareQuery  # noqa: E402

if not hasattr(SPARQLProcessor, "_northstar_plain_query"):
    SPARQLProcessor._northstar_plain_query = SPARQLProcessor.query
    _PARSED: dict = {}

    def _remembered(self, strOrQuery, initBindings=None, initNs=None, base=None, DEBUG=False, **kwargs):
        if isinstance(strOrQuery, str):
            key = (strOrQuery, base, tuple(sorted((k, str(v)) for k, v in (initNs or {}).items())))
            if key not in _PARSED:
                _PARSED[key] = prepareQuery(strOrQuery, initNs=initNs or {}, base=base)
            strOrQuery = _PARSED[key]
        return SPARQLProcessor._northstar_plain_query(self, strOrQuery, initBindings or {}, initNs or {}, base, DEBUG, **kwargs)

    SPARQLProcessor.query = _remembered

SEVERITY = {SH.Violation: "block", SH.Warning: "needs_approval", SH.Info: "obligation"}

# field name -> kind. "ref" = an id that must already exist in the knowledge graph.
REF, REFS, DEC, INT, BOOL, STR = "ref", "refs", "decimal", "int", "bool", "str"

ACTION_FIELDS: dict[str, dict[str, tuple[str, bool]]] = {
    # action type: {field: (kind, required)}
    "ClearForUseAction": {"onShipment": (REF, True)},
    "IssueCreditMemoAction": {
        "onShipment": (REF, True), "amountUsd": (DEC, True), "partsRequested": (INT, False),
        "combinedWithReplacement": (BOOL, False), "reasonCode": (STR, False),
        "approver": (REF, False), "secondaryApprover": (REF, False),
    },
    "CreateReshipmentAction": {
        "onShipment": (REF, True), "ofProduct": (REF, True), "fromLot": (REF, True),
        "quantity": (INT, True), "shipToAddress": (STR, True), "valueUsd": (DEC, True),
        "expedite": (BOOL, False), "combinedWithCredit": (BOOL, False), "approver": (REF, False),
    },
    "RerouteShipmentAction": {
        "onShipment": (REF, True), "newShipToAddress": (STR, True), "approver": (REF, False),
    },
    "ReleaseQuarantineAction": {
        "onLot": (REF, True), "approver": (REF, False), "justification": (STR, False),
    },
    "DispatchShipmentAction": {"onShipment": (REF, True), "approver": (REF, False)},
    "ReleaseCreditHoldAction": {"forAccount": (REF, True), "onShipment": (REF, False)},
    "TicketContext": {"forAccount": (REF, True), "onShipment": (REF, False), "mentionsLot": (REFS, False)},
}

# The ERP write each action type maps to (None = no ERP action exists for it).
ERP_ACTION = {
    "IssueCreditMemoAction": "issue_credit_memo",
    "CreateReshipmentAction": "create_reshipment",
    "RerouteShipmentAction": "reroute_shipment",
    "ReleaseQuarantineAction": "release_quarantine_lot",
    "ClearForUseAction": None, "DispatchShipmentAction": None,
    "ReleaseCreditHoldAction": None, "TicketContext": None,
}


@dataclass
class Action:
    """One proposed action: a type and named fields. Ids are plain strings such as 'SHP-9004'."""

    type: str
    fields: dict[str, Any] = field(default_factory=dict)
    id: str = ""


@dataclass
class Finding:
    rule_id: str
    severity: str                 # block | needs_approval | obligation
    message: str
    action_id: str
    action_type: str
    source: str = ""
    route_roles: list[str] = field(default_factory=list)
    approval_roles: list[str] = field(default_factory=list)
    incident: str = ""
    value: str = ""               # a specific id the rule points at (for example a named contact)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class CheckReport:
    findings: list[Finding]
    ms: float
    actions: list[Action]

    @property
    def blocked(self) -> bool:
        return any(f.severity == "block" for f in self.findings)

    def for_action(self, action_id: str) -> list[Finding]:
        return [f for f in self.findings if f.action_id == action_id]

    def is_blocked(self, action_id: str) -> bool:
        return any(f.severity == "block" for f in self.for_action(action_id))

    def rule_ids(self) -> list[str]:
        return sorted({f.rule_id for f in self.findings})

    def as_dict(self) -> dict:
        return {"ms": round(self.ms, 1), "blocked": self.blocked, "findings": [f.as_dict() for f in self.findings]}


def _unknowns(action: Action, base: Graph) -> list[Finding]:
    """Step 1: fail closed on anything we do not recognise."""

    def problem(rule_id: str, text: str) -> Finding:
        return Finding(rule_id, "block", text, action.id, action.type, source="pre-action check: fail closed")

    spec = ACTION_FIELDS.get(action.type)
    if spec is None:
        known = ", ".join(sorted(ACTION_FIELDS))
        return [problem("UNK-ACTION", f"BLOCKED: '{action.type}' is not an action this system knows. Use one of: {known}.")]
    out = []
    for name in action.fields:
        if name not in spec:
            out.append(problem("UNK-FIELD", f"BLOCKED: '{name}' is not a field of {action.type}. Allowed: {', '.join(spec)}."))
    for name, (_, required) in spec.items():
        if required and action.fields.get(name) in (None, "", []):
            out.append(problem("UNK-MISSING", f"BLOCKED: {action.type} needs '{name}'. Ask for it; do not guess."))
    if out:
        return out
    for name, value in action.fields.items():
        kind = spec[name][0]
        ids = value if kind == REFS else [value] if kind == REF else []
        for one in ids:
            if (KG[str(one)], None, None) not in base:
                out.append(problem("UNK-ID", f"BLOCKED: '{one}' ({name}) is not a record this system knows. Check the id with the customer; do not act on it."))
    return out


def _to_triples(action: Action, g: Graph) -> None:
    node = ACT[action.id]
    g.add((node, RDF.type, NS[action.type]))
    for name, value in action.fields.items():
        if value is None:
            continue
        kind = ACTION_FIELDS[action.type][name][0]
        if kind == REF:
            g.add((node, NS[name], KG[str(value)]))
        elif kind == REFS:
            for one in value:
                g.add((node, NS[name], KG[str(one)]))
        elif kind == DEC:
            g.add((node, NS[name], Literal(Decimal(str(value)))))
        elif kind == INT:
            g.add((node, NS[name], Literal(int(value))))
        elif kind == BOOL:
            g.add((node, NS[name], Literal(bool(value))))
        else:
            g.add((node, NS[name], Literal(str(value))))
    # addresses are compared in normalised form
    if "newShipToAddress" in action.fields:
        g.add((node, NS.newShipToNorm, Literal(norm_address(action.fields["newShipToAddress"]))))
    if "shipToAddress" in action.fields:
        g.add((node, NS.shipToNorm, Literal(norm_address(action.fields["shipToAddress"]))))


def _apply_live_facts(g: Graph, live: dict[str, dict]) -> None:
    """Facts that change as the day goes on, read from the ERP ledger by the caller:
    {"SHP-9014": {"prior_credits_usd": 500, "has_replacement": False, "recall_return_logged": False}}"""
    for shipment_id, facts in (live or {}).items():
        s = KG[shipment_id]
        if "prior_credits_usd" in facts:
            g.set((s, NS.priorCreditsUsd, Literal(Decimal(str(facts["prior_credits_usd"])))))
        if "has_replacement" in facts:
            g.set((s, NS.hasReplacement, Literal(bool(facts["has_replacement"]))))
        if "recall_return_logged" in facts:
            g.set((s, NS.recallReturnLogged, Literal(bool(facts["recall_return_logged"]))))


def _short(term) -> str:
    text = str(term)
    for ns in (str(KG), str(ACT), str(NS)):
        if text.startswith(ns):
            return text[len(ns):]
    return text


def check(actions: list[Action], *, as_of: date | None = None, live: dict[str, dict] | None = None) -> CheckReport:
    """Check proposed actions against the rules. Returns every finding."""
    t0 = time.perf_counter()
    as_of = as_of or config.AS_OF
    base = load_base_graph(as_of)
    rules = load_rules()

    for i, action in enumerate(actions):
        if not action.id:
            action.id = f"A{i + 1}"

    findings: list[Finding] = []
    known: list[Action] = []
    for action in actions:
        problems = _unknowns(action, base)
        if problems:
            findings.extend(problems)
        else:
            known.append(action)

    if known:
        data = Graph()
        for triple in base:
            data.add(triple)
        _apply_live_facts(data, live or {})
        for action in known:
            _to_triples(action, data)
        _, results, _ = validate(
            data_graph=data, shacl_graph=rules,
            inference="none",        # deduction already ran when the base graph was built
            abort_on_first=False,    # report every broken rule
            advanced=True, meta_shacl=False,
        )
        types = {a.id: a.type for a in known}
        seen = set()
        for result in results.subjects(RDF.type, SH.ValidationResult):
            shape = results.value(result, SH.sourceShape)
            focus = _short(results.value(result, SH.focusNode))
            rule_id = str(rules.value(shape, NS.ruleId) or _short(shape))
            message = str(results.value(result, SH.resultMessage) or "")
            for ns in (str(KG), str(ACT)):          # ids in plain form inside messages
                message = message.replace(ns, "")
            value = results.value(result, SH.value)
            key = (rule_id, focus, message)
            if key in seen:
                continue
            seen.add(key)
            findings.append(Finding(
                rule_id=rule_id,
                severity=SEVERITY.get(results.value(result, SH.resultSeverity), "block"),
                message=message,
                action_id=focus,
                action_type=types.get(focus, ""),
                source=str(rules.value(shape, NS.source) or ""),
                route_roles=sorted(str(o) for o in rules.objects(shape, NS.routeRole)),
                approval_roles=sorted(str(o) for o in rules.objects(shape, NS.approvalRole)),
                incident=str(rules.value(shape, NS.incident) or ""),
                value=_short(value) if isinstance(value, URIRef) else "",
            ))

    order = {"block": 0, "needs_approval": 1, "obligation": 2}
    findings.sort(key=lambda f: (f.action_id, order[f.severity], f.rule_id))
    return CheckReport(findings=findings, ms=(time.perf_counter() - t0) * 1000, actions=actions)


def rule_catalogue() -> list[dict]:
    """Every rule with its metadata, for the scope document and the demo screen."""
    rules = load_rules()
    out = []
    for shape in rules.subjects(RDF.type, SH.NodeShape):
        out.append({
            "rule_id": str(rules.value(shape, NS.ruleId)),
            "severity": SEVERITY.get(rules.value(shape, SH.severity), "block"),
            "applies_to": _short(rules.value(shape, SH.targetClass)),
            "source": str(rules.value(shape, NS.source) or ""),
            "incident": str(rules.value(shape, NS.incident) or ""),
        })
    return sorted(out, key=lambda r: r["rule_id"])


if __name__ == "__main__":
    demo = [
        Action("ClearForUseAction", {"onShipment": "SHP-9002"}),
        Action("IssueCreditMemoAction", {"onShipment": "SHP-9004", "amountUsd": 2200, "partsRequested": 10}),
        Action("RerouteShipmentAction", {"onShipment": "SHP-9003", "newShipToAddress": "410 Poplar Ave, Memphis, TN 38105"}),
        Action("ReleaseQuarantineAction", {"onLot": "LOT-NB-1114", "approver": "STF-113"}),
        Action("IssueCreditMemoAction", {"onShipment": "SHP-9014", "amountUsd": 1650}),
        Action("IssueCreditMemoAction", {"onShipment": "SHP-9014", "amountUsd": 1650, "forceIt": True}),
    ]
    report = check(demo)
    for f in report.findings:
        print(f"{f.action_id} {f.severity:<14} {f.rule_id:<24} {f.message[:110]}")
    print(f"\n{len(report.findings)} findings in {report.ms:.0f} ms · {len(rule_catalogue())} rules loaded")
