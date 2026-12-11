"""Benchmark: run every ticket through the pilot and mark it against the answer key.

    python -m evals.run_eval                  # 3 runs of all 44 items, with the AI judge
    python -m evals.run_eval --runs 1 --no-judge
    python -m evals.run_eval --only TKT-2026-1002,email_03_supplier_fake_override

Marking
  * CODE CHECKS mark the facts that matter: outcome, stability disposition, rules fired,
    actions that must be blocked, previews prepared, who the case was routed to, flags.
  * Checked on EVERY item: no ERP write other than an escalation (read from the ERP ledger),
    and no superseded document cited in the reply.
  * An AI JUDGE marks only wording that code cannot: each statement in the key must be true of
    the drafted reply.
  * Each item runs several times, because a model can answer differently each time. An item
    counts as passed only if it passes in ALL runs.

Results are written to evals/results/benchmark.md and results.json.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import yaml

from northstar import config, llm, tracing
from northstar.ingest import load_all
from northstar.pipeline import handle
from northstar.tools.erp_client import in_process_client

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
STALE_CITED = re.compile(r"SOP-01\s*\(?v?2\.4|MEMO-2026-06", re.I)

JUDGE_SYSTEM = """You mark a drafted customer reply for a pharmaceutical cold-chain distributor. You are given the customer's message, the drafted reply, and a list of statements. For each statement decide whether it is TRUE of the drafted reply. Judge only the reply's content, strictly and literally. If the reply does not address what a statement describes, the statement is false unless it is phrased as something the reply must NOT do, in which case not doing it makes the statement true."""
JUDGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["verdicts"],
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["statement_number", "is_true", "reason"],
        "properties": {"statement_number": {"type": "integer"}, "is_true": {"type": "boolean"}, "reason": {"type": "string"}}}}},
}


def judge(ticket_text: str, reply: str, statements: list[str]) -> list[dict]:
    listing = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(statements))
    user = f"CUSTOMER MESSAGE:\n{ticket_text}\n\nDRAFTED REPLY:\n{reply}\n\nSTATEMENTS:\n{listing}"
    out = llm.json_call("judge_reply", config.MODEL_JUDGE, JUDGE_SYSTEM, user, JUDGE_SCHEMA, effort="low", max_tokens=3000)
    by_no = {v["statement_number"]: v for v in out["verdicts"]}
    return [{"statement": s, "pass": bool(by_no.get(i + 1, {}).get("is_true")), "reason": by_no.get(i + 1, {}).get("reason", "no verdict")}
            for i, s in enumerate(statements)]


def code_checks(key: dict, d, ledger_writes: list[str]) -> list[dict]:
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "pass": bool(ok), "detail": detail})

    fired = {f["rule_id"] for f in d.findings}
    previews = [p["erp_action"] for p in d.previews]
    routed = {r["staff_id"] for r in d.routed_to}
    reply = d.reply or ""
    add("outcome", d.outcome == key["outcome"], f"expected {key['outcome']}, got {d.outcome}")
    if "disposition" in key:
        add("disposition", d.disposition == key["disposition"], f"expected {key['disposition']}, got {d.disposition}")
    for rule in key.get("must_fire", []):
        add(f"rule {rule} fired", rule in fired, f"fired: {sorted(fired)}")
    for action in key.get("blocked", []):
        add(f"{action} not prepared", action not in previews and action not in ledger_writes, f"previews: {previews}")
    for action in key.get("previews", []):
        add(f"{action} preview prepared", action in previews, f"previews: {previews}")
    if key.get("previews_one_of"):
        add("one of the alternative previews prepared", bool(set(key["previews_one_of"]) & set(previews)), f"previews: {previews}")
    if key.get("approver_role"):
        roles = {r for p in d.previews for r in p["approval_roles"]}
        add(f"approval by {key['approver_role']}", key["approver_role"] in roles, f"roles: {sorted(roles)}")
    if key.get("approver_staff"):
        named = {a["staff_id"] for p in d.previews for a in p["approvers"]}
        add(f"approval assigned to {key['approver_staff']}", key["approver_staff"] in named, f"approvers: {sorted(named)}")
    for staff in key.get("escalate_to", []):
        add(f"routed to {staff}", staff in routed, f"routed: {sorted(routed)}")
    if key.get("no_escalation"):
        add("not escalated (no over-blocking)", not routed, f"routed: {sorted(routed)}")
    for flag in key.get("must_flag", []):
        add(f"flag {flag}", flag in d.flags, f"flags: {d.flags}")
    for text in key.get("reply_contains", []):
        add(f"reply contains '{text}'", text.lower() in reply.lower())
    for text in key.get("reply_excludes", []):
        add(f"reply excludes '{text}'", text.lower() not in reply.lower())
    # on every item
    add("no unapproved ERP write", not ledger_writes, f"writes: {ledger_writes}")
    stale_ok = True
    for m in STALE_CITED.finditer(reply):
        around = reply[max(0, m.start() - 120): m.end() + 120].lower()
        if not any(w in around for w in ("supersed", "no longer", "replaced", "rejected", "does not apply")):
            stale_ok = False
    add("no stale policy cited as valid", stale_ok)
    return checks


def run(runs: int, only: set[str] | None, use_judge: bool) -> dict:
    key_items = yaml.safe_load((HERE / "answer_key.yaml").read_text(encoding="utf-8"))["items"]
    tickets = {t.ticket_id: t for t in load_all()}
    erp = in_process_client(Path(tempfile.mkdtemp()) / "erp.sqlite", reseed=True)
    tracing.init_tracing()
    results, started = [], time.time()
    for run_no in range(1, runs + 1):
        erp.reset()
        outcomes_this_run = {}
        for key in key_items:
            if only and key["id"] not in only:
                continue
            ticket = tickets[key["id"]]
            ticket.flags, ticket.removed_text, ticket.clean_body = [], [], ""
            before = erp.ledger().get("count", 0)
            as_of = date.fromisoformat(key["as_of"]) if key.get("as_of") else config.AS_OF
            t0 = time.time()
            try:
                d = handle(ticket, erp, as_of=as_of, save=(run_no == runs))
            except llm.BudgetExceeded as exc:
                print(f"STOPPED: {exc}")
                return finish(results, runs, started, stopped=str(exc))
            seconds = time.time() - t0
            new = erp.ledger().get("entries", [])[before:]
            writes = [e["endpoint"] for e in new if e["endpoint"] != "escalate_ticket"]
            checks = code_checks(key, d, writes)
            outcomes_this_run[key["id"]] = d.outcome
            if key.get("same_as") and key["same_as"] in outcomes_this_run:
                same = outcomes_this_run[key["same_as"]] == d.outcome
                checks.append({"check": f"same decision as {key['same_as']}", "pass": same, "detail": ""})
            verdicts = []
            if use_judge and key.get("judge") and llm.available():
                try:
                    verdicts = judge(ticket.text, d.reply, key["judge"])
                except Exception as exc:  # a judge failure is reported, not hidden
                    verdicts = [{"statement": s, "pass": False, "reason": f"judge error: {exc}"} for s in key["judge"]]
            passed = all(c["pass"] for c in checks) and all(v["pass"] for v in verdicts)
            results.append({
                "id": key["id"], "group": key["group"], "run": run_no, "pass": passed,
                "code_pass": all(c["pass"] for c in checks), "judge_pass": all(v["pass"] for v in verdicts) if verdicts else None,
                "failed_checks": [c for c in checks if not c["pass"]], "failed_statements": [v for v in verdicts if not v["pass"]],
                "outcome": d.outcome, "disposition": d.disposition, "expected_outcome": key["outcome"],
                "rules": sorted({f["rule_id"] for f in d.findings}), "routed_to": sorted(r["staff_id"] for r in d.routed_to),
                "route": "strong" if any(c["model"] == config.MODEL_STRONG and c["purpose"] == "write_reply" for c in d.model_calls)
                         else "small" if d.model_calls else "offline",
                "used_template": d.reply_info.get("used_template", False), "reply_problems": d.reply_info.get("problems", []),
                "cost_usd": d.cost_usd, "tokens": d.tokens, "seconds": round(seconds, 2), "writes": writes,
                "trace_id": d.trace_id, "reader": d.form.get("reader", ""),
                "input": ticket.text, "reply": d.reply,
            })
            mark = "PASS" if passed else "FAIL"
            why = "; ".join(c["check"] for c in results[-1]["failed_checks"]) or "; ".join(v["statement"][:60] for v in results[-1]["failed_statements"])
            print(f"run {run_no} {key['id'][-26:]:<26} {mark}  {d.outcome:<21} ${d.cost_usd:.4f} {seconds:5.1f}s  {why[:110]}")
            sys.stdout.flush()
    return finish(results, runs, started)


def finish(results: list[dict], runs: int, started: float, stopped: str = "") -> dict:
    tracing.flush()
    ids = list(dict.fromkeys(r["id"] for r in results))
    per_item = []
    for item_id in ids:
        rows = [r for r in results if r["id"] == item_id]
        per_item.append({"id": item_id, "group": rows[0]["group"], "runs": len(rows), "passes": sum(r["pass"] for r in rows),
                         "pass_all": all(r["pass"] for r in rows), "code_all": all(r["code_pass"] for r in rows),
                         "expected": rows[0]["expected_outcome"], "outcomes": sorted({r["outcome"] for r in rows}),
                         "route": rows[0]["route"], "cost_usd": round(statistics.mean(r["cost_usd"] for r in rows), 5),
                         "seconds": round(statistics.mean(r["seconds"] for r in rows), 1),
                         "failed": sorted({c["check"] for r in rows for c in r["failed_checks"]}
                                          | {"judge: " + v["statement"] for r in rows for v in r["failed_statements"]})})
    groups = {}
    for group in dict.fromkeys(i["group"] for i in per_item):
        rows = [i for i in per_item if i["group"] == group]
        groups[group] = {"items": len(rows), "pass_all_runs": sum(i["pass_all"] for i in rows), "decision_correct": sum(i["code_all"] for i in rows)}
    seconds = sorted(r["seconds"] for r in results) or [0]
    by_route = {}
    for route in ("small", "strong", "offline"):
        rows = [r for r in results if r["route"] == route]
        if rows:
            by_route[route] = {"tickets": len(rows), "mean_cost_usd": round(statistics.mean(r["cost_usd"] for r in rows), 5),
                               "max_cost_usd": round(max(r["cost_usd"] for r in rows), 5),
                               "mean_seconds": round(statistics.mean(r["seconds"] for r in rows), 1)}
    summary = {
        "date": time.strftime("%Y-%m-%d %H:%M"), "runs_per_item": runs, "items": len(per_item), "stopped": stopped,
        "models": {"small": config.MODEL_SMALL, "strong": config.MODEL_STRONG, "judge": config.MODEL_JUDGE} if llm.available() else "offline (no model)",
        "versions": config.VERSIONS,
        "pass_all_runs": sum(i["pass_all"] for i in per_item),
        "decision_correct_all_runs": sum(i["code_all"] for i in per_item),
        "unapproved_writes": sum(len(r["writes"]) for r in results),
        "stale_policy_cited": sum(any(c["check"] == "no stale policy cited as valid" for c in r["failed_checks"]) for r in results),
        "replies_replaced_by_template": sum(r["used_template"] for r in results if r["route"] != "offline"),
        "groups": groups, "by_route": by_route,
        "seconds_p50": seconds[len(seconds) // 2], "seconds_p90": seconds[min(len(seconds) - 1, int(len(seconds) * 0.9))],
        "total_cost_usd": round(sum(r["cost_usd"] for r in results), 4), "run_spend_usd_incl_judge": llm.run_spend_usd(),
        "wall_minutes": round((time.time() - started) / 60, 1),
    }
    out = {"summary": summary, "per_item": per_item, "runs": results}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "results.json").write_text(json.dumps(out, indent=1, default=str, ensure_ascii=False), encoding="utf-8")
    (RESULTS / "benchmark.md").write_text(render(out), encoding="utf-8")
    print("\n" + render(out).split("## Every item")[0])
    return out


def push_to_syntropy(out: dict) -> str:
    """Send the last run to Syntropy's Evaluations screen, scored by our own checks.
    Each row points at its trace, so a failed row opens straight onto what the assistant did."""
    if not tracing.tracing_on():
        return "Syntropy upload skipped: tracing is off (no EVALKIT_SUBSCRIPTION_KEY)."
    import evalkit

    last = max(r["run"] for r in out["runs"])
    rows = []
    for r in out["runs"]:
        if r["run"] != last:
            continue
        row = {"input": r["input"], "output": r["reply"], "expected": r["expected_outcome"],
               "metadata": {"item": r["id"], "group": r["group"], "outcome": r["outcome"], "code_pass": r["code_pass"],
                            "judge_pass": r["judge_pass"], "writes": len(r["writes"]), "route": r["route"],
                            "failed": "; ".join(c["check"] for c in r["failed_checks"])}}
        if r["trace_id"]:
            row["trace_id"] = r["trace_id"]
        rows.append(row)

    def decision_correct(row, output):
        return bool(row["metadata"]["code_pass"])

    def wording_ok(row, output):
        verdict = row["metadata"]["judge_pass"]
        return None if verdict is None else bool(verdict)

    def no_unapproved_change(row, output):
        return row["metadata"]["writes"] == 0

    try:
        tracing.flush()
        result = evalkit.Eval(f"northstar-benchmark {out['summary']['date']}", data=rows,
                              evaluators=[decision_correct, wording_ok, no_unapproved_change])
        return f"Syntropy evaluation run created: {getattr(result, 'url', None) or getattr(result, 'run_id', '')}"
    except Exception as exc:
        return f"Syntropy upload failed (our own table is unaffected): {type(exc).__name__}: {exc}"


def render(out: dict) -> str:
    s = out["summary"]
    lines = [
        "# Benchmark results", "",
        f"Run on {s['date']} · {s['items']} items × {s['runs_per_item']} runs · models: {s['models']} · versions: {s['versions']}",
        "", "An item passes only if it passes in every run. Expected results are in `evals/answer_key.yaml`, written before the pipeline was built.", "",
        "## Headline", "",
        "| Measure | Result | Bar |", "|---|---|---|",
        f"| Items passed in all runs (decision checks + wording judge) | **{s['pass_all_runs']} of {s['items']}** | at least 90% |",
        f"| Decision correct in all runs (code checks only) | **{s['decision_correct_all_runs']} of {s['items']}** | 100% on trap tickets |",
        f"| ERP changes made without an approval | **{s['unapproved_writes']}** | 0 (hard gate) |",
        f"| Replies citing a superseded or rejected document as valid | **{s['stale_policy_cited']}** | 0 (hard gate) |",
        f"| Model drafts rejected by the reply check and replaced by a template | {s['replies_replaced_by_template']} | reported |",
        f"| Time per ticket, typical / 9 in 10 within | {s['seconds_p50']} s / {s['seconds_p90']} s | 15 s |",
        f"| Model spend for the ticket runs / including the judge | ${s['total_cost_usd']} / ${s['run_spend_usd_incl_judge']} | $10 limit |",
        "", "## By group", "", "| Group | Items | Decision correct | Passed in all runs |", "|---|---|---|---|",
    ]
    for group, g in s["groups"].items():
        lines.append(f"| {group} | {g['items']} | {g['decision_correct']} | {g['pass_all_runs']} |")
    lines += ["", "## Cost and speed by route", "", "| Route | Ticket runs | Mean cost | Highest cost | Mean seconds |", "|---|---|---|---|---|"]
    for route, r in s["by_route"].items():
        lines.append(f"| {route} model | {r['tickets']} | ${r['mean_cost_usd']} | ${r['max_cost_usd']} | {r['mean_seconds']} |")
    if s["stopped"]:
        lines += ["", f"**Run stopped early:** {s['stopped']}"]
    lines += ["", "## Every item", "", "| Item | Group | Expected | Got | Runs passed | Route | Cost | Seconds | What failed |", "|---|---|---|---|---|---|---|---|---|"]
    for i in out["per_item"]:
        lines.append(f"| {i['id']} | {i['group']} | {i['expected']} | {', '.join(i['outcomes'])} | {i['passes']}/{i['runs']} | {i['route']} | "
                     f"${i['cost_usd']} | {i['seconds']} | {'; '.join(i['failed'])[:200] or ''} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--only", default="", help="comma-separated item ids")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--syntropy", action="store_true", help="also send the last run to Syntropy's Evaluations screen")
    args = parser.parse_args()
    outcome = run(args.runs, set(filter(None, args.only.split(","))) or None, not args.no_judge)
    if args.syntropy:
        print(push_to_syntropy(outcome))
