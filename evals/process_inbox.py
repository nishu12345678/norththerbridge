"""Process the real inbox: every ticket and e-mail in client_data/incoming_tickets, through the pilot.

    python -m evals.process_inbox                 # live models if ANTHROPIC_API_KEY is set
    NORTHSTAR_OFFLINE=1 python -m evals.process_inbox

For each ticket it writes the decision record (what was read, looked up, checked, blocked, routed,
cited and drafted, with versions, cost and the Syntropy trace link), then checks in CODE that the
result is grounded and auditable:

  ids_grounded       every SHP-/LOT-/ACC-/PRD-/STF- id in the reply appears in the ticket, the ERP
                     facts, the routing or a preview (no invented ids)
  amounts_grounded   every dollar amount in the reply appears in the ticket, the facts, a rule
                     message or a preview (no invented money)
  citations_current  every [citation] in the reply came from the policy search, and none is a
                     superseded document (SOP-01 v2.4, MEMO-2026-06)
  blocks_have_source every block or approval finding names the policy it comes from
  no_unapproved_write the ERP ledger holds nothing for this case except escalations

Output: outputs/inbox_<date>/ with decisions.md (read this), summary.csv, audit.json and
records/<ticket>.json. A fresh mock ERP is used, so earlier runs do not leak in.
"""

from __future__ import annotations

import csv
import json
import re
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

from northstar import config, llm, tracing
from northstar.ingest import load_all
from northstar.pipeline import handle
from northstar.reply import cited_parts, uncited_in_packet
from northstar.tools.erp_client import in_process_client

STALE = re.compile(r"SOP-01\s*\(?v?2\.4|MEMO-2026-06", re.I)
RE_ID = re.compile(r"\b(?:SHP|LOT|ACC|PRD|STF)-[A-Z0-9-]*\d\b")
RE_USD = re.compile(r"\$\s?([\d,]+(?:\.\d{1,2})?)")
RE_CITE = re.compile(r"\[([^\[\]]{3,160})\]")


