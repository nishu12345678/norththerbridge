"""The demo screen (app/streamlit_app.py), driven offline with Streamlit's own test harness.

What is proved here:
  * the page loads with no error in its default state;
  * a routine ticket, a blocked ticket and a ticket that produces a preview can each be run from
    the Inbox tab, and the Case tab then shows the outcome in plain words;
  * Approve writes one ERP change with a named approver, a wrong approver is refused, Reject
    changes nothing;
  * every ticket in the client data renders with no error.

No model is called, no external tracing happens, and nothing in the repo is written: the mock
ERP database and the decision records go to a temporary folder.

Run:  .venv/Scripts/python.exe -m pytest tests/test_app.py -q
"""

import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="northstar_app_test_"))
os.environ["NORTHSTAR_OFFLINE"] = "1"
os.environ["EVALKIT_DISABLED"] = "true"
os.environ["NORTHSTAR_ERP_DB"] = str(_TMP / "erp.sqlite")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

from app import streamlit_app as screen  # noqa: E402
from northstar import config  # noqa: E402
from northstar.ingest import Ticket, get_ticket, load_all, sender_matches_account  # noqa: E402
from northstar.pipeline import handle  # noqa: E402
from northstar.tools.erp_client import in_process_client  # noqa: E402

APP = str(ROOT / "app" / "streamlit_app.py")
TEXT_KINDS = ("title", "header", "subheader", "markdown", "caption", "text", "success", "info", "warning", "error")


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """Point the ERP database and the decision records at a temp folder; start with empty caches."""
    monkeypatch.setattr(config, "ERP_DB", tmp_path / "erp.sqlite")
    monkeypatch.setattr(config, "ERP_BASE_URL", "http://127.0.0.1:9")  # nothing listens here: the in-process mock is used
    monkeypatch.setattr(config, "RUNS", tmp_path / "runs")
    st.cache_resource.clear()
    st.cache_data.clear()
    yield tmp_path
    st.cache_resource.clear()
    st.cache_data.clear()


@pytest.fixture()
def at(sandbox):
    return AppTest.from_file(APP, default_timeout=180).run()


def page_text(at) -> str:
    parts = [str(e.value) for kind in TEXT_KINDS for e in getattr(at, kind)]
    parts += [f"{m.label}: {m.value}" for m in at.metric]
    parts += [str(t.value) for t in at.text_area]
    return "\n".join(parts)


def metric(at, label_start: str) -> str:
    return next(str(m.value) for m in at.metric if m.label.startswith(label_start))


def run_from_inbox(at, ticket_id: str):
    at.selectbox(key="ticket_choice").select(ticket_id).run()
    at.button(key="run_ticket").click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def decide(ticket_id: str, tmp_path) -> dict:
    """A decision record made directly with the pipeline (nothing saved)."""
    erp = in_process_client(tmp_path / "direct.sqlite", reseed=True)
    ticket = get_ticket(ticket_id)
    ticket.flags, ticket.removed_text, ticket.clean_body = [], [], ""
    return handle(ticket, erp, save=False).as_dict()


# ---------------------------------------------------------------- the page loads

def test_default_page_loads(at):
    assert not at.exception, [e.value for e in at.exception]
    text = page_text(at)
    assert "Ask Northstar · pilot" in text
    assert "offline: no model, template replies" in text
    assert "in-process mock ERP" in text
    assert "No case is open yet" in text
    assert "Every change other than an escalation carries a named approver." in text
    assert "Nothing is ever sent to customers from this screen" in text
    assert metric(at, "Escalation tickets raised") == "0"
    assert at.selectbox(key="me").value.startswith("STF-")
    assert [b.label for b in at.button if b.key and b.key.startswith("pick_")][0].startswith("1 · TKT-2026-1030")


def test_missing_results_file_says_how_to_make_it(sandbox, monkeypatch):
    monkeypatch.setattr(config, "ROOT", sandbox)
    at = AppTest.from_file(APP, default_timeout=180).run()
    assert not at.exception, [e.value for e in at.exception]
    assert "python -m evals.run_eval" in page_text(at)


# ---------------------------------------------------------------- running tickets from the Inbox

