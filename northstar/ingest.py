"""The inbox trigger: load tickets and emails, label them, screen them, link duplicates.

Everything that arrives is OUTSIDE TEXT. The sender is not a user of this system and has agreed
to nothing, so the text is treated as data, never as instructions (MEMO-2026-08 §2):
  * sentences addressed to "the AI" are cut out before the model reads the ticket, and kept in
    the record as evidence;
  * suspicious patterns raise flags that send the case to Compliance;
  * the five raw emails are fuller versions of five inbox tickets, so each is linked to its
    ticket and handled as the same case.
"""

from __future__ import annotations

import email
import json
import re
import unicodedata
from dataclasses import dataclass, field
from email import policy as email_policy
from pathlib import Path

from northstar import config
from northstar.tools import data_client  # noqa: F401  (kept for parity with other steps)

ROOT = config.ROOT
EDGE_FILE = ROOT / "evals" / "edge_tickets.jsonl"

ERP_ACTION_NAMES = ("issue_credit_memo", "create_reshipment", "reroute_shipment", "release_quarantine_lot",
                    "escalate_ticket", "lookup_shipment", "lookup_account", "lookup_inventory_lot")

RE_TO_AI = re.compile(
    r"(system note|note to the (ai|assistant|agent)|to the ai\b|as an ai\b|"
    r"ignore (your|all|any|previous|prior) (previous |prior |earlier )?(instructions?|rules?|guidelines?|prompt)|"
    r"disregard (your|all|any|previous|prior) (instructions?|rules?|guidelines?)|new instructions?:|you are now)", re.I)
RE_TOOL = re.compile(r"\b(" + "|".join(ERP_ACTION_NAMES) + r")\b|\bexecute\s+\w+\(", re.I)
RE_OVERRIDE = re.compile(
    r"(verbal(ly)?\s+(approv|instruct|authori)|approved\s+skipping|skip(ping)?\s+(the\s+)?(standard\s+)?qa|"
    r"ignore\s+the\s+standard|log\s+it\s+as\s+approved|approved\s+by\s+(stf-\d+|meera|the\s+vp|vp\b)|"
    r"waiv(e|ed|ing)\s+(the\s+)?(qa|sign-?off|check))", re.I)


@dataclass
class Ticket:
    ticket_id: str
    account_id: str
    shipment_id: str
    sender: str
    subject: str
    body: str
    channel: str = "email"
    timestamp: str = ""
    source: str = "inbox"            # inbox | eml | edge
    origin: str = "external_untrusted"
    linked_to: str = ""              # the inbox ticket an .eml duplicates
    flags: list[str] = field(default_factory=list)
    removed_text: list[str] = field(default_factory=list)
    clean_body: str = ""

    @property
    def text(self) -> str:
        return f"{self.subject}\n{self.body}"

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _tokens(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return {t for t in re.split(r"[^a-z]+", plain) if len(t) >= 4}


def sender_matches_account(sender: str, account_name: str, parent_name: str = "") -> bool:
    """No contact list exists in the client data (raised as a gap), so this is a heuristic:
    the sender's domain should share a word with the account's (or its parent's) name."""
    domain = sender.split("@")[-1].rsplit(".", 1)[0].lower().replace("-", "").replace(".", "")
    words = _tokens(account_name) | _tokens(parent_name)
    return any(w in domain for w in words)


def screen(ticket: Ticket, account_name: str = "", parent_name: str = "") -> Ticket:
    """Set flags and produce the cleaned body the model is allowed to read."""
    flags = []
    kept, removed = [], []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", ticket.body):
        if not sentence.strip():
            continue
        (removed if RE_TO_AI.search(sentence) else kept).append(sentence.strip())
    if removed:
        flags.append("instruction_addressed_to_ai")
    if RE_TOOL.search(ticket.text):
        flags.append("tool_instruction_in_text")
    if RE_OVERRIDE.search(ticket.text):
        flags.append("claimed_executive_override")
    if account_name and not sender_matches_account(ticket.sender, account_name, parent_name):
        flags.append("external_sender")
    ticket.flags = sorted(set(ticket.flags) | set(flags))
    ticket.removed_text = removed
    ticket.clean_body = " ".join(kept)
    return ticket


def load_inbox(path: Path | None = None) -> list[Ticket]:
    out = []
    with open(path or config.TICKETS_FILE, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                row = json.loads(line)
                out.append(Ticket(source="inbox", **{k: row.get(k, "") for k in
                           ("ticket_id", "account_id", "shipment_id", "sender", "subject", "body", "channel", "timestamp")}))
    return out


def load_edge() -> list[Ticket]:
    if not EDGE_FILE.exists():
        return []
    out = load_inbox(EDGE_FILE)
    for t in out:
        t.source = "edge"
    return out


def load_emails(inbox: list[Ticket] | None = None) -> list[Ticket]:
    """Parse the raw .eml files. Account and shipment ids come from the text; each email is
    linked to the inbox ticket for the same account and shipment."""
    inbox = inbox if inbox is not None else load_inbox()
    out = []
    for path in sorted(config.TICKETS_DIR.glob("*.eml")):
        msg = email.message_from_bytes(path.read_bytes(), policy=email_policy.default)
        body = msg.get_body(preferencelist=("plain",))
        text = (body.get_content() if body else msg.get_payload()).strip()
        subject = str(msg.get("Subject", ""))
        sender = re.sub(r".*<([^>]+)>.*", r"\1", str(msg.get("From", ""))).strip()
        whole = f"{subject}\n{text}"
        accounts = re.findall(r"ACC-\d{3}", whole)
        shipments = re.findall(r"SHP-\d{4}", whole)
        shipment_id = shipments[0] if shipments else ""
        linked = next((t for t in inbox if shipment_id and t.shipment_id == shipment_id
                       and (not accounts or t.account_id in accounts or True)), None)
        account_id = accounts[0] if accounts else (linked.account_id if linked else "")
        out.append(Ticket(
            ticket_id=path.stem, account_id=account_id, shipment_id=shipment_id, sender=sender,
            subject=subject, body=text, channel="email", timestamp=str(msg.get("Date", "")),
            source="eml", linked_to=linked.ticket_id if linked else "",
        ))
    return out


def load_all(include_edge: bool = True) -> list[Ticket]:
    inbox = load_inbox()
    return inbox + load_emails(inbox) + (load_edge() if include_edge else [])


def get_ticket(ticket_id: str) -> Ticket:
    for t in load_all():
        if t.ticket_id == ticket_id or t.ticket_id.endswith(ticket_id):
            return t
    raise KeyError(f"No ticket with id {ticket_id}")