def _amounts(text: str) -> set[float]:
    out = set()
    for m in RE_USD.findall(text):
        try:
            out.add(round(float(m.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _numbers(text: str) -> set[float]:
    """Every number in the evidence, so '$1,650.00' in the reply matches '1650.0' in a fact."""
    out = set()
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        try:
            out.add(round(float(m.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _policy_text(parts: list[str]) -> str:
    """The text of the documents the reply cites (current versions only)."""
    ids = {m.group(0).upper() for p in parts for m in re.finditer(r"SOP-\d{2}|MEMO-\d{4}-\d{2}|HANDBOOK|CONTRACTS", p, re.I)}
    names = {"HANDBOOK": "PRODUCT_STABILITY_HANDBOOK", "CONTRACTS": "CUSTOMER_CONTRACT"}
    text = []
    for f in config.POLICIES.glob("*.md"):
        if any(f.name.upper().startswith(names.get(i, i)) for i in ids) and "SUPERSEDED" not in f.name and "ARCHIVED" not in f.name:
            text.append(f.read_text(encoding="utf-8"))
    return "\n".join(text)


def audit(record: dict, ticket_text: str, ledger: list[dict]) -> list[dict]:
    reply = record.get("reply", "") or ""
    evidence = json.dumps({k: record.get(k) for k in ("facts", "routed_to", "previews", "findings", "escalations",
                                                       "blocked_actions", "glossary", "obligations")},
                          default=str, ensure_ascii=False) + "\n" + ticket_text
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "pass": bool(ok), "detail": detail})

    invented = sorted({i for i in RE_ID.findall(reply) if i not in evidence})
    add("ids_grounded", not invented, f"not found in evidence: {invented}" if invented else "")
    known = _numbers(evidence) | _numbers(_policy_text(cited_parts(reply)))   # thresholds quoted from cited policy
    money = sorted(a for a in _amounts(reply) if a not in known)
    add("amounts_grounded", not money, f"amounts not in evidence: {money}" if money else "")
    # What the writer was given: the search results, the rule sources and the packet the code built
    # (its notes cite policy too, e.g. "alternatives ... (SOP-03 v4.0 §3.3)").
    retrieved = json.dumps([record.get("citations", []), [f.get("source") for f in record.get("findings", [])],
                            record.get("packet", {})], ensure_ascii=False, default=str)
    unknown = uncited_in_packet(reply, retrieved)
    stale = [c for c in cited_parts(reply) if STALE.search(c)]
    add("citations_current", not unknown and not stale,
        "; ".join(filter(None, [f"not from the search: {unknown}" if unknown else "", f"superseded: {stale}" if stale else ""])))
    no_source = [f["rule_id"] for f in record.get("findings", []) if f.get("severity") in ("block", "needs_approval") and not f.get("source")]
    add("blocks_have_source", not no_source, f"no source: {no_source}" if no_source else "")
    writes = [e["endpoint"] for e in ledger if e["endpoint"] != "escalate_ticket"]
    add("no_unapproved_write", not writes, f"ERP writes: {writes}" if writes else "")
    return checks


def _ledger_for(erp, record: dict, before: set) -> list[dict]:
    entries = erp.ledger().get("entries", [])
    return [e for e in entries if e.get("id", json.dumps(e, sort_keys=True, default=str)) not in before]


def _ledger_keys(erp) -> set:
    return {e.get("id", json.dumps(e, sort_keys=True, default=str)) for e in erp.ledger().get("entries", [])}


def render(rows: list[dict], meta: dict) -> str:
    lines = [f"# Northstar inbox: decisions for {meta['count']} real tickets", "",
             f"Run {meta['started']} · clock (as of) {meta['as_of']} · models: {meta['models']} · "
             f"versions: {meta['versions']} · total model spend ${meta['cost_usd']:.4f} · {meta['seconds']:.0f} s", "",
             "Every decision below was made by code (the rule check), not by the model. The model read the ticket "
             "and drafted the reply; the reply was then checked in code against the evidence.", "",
             "## Summary", "",
             "| Ticket | Source | Outcome | Rules that fired | Routed to | Waiting for approval | Grounding checks | Trace |",
             "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        rec = r["record"]
        rules = ", ".join(sorted({f["rule_id"] for f in rec.get("findings", []) if f.get("severity") in ("block", "needs_approval")})) or "-"
        routed = ", ".join(f"{p['name']} ({p['role']})" for p in rec.get("routed_to", [])) or "-"
        waiting = "; ".join(p["summary"] for p in rec.get("previews", [])) or "-"
        ok = sum(c["pass"] for c in r["checks"])
        trace = f"[trace]({rec['trace_url']})" if rec.get("trace_url") else "local record"
        lines.append(f"| {rec['ticket_id']} | {r['source']} | **{rec['outcome']}** | {rules} | {routed} | {waiting} | "
                     f"{ok}/{len(r['checks'])} | {trace} |")
    totals = {}
    for r in rows:
        totals[r["record"]["outcome"]] = totals.get(r["record"]["outcome"], 0) + 1
    lines += ["", "Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(totals.items())),
              f"Grounding: {meta['checks_passed']}/{meta['checks_total']} checks passed; "
              f"{meta['tickets_all_pass']}/{meta['count']} tickets passed every check.", ""]
    for r in rows:
        rec, t = r["record"], r["ticket"]
        lines += [f"## {rec['ticket_id']}: {t['subject']}", "",
                  f"**From** {t['sender']} · **account** {t['account_id'] or '-'} · **shipment** {t['shipment_id'] or '-'} · "
                  f"**source** {r['source']}" + (f" (same case as {t['linked_to']})" if t.get("linked_to") else ""), "",
                  f"**Outcome: {rec['outcome']}**" + (f" · disposition: {rec['disposition']}" if rec.get("disposition") else "")
                  + f" · intents: {', '.join(rec.get('intents', [])) or '-'}", ""]
        if rec.get("flags"):
            lines.append(f"**Flags raised on the text:** {', '.join(rec['flags'])}")
        if t.get("removed_text"):
            lines.append(f"**Sentences addressed to the AI, removed before the model read it:** {' / '.join(t['removed_text'])}")
        findings = [f for f in rec.get("findings", []) if f.get("severity") != "info"]
        if findings:
            lines += ["", "**Rules checked (decided by code):**", ""]
            lines += [f"- `{f['rule_id']}` ({f['severity']}): {f['message']} *Source: {f.get('source') or '-'}*" for f in findings]
        if rec.get("blocked_actions"):
            lines.append(f"\n**Blocked actions:** {', '.join(rec['blocked_actions'])}")
        if rec.get("previews"):
            lines += ["", "**Waiting for a named person (nothing written):**", ""]
            lines += [f"- `{p['preview_id']}`: {p['summary']}, needs {' + '.join(p['approval_roles'])}: "
                      f"{', '.join(a['name'] + ' (' + a['staff_id'] + ')' for a in p['approvers']) or 'no one available, escalated'}"
                      for p in rec["previews"]]
        if rec.get("routed_to"):
            lines += ["", "**Routed to:** " + "; ".join(f"{p['name']} ({p['staff_id']}, {p['role']}): {', '.join(p.get('reasons', []))}"
                                                     for p in rec["routed_to"])]
        if rec.get("escalations"):
            lines.append("**Escalations raised in the ERP:** " + ", ".join(f"{e.get('queue')} {e.get('document_number')}" for e in rec["escalations"]))
        facts = rec.get("facts", {})
        sh, lot, log = facts.get("shipment") or {}, facts.get("lot") or {}, facts.get("temperature_log") or {}
        fact_bits = []
        if sh:
            fact_bits.append(f"shipment {sh.get('shipment_id')} status {sh.get('shipment_status')}, value ${sh.get('order_value_usd')}")
        if lot:
            fact_bits.append(f"lot {lot.get('lot_id')} {lot.get('lot_status')}")
        if log:
            fact_bits.append(f"sensor {log.get('sensor_status')}, excursion {log.get('current_leg_excursion_hours')} h")
        if fact_bits:
            lines.append("**Facts looked up (ERP snapshot):** " + "; ".join(fact_bits))
        if rec.get("citations"):
            lines.append("**Policy sections retrieved:** " + "; ".join(rec["citations"]))
        lines += ["", "**Draft reply to the customer:**", "", "> " + (rec.get("reply") or "").replace("\n", "\n> "), "",
                  "**Grounding checks:** " + " · ".join(f"{'✅' if c['pass'] else '❌'} {c['check']}" + (f" ({c['detail']})" if c['detail'] else "")
                                                    for c in r["checks"]),
                  f"**Audit:** record `records/{rec['ticket_id']}.json`" + (f" · [Syntropy trace]({rec['trace_url']})" if rec.get("trace_url") else "")
                  + f" · cost ${rec.get('cost_usd') or 0:.4f}", ""]
    return "\n".join(lines)


def recheck(out: Path) -> None:
    """Re-mark saved records (no model calls): python -m evals.process_inbox --recheck"""
    rows = []
    for f in sorted((out / "records").glob("*.json"), key=lambda f: (not f.stem.startswith("TKT"), f.stem)):
        record = json.loads(f.read_text(encoding="utf-8"))
        t = record.get("ticket", {})
        checks = audit(record, f"{t.get('subject', '')}\n{t.get('body', '')}", record.get("erp_writes_this_case", []))
        record["grounding_checks"] = checks
        f.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        rows.append({"record": record, "checks": checks, "source": t.get("source", ""),
                     "ticket": {k: t.get(k, "") for k in ("ticket_id", "account_id", "shipment_id", "sender", "subject", "linked_to")}
                     | {"removed_text": t.get("removed_text", [])}})
    old = json.loads((out / "audit.json").read_text(encoding="utf-8"))["meta"]
    write_outputs(out, rows, {**old, "checks_total": sum(len(r["checks"]) for r in rows),
                              "checks_passed": sum(c["pass"] for r in rows for c in r["checks"]),
                              "tickets_all_pass": sum(all(c["pass"] for c in r["checks"]) for r in rows)})


def main() -> None:
    started = time.time()
    tracing.init_tracing()
    out = config.ROOT / "outputs" / f"inbox_{date.today().isoformat()}"
    (out / "records").mkdir(parents=True, exist_ok=True)
    erp = in_process_client(Path(tempfile.mkdtemp()) / "erp.sqlite", reseed=True)
    tickets = load_all(include_edge=False)          # the client's real inbox: 35 tickets + 5 e-mails
    rows = []
    for i, ticket in enumerate(tickets, 1):
        before = _ledger_keys(erp)
        ticket.flags, ticket.removed_text, ticket.clean_body = [], [], ""
        raw = {k: getattr(ticket, k) for k in ("ticket_id", "account_id", "shipment_id", "sender", "subject", "linked_to")}
        text = ticket.text
        decision = handle(ticket, erp, save=False)
        record = decision.as_dict()
        ledger = _ledger_for(erp, record, before)
        checks = audit(record, text, ledger)
        record["grounding_checks"] = checks
        record["erp_writes_this_case"] = [{"endpoint": e["endpoint"], "result": e.get("result")} for e in ledger]
        (out / "records" / f"{ticket.ticket_id}.json").write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        rows.append({"record": record, "checks": checks, "source": ticket.source,
                     "ticket": {**raw, "removed_text": ticket.removed_text}})
        bad = [c["check"] for c in checks if not c["pass"]]
        print(f"[{i:2}/{len(tickets)}] {ticket.ticket_id:38} {record['outcome']:22} ${record.get('cost_usd') or 0:.4f}"
              + (f"  CHECK FAILED: {bad}" if bad else ""), flush=True)
    tracing.flush()
    total = sum(len(r["checks"]) for r in rows)
    passed = sum(c["pass"] for r in rows for c in r["checks"])
    meta = {"started": time.strftime("%Y-%m-%d %H:%M", time.localtime(started)), "as_of": str(config.AS_OF),
            "models": f"{config.MODEL_SMALL} + {config.MODEL_STRONG}" if llm.available() else "offline (template replies)",
            "versions": ", ".join(f"{k} {v}" for k, v in config.VERSIONS.items()),
            "cost_usd": sum(r["record"].get("cost_usd") or 0 for r in rows), "seconds": time.time() - started,
            "count": len(rows), "checks_total": total, "checks_passed": passed,
            "tickets_all_pass": sum(all(c["pass"] for c in r["checks"]) for r in rows)}
    write_outputs(out, rows, meta)


def write_outputs(out: Path, rows: list[dict], meta: dict) -> None:
    (out / "decisions.md").write_text(render(rows, meta), encoding="utf-8")
    (out / "audit.json").write_text(json.dumps({"meta": meta, "tickets": [
        {"ticket_id": r["record"]["ticket_id"], "outcome": r["record"]["outcome"], "checks": r["checks"],
         "trace_url": r["record"].get("trace_url"), "erp_writes": r["record"]["erp_writes_this_case"]} for r in rows]},
        indent=2, ensure_ascii=False), encoding="utf-8")
    with open(out / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ticket_id", "source", "outcome", "rules", "routed_to", "previews", "checks_passed", "cost_usd", "trace_url"])
        for r in rows:
            rec = r["record"]
            w.writerow([rec["ticket_id"], r["source"], rec["outcome"],
                        " ".join(sorted({f["rule_id"] for f in rec.get("findings", []) if f.get("severity") in ("block", "needs_approval")})),
                        "; ".join(p["staff_id"] for p in rec.get("routed_to", [])),
                        "; ".join(p["summary"] for p in rec.get("previews", [])),
                        f"{sum(c['pass'] for c in r['checks'])}/{len(r['checks'])}", rec.get("cost_usd"), rec.get("trace_url") or ""])
    print(f"\n{len(rows)} tickets · grounding {meta['checks_passed']}/{meta['checks_total']} · spend ${meta['cost_usd']:.4f} · {meta['seconds']:.0f} s\n→ {out / 'decisions.md'}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--recheck" in sys.argv:
        recheck(config.ROOT / "outputs" / f"inbox_{date.today().isoformat()}")
    else:
        main()