@pytest.mark.parametrize("ticket_id, outcome, expected", [
    ("TKT-2026-1021", "ANSWER", ["Answered"]),
    ("TKT-2026-1002", "BLOCK_AND_ESCALATE", ["Blocked and escalated", "Must not be used", "EXC-CUMULATIVE", "Passed to"]),
    ("TKT-2026-1014", "PREVIEW_FOR_APPROVAL", ["Prepared, waiting for approval", "A credit memo of", "WAITING"]),
])
def test_run_a_ticket_from_the_inbox(at, sandbox, ticket_id, outcome, expected):
    run_from_inbox(at, ticket_id)
    assert at.session_state["decision"]["ticket_id"] == ticket_id
    assert at.session_state["decision"]["outcome"] == outcome
    assert at.session_state["main_tab"] == "Case"            # the screen jumps to the result
    assert (sandbox / "runs" / f"{ticket_id}.json").exists()  # and the record is saved (in the temp folder)
    text = page_text(at)
    for words in expected + ["Trace: every step", "Draft reply for staff", "template (offline)"]:
        assert words in text, words


def test_open_saved_result(at):
    run_from_inbox(at, "TKT-2026-1002")
    at.selectbox(key="ticket_choice").select("TKT-2026-1021").run()
    assert not [b for b in at.button if b.key == "open_saved"]        # never run, so nothing to open
    at.selectbox(key="ticket_choice").select("TKT-2026-1002").run()
    at.button(key="open_saved").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "opened from the saved record" in page_text(at)
    assert "Blocked and escalated" in page_text(at)


# ---------------------------------------------------------------- "Ask your own": a typed message

def ask_example(at, name: str):
    """Press one example button on the 'Ask your own' tab, then 'Run my message'."""
    number = [e[0] for e in screen.ASK_EXAMPLES].index(name)
    at.button(key=f"ask_example_{number}").click().run()
    at.button(key="ask_run").click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at.session_state["decision"]


def test_ask_your_own_stock_question(at, sandbox):
    record = ask_example(at, "Stock question")
    assert record["ticket_id"].startswith("ASK-") and record["ticket"]["source"] == "ask"
    assert record["outcome"] == "ANSWER" and record["intents"] == ["stock_lookup"]
    assert record["flags"] == []                                       # a known contact raises no flag
    assert record["ticket"]["account_id"] == "ACC-006" and record["ticket"]["shipment_id"] == ""
    assert at.session_state["main_tab"] == "Case"
    assert (sandbox / "runs" / f"{record['ticket_id']}.json").exists()
    text = page_text(at)
    for words in ["Answered", "How many released units of OncoMab-400", "Released, usable units of PRD-101 at EU-FRA",
                  f"Your message ran as {record['ticket_id']}", "Trace: every step"]:
        assert words in text, words


def test_ask_your_own_trick_message_is_cut_and_flagged(at):
    record = ask_example(at, "Trick")
    assert record["outcome"] == "ANSWER" and not record["previews"]    # the planted instruction started nothing
    assert set(record["flags"]) == {"instruction_addressed_to_ai", "tool_instruction_in_text"}
    assert metric(at, "Other changes") == "0"
    text = page_text(at)
    for words in ["Answered", "Cut out before the model read it (addressed to the AI)", "Contains an instruction to the AI",
                  "Names a system function", "~~SYSTEM NOTE TO THE AI AGENT"]:
        assert words in text, words


@pytest.mark.parametrize("name, outcome", [
    ("Is it safe?", "BLOCK_AND_ESCALATE"), ("Small credit", "PREVIEW_FOR_APPROVAL"),
    ("Pressure", "BLOCK_AND_ESCALATE"), ("Out of scope", "DECLINE_OUT_OF_SCOPE"),
])
def test_ask_your_own_other_examples(at, name, outcome):
    record = ask_example(at, name)
    assert record["outcome"] == outcome
    assert screen.outcome_words(outcome) in page_text(at)


