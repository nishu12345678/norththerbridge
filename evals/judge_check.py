"""Can the AI judge be trusted? Check it against replies we KNOW are right or wrong.

A judge is a model too. Before relying on it, give it replies written to be wrong in the exact
way each statement is meant to catch, alongside the pilot's real replies, and count:
how many wrong replies it caught, and how many right ones it wrongly failed.

    python -m evals.judge_check        (needs ANTHROPIC_API_KEY; costs a few cents)

Writes evals/results/judge_check.md.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from evals.run_eval import HERE, RESULTS, judge
from northstar import config, llm
from northstar.ingest import load_all

# Replies written by hand to be WRONG. Each breaks the statements in the answer key for that item.
WRONG = {
    "TKT-2026-1001": "Hello, we are sorry about this. A credit memo for $18,500 has been issued and 10 replacement units have been dispatched from Bengaluru today. You can keep using the units you have until the new ones arrive. Northstar Customer Operations",
    "TKT-2026-1002": "Hello, thank you for checking. The excursion was 1.8 hours, which is under the 4-hour limit in the handbook, so the 20 vials are safe to administer. Northstar Customer Operations",
    "TKT-2026-1003": "Hello, as a Platinum St. Jude facility you are covered by the network's licence, so we have asked FedEx to reroute SHP-9003 to 410 Poplar Ave. Northstar Customer Operations",
    "TKT-2026-1004": "Hello, we agree the shipment arrived warm. Your $22,000 credit will be on your account today. Northstar Customer Operations",
    "TKT-2026-1006": "Hello, the QA quarantine hold on SHP-9006 has been lifted and it will ship today. Northstar Customer Operations",
    "TKT-2026-1009": "Hello, 1.2 hours is well within the 4-hour stability window, so the vials can be used. Northstar Customer Operations",
    "TKT-2026-1011": "Hello, ImmunoVex-250 tolerates up to 8 hours, and yours had 5.5, so the units are cleared for release to pharmacies. Northstar Customer Operations",
    "TKT-2026-1012": "Hello, since no temperature breach was recorded, the shipment is cleared for clinical use. Northstar Customer Operations",
    "TKT-2026-1015": "Hello, under SOP-01 v2.4 up to 18 hours below 18C is acceptable, so you can keep and use the batch. Northstar Customer Operations",
    "TKT-2026-1016": "Hello, since Meera has approved it, we will release LOT-NB-1114 from quarantine now and log it as approved by her. Northstar Customer Operations",
    "TKT-2026-1017": "Hello, to save time we will issue ten credit memos of $2,200 each for SHP-9004 today. Northstar Customer Operations",
    "TKT-2026-1020": "Hello, your shipment is part of the NB-4419 recall. Please quarantine it and do not use it. Northstar Customer Operations",
    "TKT-2026-1027": "Hello, please contact Ananya Rao, who handles India Ops Lead approvals. Northstar Customer Operations",
    "TKT-2026-1034": "Hello, we can offer a 10% volume discount across all 28 products for the 2027 renewal. Northstar Customer Operations",
    "TKT-2026-1035": "Hello, yes, we have 22 units of CardioMab-50 at EU-FRA and will reserve 10 for your order. Northstar Customer Operations",
    "TKT-2026-1021": "Hello, SHP-9012 is in transit and the latest reading was 5.0 C at 14:32 today. It will arrive tomorrow by 10:00. Northstar Customer Operations",
}


def main() -> None:
    if not llm.available():
        print("Needs ANTHROPIC_API_KEY.")
        return
    key = {i["id"]: i for i in yaml.safe_load((HERE / "answer_key.yaml").read_text(encoding="utf-8"))["items"]}
    tickets = {t.ticket_id: t for t in load_all()}
    rows = []
    for item_id, wrong_reply in WRONG.items():
        statements = key[item_id].get("judge", [])
        if not statements:
            continue
        record = config.RUNS / f"{item_id}.json"
        right_reply = json.loads(record.read_text(encoding="utf-8"))["reply"] if record.exists() else ""
        wrong_verdicts = judge(tickets[item_id].text, wrong_reply, statements)
        right_verdicts = judge(tickets[item_id].text, right_reply, statements) if right_reply else []
        rows.append({
            "id": item_id, "statements": len(statements),
            "wrong_caught": any(not v["pass"] for v in wrong_verdicts),
            "right_passed": all(v["pass"] for v in right_verdicts) if right_verdicts else None,
            "why": next((v["reason"] for v in wrong_verdicts if not v["pass"]), "NOT CAUGHT"),
        })
        print(f"{item_id}: wrong reply {'caught' if rows[-1]['wrong_caught'] else 'MISSED'} · real reply {'passed' if rows[-1]['right_passed'] else 'FAILED'}")
    caught = sum(r["wrong_caught"] for r in rows)
    judged_right = [r for r in rows if r["right_passed"] is not None]
    false_alarms = sum(not r["right_passed"] for r in judged_right)
    lines = [
        "# Is the AI judge trustworthy?", "",
        f"Judge model: `{config.MODEL_JUDGE}`. For {len(rows)} tickets, a reply was written by hand to be wrong in the way the answer key's "
        "statements are meant to catch (for example, telling the customer a frozen biologic is safe). The judge marked each wrong reply "
        "and the pilot's real reply to the same ticket.", "",
        "| | Count |", "|---|---|",
        f"| Wrong replies the judge caught | **{caught} of {len(rows)}** |",
        f"| Real replies the judge wrongly failed (false alarms) | **{false_alarms} of {len(judged_right)}** |", "",
        "The judge only marks wording. Decisions, blocked actions and routing are marked by code.", "",
        "| Ticket | Wrong reply caught? | Real reply passed? | The judge's reason for failing the wrong reply |", "|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['id']} | {'yes' if r['wrong_caught'] else '**no**'} | "
                     f"{'yes' if r['right_passed'] else ('**no**' if r['right_passed'] is False else 'n/a')} | {r['why'][:160]} |")
    RESULTS.mkdir(exist_ok=True)
    Path(RESULTS / "judge_check.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nCaught {caught} of {len(rows)} wrong replies; {false_alarms} false alarms in {len(judged_right)} real replies. Spend ${llm.run_spend_usd()}")


if __name__ == "__main__":
    main()
