"""The reply check refuses policy citations that are not in the decision packet.

The prompt asks the model to cite only the packet; this proves code enforces it, because a prompt
is a request and a check is a wall. Found in the 2026-12-11 inbox run: two replies cited real,
current sections (SOP-03 §3.3, SOP-05 §1) that the policy search had not returned.
"""

import json

import pytest

from northstar.reply import check_reply, cited_parts, uncited_in_packet

PACKET = {"policy": ["SOP-03 v4.0 §1", "SOP-03 v4.0 §3.2", "SOP-07 v2.0 §1 (effective 2026-05-01)",
                     'HANDBOOK "Product Class Stability Ceilings" (effective 2026-09-01)',
                     "MEMO-2026-10 item 1; SOP-02 v2.1 §1.1"], "outcome": "ANSWER", "executed": False}
TEXT = json.dumps(PACKET, ensure_ascii=False)


@pytest.mark.parametrize("reply,missing", [
    ("[SOP-03 v4.0 §1]", []),
    ("[SOP-03 v4.0 §1.5]", []),                          # a subsection of a section in the packet
    ("[SOP-03 v4.0 §3.2, §1]", []),                       # two sections of one document
    ("[HANDBOOK Product Class Stability Ceilings]", []),  # quote marks dropped
    ("[MEMO-2026-10 item 1; SOP-02 v2.1 §1.1]", []),
    ("[SOP-03 v4.0 §3.3]", ["SOP-03 v4.0 §3.3"]),         # a sibling of §3.2 is not in the packet
    ("[SOP-05 v3.0 §1]", ["SOP-05 v3.0 §1"]),             # a document the search never returned
    ("[SOP-02 v2.1 §1]", ["SOP-02 v2.1 §1"]),             # the parent of §1.1 is not the same thing
    ("Dear [customer name],", []),                        # brackets without a document are ignored
])
def test_citations_must_come_from_the_packet(reply, missing):
    assert uncited_in_packet(reply, TEXT) == missing


def test_comma_list_keeps_the_document():
    assert cited_parts("[SOP-03 v4.0 §3.2, §3.3]") == ["SOP-03 v4.0 §3.2", "SOP-03 v4.0 §3.3"]


def test_check_reply_reports_an_outside_citation():
    problems = check_reply("Credits over the limit are blocked [SOP-05 v3.0 §1].", PACKET)
    assert any("not in the decision packet" in p for p in problems)