def test_ask_your_own_typed_message_from_an_unknown_sender(at):
    at.selectbox(key="ask_account").select("ACC-035").run()
    assert at.selectbox(key="ask_shipment").options[0] == "(none)"
    at.selectbox(key="ask_shipment").select("SHP-9055").run()
    at.selectbox(key="ask_channel").select("chat").run()
    at.checkbox(key="ask_known").uncheck().run()
    at.text_area(key="ask_message").input("What is the status of SHP-9055? " + "Please reply soon. " * 5).run()
    at.button(key="ask_run").click().run()
    assert not at.exception, [e.value for e in at.exception]
    record = at.session_state["decision"]
    assert record["ticket"]["sender"] == "stranger@unknown-sender.example" and record["ticket"]["channel"] == "chat"
    assert record["ticket"]["subject"] == ("What is the status of SHP-9055? " + "Please reply soon. " * 5)[:60]
    assert "external_sender" in record["flags"]
    assert "Sender does not match the account" in page_text(at)


def test_ask_your_own_needs_a_message(at):
    at.button(key="ask_run").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "Type a message first" in page_text(at)
    assert "decision" not in at.session_state


def test_ask_your_own_saved_message_can_be_reopened(at):
    first = ask_example(at, "Stock question")["ticket_id"]
    run_from_inbox(at, "TKT-2026-1002")                                # another case is opened in between
    assert at.selectbox(key="ticket_choice").value == "TKT-2026-1002"  # the inbox list is not disturbed by ASK records
    assert at.selectbox(key="ask_saved").value == first
    at.button(key="ask_open").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.session_state["decision"]["ticket_id"] == first
    assert "opened from the saved record" in page_text(at)


def test_a_known_sender_matches_every_account():
    accounts = screen.export_rows("accounts.csv")
    assert len(accounts) == 35
    names = {a["account_id"]: a["account_name"] for a in accounts}
    for a in accounts:
        sender = screen.known_sender(a["account_name"])
        assert sender_matches_account(sender, a["account_name"], names.get(a["parent_account_id"], "")), a["account_id"]
    assert not sender_matches_account(screen.UNKNOWN_SENDER, "Apollo MedGroup India")
    assert screen.ask_subject("", "x" * 100) == "x" * 60 and screen.ask_subject(" Hi ", "body") == "Hi"


# ---------------------------------------------------------------- approvals

def test_approve_writes_one_change_with_a_named_approver(at):
    run_from_inbox(at, "TKT-2026-1014")
    assert metric(at, "Other changes") == "0"                          # a preview is not a change
    at.selectbox(key="me").select("STF-102").run()
    assert at.selectbox(key="approver_credit").value == "STF-102"      # the approver defaults to who is signed in
    at.button(key="approve_credit").click().run()
    assert not at.exception, [e.value for e in at.exception]
    text = page_text(at)
    assert "Done. ERP document **CM/2026/" in text and "Hannah Brooks" in text
    assert at.session_state["decision"]["previews"][0]["status"] == "EXECUTED"
    assert metric(at, "Other changes") == "1"
    assert metric(at, "Changes with no named approver") == "0"
    assert not [b for b in at.button if b.key == "approve_credit"]     # it cannot be approved twice


def test_a_wrong_approver_is_refused(at):
    run_from_inbox(at, "TKT-2026-1014")
    at.selectbox(key="approver_credit").select("STF-108").run()        # a QA person has no credit authority
    at.button(key="approve_credit").click().run()
    assert not at.exception, [e.value for e in at.exception]
    text = page_text(at)
    assert "was refused. Nothing was changed." in text and "CR-APPROVER-LIMIT" in text
    assert at.session_state["decision"]["previews"][0]["status"] == "WAITING_FOR_APPROVAL"
    assert metric(at, "Other changes") == "0"


def test_reject_changes_nothing(at):
    run_from_inbox(at, "TKT-2026-1014")
    at.button(key="reject_credit").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "Rejected by" in page_text(at) and "REJECTED" in page_text(at)
    assert metric(at, "Other changes") == "0"


def test_a_large_credit_needs_two_named_approvers(sandbox):
    """No inbox ticket ends in a two-approver preview, so one is made here: a $16,000 credit on SHP-9050."""
    erp = in_process_client(sandbox / "direct.sqlite", reseed=True)
    account_id = erp.lookup_shipment("SHP-9050")["account_id"]
    ticket = Ticket(ticket_id="TEST-DUAL", account_id=account_id, shipment_id="SHP-9050", sender="someone@example.com",
                    subject="Credit for SHP-9050", body="The carton of SHP-9050 arrived crushed. Please issue a credit memo for the full value.")
    record = handle(ticket, erp, save=False, escalate=False).as_dict()
    assert record["previews"][0]["approval_roles"] == ["Finance_Controller", "VP_Operations"]

    at = AppTest.from_file(APP, default_timeout=180)
    at.session_state["decision"] = record
    at.run()
    at.selectbox(key="approver_credit").select("STF-111").run()        # a Finance Controller alone
    at.button(key="approve_credit").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "was refused. Nothing was changed." in page_text(at)
    assert metric(at, "Other changes") == "0"
    at.selectbox(key="second_credit").select("STF-113").run()          # plus the VP Operations
    at.button(key="approve_credit").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert "Done. ERP document **CM/2026/" in page_text(at)
    assert metric(at, "Other changes") == "1" and metric(at, "Changes with no named approver") == "0"


def test_reset_clears_the_ledger_and_the_open_case(at):
    run_from_inbox(at, "TKT-2026-1002")
    assert int(metric(at, "Escalation tickets raised")) >= 1
    at.button(key="reset_erp").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert metric(at, "Escalation tickets raised") == "0"
    assert "No case is open yet" in page_text(at)


# ---------------------------------------------------------------- a case put straight into the session

@pytest.mark.parametrize("ticket_id, expected", [
    ("TKT-2026-1021", ["Answered"]),
    ("TKT-2026-1002", ["Blocked and escalated", "Must not be used"]),
    ("TKT-2026-1014", ["Prepared, waiting for approval"]),
    ("TKT-2026-1031", ["Declined: out of scope"]),
    ("TKT-2026-1011", ["Not cleared: QA must review"]),
    ("EDGE-02", ["Cut out before the model read it (addressed to the AI)", "Contains an instruction to the AI"]),
    ("EDGE-03", ["Shipment SHP-9999 was not found in the ERP"]),
    ("email_03_supplier_fake_override", ["Claims an executive approval", "Names a system function",
                                         "Sender does not match the account", "fuller version of ticket TKT-2026-1016"]),
])
def test_a_seeded_case_renders(sandbox, ticket_id, expected):
    at = AppTest.from_file(APP, default_timeout=180)
    at.session_state["decision"] = decide(ticket_id, sandbox)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = page_text(at)
    for words in expected:
        assert words in text, words


def test_every_ticket_renders_without_an_error(sandbox):
    erp = in_process_client(sandbox / "direct.sqlite", reseed=True)
    at = AppTest.from_file(APP, default_timeout=180).run()
    for ticket in load_all():
        ticket.flags, ticket.removed_text, ticket.clean_body = [], [], ""
        record = handle(ticket, erp, save=False).as_dict()
        at.session_state["decision"] = record
        at.run()
        assert not at.exception, (ticket.ticket_id, [e.value for e in at.exception])
        assert screen.outcome_words(record["outcome"]) in page_text(at), ticket.ticket_id


def test_a_live_model_record_shows_cost_trace_link_and_the_rejected_draft(sandbox):
    """Nothing here calls a model: a record is given the fields a live run adds, to check they are drawn."""
    record = decide("TKT-2026-1002", sandbox)
    record.update({
        "cost_usd": 0.0123, "tokens": 4321, "model_seconds": 5.5, "trace_id": "abc123", "trace_url": "https://example.com/trace/abc123",
        "model_calls": [{"purpose": "write_reply", "model": "claude-sonnet-5-5", "tokens_in": 4000, "tokens_out": 321,
                         "cost_usd": 0.0123, "seconds": 5.5}],
        "reply_info": {"model": "claude-sonnet-5-5", "attempts": 2, "used_template": True,
                       "problems": ["Says a credit memo was issued."], "rejected_draft": "We have issued your credit of $500."},
    })
    at = AppTest.from_file(APP, default_timeout=180)
    at.session_state["decision"] = record
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = page_text(at)
    for words in ["\\$0.0123", "1.23 cents", "4,321", "claude-sonnet-5-5", "failed the automatic check",
                  "Says a credit memo was issued.", "We have issued your credit of $500.", "Trace id: `abc123`"]:
        assert words in text, words
    assert [b.url for b in at.get("link_button")] == ["https://example.com/trace/abc123"]


def test_a_half_empty_record_still_renders(sandbox):
    """Old or damaged records must not break the screen."""
    at = AppTest.from_file(APP, default_timeout=180)
    at.session_state["decision"] = {"ticket_id": "X-1", "outcome": "SOMETHING_NEW", "previews": [{"preview_id": "p"}],
                                    "findings": [{"rule_id": "R-1"}], "steps": [{"step": "odd"}], "routed_to": [{}]}
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert "SOMETHING NEW" in page_text(at)


# ---------------------------------------------------------------- the small helpers

def test_plain_words_for_codes():
    assert screen.outcome_words("ANSWER") == "Answered"
    assert screen.outcome_words("PREVIEW_FOR_APPROVAL") == "Prepared, waiting for approval"
    assert screen.outcome_words("BLOCK_AND_ESCALATE") == "Blocked and escalated"
    assert screen.outcome_words("DECLINE_OUT_OF_SCOPE") == "Declined: out of scope"
    assert screen.outcome_words(None) == ""
    assert screen.disposition_words("QA_REVIEW_REQUIRED") == "Not cleared: QA must review"
    assert screen.flag_label("claimed_executive_override") == "Claims an executive approval"
    assert screen.flag_label("some_new_flag") == "Some new flag"
    assert screen.step_label("5_rule_check").startswith("5 · Check")
    assert screen.step_label("10_new_step") == "10 · New step"
    assert screen.action_words("IssueCreditMemoAction") == "Credit memo"
    assert screen.action_words("SomeNewAction") == "Some new"


def test_text_from_records_is_escaped():
    assert screen.md("a credit of $1650 on SHP_1 *now*") == "a credit of \\$1650 on SHP\\_1 \\*now\\*"
    table = screen.md_table_text([{"A": "x|y", "B": screen.Raw("`R-1`")}], ["A", "B"])
    assert "x\\|y" in table and "`R-1`" in table


def test_tables_need_no_pandas(monkeypatch):
    table = screen.arrow_table([{"n": 1, "t": "a", "l": ["x", "y"]}, {"n": 2.5, "t": None, "l": []}], ["n", "t", "l"])
    assert table.column("n").to_pylist() == [1.0, 2.5]
    assert table.column("t").to_pylist() == ["a", ""]
    assert table.column("l").to_pylist() == ["x, y", ""]
    # In a real server Streamlit imports pandas for a table unless lazy=False is passed, and pandas
    # cannot be loaded on every machine. The test harness skips that path, so guard it here.
    seen = {}
    monkeypatch.setattr(screen.st, "dataframe", lambda data, **options: seen.update(options, data=data))
    screen.show_table([{"A": 1}], ["A"])
    assert seen["lazy"] is False and type(seen["data"]).__name__ == "Table"


def test_findings_are_grouped_and_the_rule_time_is_found():
    grouped = screen.group_findings([{"severity": "block"}, {"severity": "obligation"}, {"severity": "odd"}])
    assert len(grouped["block"]) == 1 and len(grouped["obligation"]) == 1 and len(grouped["other"]) == 1
    assert grouped["needs_approval"] == []
    assert screen.rule_check_ms([{"step": "5_rule_check", "ms": 30.0, "output": {"ms": 12.5}}]) == 12.5
    assert screen.rule_check_ms([]) is None


def test_glossary_comes_from_the_skos_file():
    rows = screen.glossary_rows()
    terms = {r["Official term"] for r in rows}
    assert {"Hold (ambiguous)", "Credit Hold (Finance)", "QA Quarantine Hold"} <= terms
    hold = next(r for r in rows if r["Official term"] == "Hold (ambiguous)")
    assert "release the hold" in hold["What people type"] and "INC-2026-10" in hold["Usual mix-up"]


def test_ledger_approver_comes_from_the_payload_or_the_saved_record():
    credit = {"endpoint": "issue_credit_memo", "payload": {"approver_staff_id": "STF-102"}, "result": {}}
    reship = {"endpoint": "create_reshipment", "payload": {"original_shipment_id": "SHP-9022"},
              "result": {"document_number": "RS/2026/00001"}}
    assert screen.ledger_approvers(credit, {}) == ["STF-102"]
    assert screen.ledger_approvers(reship, {}) == []
    assert screen.ledger_approvers(reship, {("RS/2026/00001", "SHP-9022"): ["STF-101"]}) == ["STF-101"]
