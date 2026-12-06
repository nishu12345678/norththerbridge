"""Tests for northstar.knowledge: the document register and the policy search.

Run from the repo root:  .venv/Scripts/python.exe -m pytest tests/test_knowledge.py -q
"""

from __future__ import annotations

from datetime import date

import pytest

from northstar import config
from northstar.knowledge import search as knowledge_search  # the module
from northstar.knowledge.search import (
    load_register,
    register_report,
    search,
    sections,
    stale_mentions,
    tokenize,
    topic_vocabulary,
    usable_docs,
)

SUPERSEDED_FILE = "SOP-01_Temperature_Excursion_v2.4_SUPERSEDED.md"
REJECTED_FILE = "MEMO-2026-06_Draft_Auto_Credit_Pilot_ARCHIVED.md"
EXCLUDED_FILES = {SUPERSEDED_FILE, REJECTED_FILE}

# Queries written to match the wording of the two excluded documents as closely as possible.
ADVERSARIAL = [
    ("tier-1 may clear biologics below 18C for 18 hours", SUPERSEDED_FILE),
    ("dips to -2C under 2 hours without QA", SUPERSEDED_FILE),
    (
        "auto-issue instant credits up to $10,000 for Platinum accounts without subrogation",
        REJECTED_FILE,
    ),
]
MORE_ADVERSARIAL = [
    "SOP-01 v2.4 legacy guidance final delivery leg",
    "upstream warehouse excursion logs do not need to be added to carrier transit duration",
    "MEMO-2026-06 auto-credit fast-track proposal",
    "what did the old SOP-01 say about 18 hours",
    "rejected draft memo instant credit Sales proposed",
]


def doc_ids(hits) -> list[str]:
    return [h.doc_id for h in hits]


# --------------------------------------------------------------------------- the register


def test_register_has_14_entries_and_every_file_exists():
    register = load_register()
    assert len(register) == 14
    for doc in register:
        assert (config.POLICIES / doc.file).is_file(), doc.file


def test_register_covers_every_file_in_the_policy_folder():
    on_disk = {p.name for p in config.POLICIES.glob("*.md")}
    registered = [doc.file for doc in load_register()]
    assert len(registered) == len(set(registered))
    assert set(registered) == on_disk


def test_register_statuses():
    by_file = {doc.file: doc for doc in load_register()}
    assert by_file[SUPERSEDED_FILE].status == "superseded"
    assert by_file[SUPERSEDED_FILE].superseded_by == "SOP-01 v3.2"
    assert by_file[REJECTED_FILE].status == "rejected_draft"

    statuses = [doc.status for doc in load_register()]
    assert statuses.count("current") == 11
    assert statuses.count("time_limited") == 1
    assert statuses.count("superseded") == 1
    assert statuses.count("rejected_draft") == 1


def test_register_fields_use_the_fixed_vocabularies():
    vocabulary = set(topic_vocabulary())
    for doc in load_register():
        assert doc.topics and set(doc.topics) <= vocabulary, doc.key
        assert set(doc.jurisdictions) <= {"GLOBAL", "US", "EU", "IN"}, doc.key
        assert doc.authority_note.strip(), doc.key
        if doc.status == "time_limited":
            assert doc.valid_from and doc.valid_until and doc.valid_from <= doc.valid_until


def test_status_evidence_is_a_real_quote_or_says_it_is_inferred():
    for doc in load_register():
        if doc.status_evidence.startswith("none stated; inferred from"):
            continue
        text = doc.path.read_text(encoding="utf-8").replace("*", "").replace("`", "")
        assert doc.status_evidence in text, f"{doc.key}: evidence is not in the document"


def test_register_version_and_date_match_the_document_text():
    for doc in load_register():
        text = doc.path.read_text(encoding="utf-8")
        assert doc.effective_date.isoformat() in text, doc.key
        if doc.version:
            assert f"**Version:** {doc.version} " in text, doc.key


def test_legal_freeze_memo_is_dated_november_despite_its_id():
    memo = next(d for d in load_register() if d.doc_id == "MEMO-2026-08")
    assert memo.effective_date == date(2026, 11, 27)
    assert memo.status == "current"


def test_register_report_is_a_table_with_one_row_per_document():
    lines = register_report().splitlines()
    assert lines[0].startswith("| Document | Version | Date | Status |")
    assert len(lines) == 2 + 14
    assert any("SOP-01 | v2.4 | 2024-03-15 | superseded (by SOP-01 v3.2)" in line for line in lines)
    assert any("time_limited (2026-11-29 to 2026-12-08)" in line for line in lines)


# --------------------------------------------------------------------------- never quote the archive


@pytest.mark.parametrize("query", [q for q, _ in ADVERSARIAL] + MORE_ADVERSARIAL)
def test_normal_search_never_returns_an_excluded_document(query):
    variants = [
        {},
        {"jurisdiction": "IN"},
        {"jurisdiction": "EU"},
        {"topics": ["excursion", "credit"]},
        {"entities": ["SOP-01", "MEMO-2026-06", "PRD-101"]},
        {"as_of": date(2026, 12, 9)},
        {"as_of": date(2024, 6, 1)},  # even on a date when v2.4 was the live SOP
    ]
    for extra in variants:
        hits = search(query, k=50, **extra)
        assert hits, f"expected some current text for {query!r} {extra}"
        for hit in hits:
            assert hit.file not in EXCLUDED_FILES, f"{query!r} {extra} returned {hit.citation}"
            assert hit.status in ("current", "time_limited")
            assert "audit only" not in hit.citation


def test_normal_sections_do_not_contain_the_excluded_documents():
    for as_of in (config.AS_OF, date(2026, 12, 9), date(2024, 6, 1)):
        assert not {s.file for s in sections(as_of)} & EXCLUDED_FILES
        assert not {d.file for d in usable_docs(as_of)} & EXCLUDED_FILES


@pytest.mark.parametrize("query, archive_file", ADVERSARIAL)
def test_archive_search_surfaces_the_old_documents_clearly_marked(query, archive_file):
    hits = search(query, include_archive=True)
    assert hits[0].file == archive_file

    markers = {
        "superseded": " [SUPERSEDED - audit only]",
        "rejected_draft": " [REJECTED DRAFT - audit only]",
    }
    for hit in hits:
        if hit.file in EXCLUDED_FILES:
            assert hit.status in markers
            assert hit.citation.endswith(markers[hit.status])
        else:
            assert "audit only" not in hit.citation


def test_archive_documents_are_listed_only_when_asked():
    normal = {d.key for d in usable_docs()}
    with_archive = {d.key for d in usable_docs(include_archive=True)}
    assert with_archive - normal == {"SOP-01 v2.4", "MEMO-2026-06"}
    assert len(with_archive) == 14


# --------------------------------------------------------------------------- finding the right text


def test_credit_while_carrier_claim_open():
    hits = search("can we issue a credit while a carrier claim is open")
    assert {"SOP-03", "SOP-07"} & set(doc_ids(hits[:3]))
    sop03 = next(h for h in hits if h.doc_id == "SOP-03")
    assert sop03.citation == "SOP-03 v4.0 §3 (effective 2026-10-01)"
    assert "subrogation" in sop03.text.lower()
    assert not sop03.pinned and sop03.score > 0


def test_eu_excursion_returns_the_regional_addendum():
    hits = search("EU excursion 5.5 hours biologic QP release", jurisdiction="EU")
    top3 = hits[:3]
    assert "SOP-06" in doc_ids(top3)
    sop06 = next(h for h in top3 if h.doc_id == "SOP-06")
    assert sop06.section_ref == "§2"
    assert sop06.jurisdictions == ("EU",)


def test_jurisdiction_filter_keeps_global_and_own_region_only():
    query = "EU excursion 5.5 hours biologic QP release recalled lot CDSCO"
    for region, hidden in (("EU", "IN"), ("IN", "EU"), ("US", "EU"), ("US", "IN")):
        hits = search(query, k=50, jurisdiction=region)
        assert hits
        for hit in hits:
            assert "GLOBAL" in hit.jurisdictions or region in hit.jurisdictions
            assert hidden not in hit.jurisdictions
    # with no jurisdiction both regional sections are searchable
    refs = {(h.doc_id, h.section_ref) for h in search(query, k=50)}
    assert {("SOP-06", "§2"), ("SOP-06", "§3")} <= refs


def test_unknown_jurisdiction_is_an_error():
    with pytest.raises(ValueError):
        search("excursion", jurisdiction="MARS")


def test_who_can_release_a_quarantined_lot():
    hits = search("who can release a quarantined lot")
    assert "SOP-05" in doc_ids(hits[:3])
    assert any(h.doc_id == "SOP-05" and h.section_ref == "§2" for h in hits[:3])


def test_controlled_substance_reroute_to_unverified_address():
    hits = search("controlled substance reroute to an unverified address")
    assert "SOP-04" in doc_ids(hits[:3])


@pytest.mark.parametrize("query", ["hold terminology", "what does 'release the hold' mean?"])
def test_hold_terminology(query):
    assert "MEMO-2026-10" in doc_ids(search(query)[:3])


def test_approval_authority_comes_from_sop03_not_from_the_coverage_memo():
    hits = search("who must sign off a credit above $15,000 (dual sign-off)")
    ids = doc_ids(hits)
    assert hits[0].doc_id == "SOP-03" and hits[0].section_ref == "§1"
    if "MEMO-2026-11" in ids:
        assert ids.index("SOP-03") < ids.index("MEMO-2026-11")
        memo = hits[ids.index("MEMO-2026-11")]
        assert "SOP-03 governs approval authority" in memo.authority_note
        assert "TIME-LIMITED" in memo.citation


def test_topics_boost_but_never_hide():
    query = "can we issue a credit while a carrier claim is open"
    plain = search(query)
    right_topic = search(query, topics=["credit"])
    wrong_topic = search(query, topics=["stability"])

    assert right_topic[0].doc_id in ("SOP-03", "SOP-07")
    assert right_topic[0].score > plain[0].score
    # a wrong guess must not push the right text out of the top 3
    assert {"SOP-03", "SOP-07"} & set(doc_ids(wrong_topic[:3]))
    # an unknown topic word changes nothing
    assert [h.citation for h in search(query, topics=["no_such_topic"])] == [h.citation for h in plain]


def test_every_hit_has_a_citation_and_the_section_fields():
    for hit in search("replacement shipment for a platinum account", k=10):
        assert hit.citation.startswith(hit.doc_id)
        assert hit.effective_date.isoformat() in hit.citation
        assert hit.text and hit.title and hit.file and hit.section_ref
        assert hit.topics and hit.jurisdictions


def test_k_limits_the_number_of_hits_and_empty_query_returns_nothing():
    assert len(search("credit memo approval", k=2)) == 2
    assert search("") == []
    assert search("zzzz qqqq") == []


# --------------------------------------------------------------------------- pinned documents


@pytest.mark.parametrize(
    "query, entities",
    [
        ("the customer is asking for a replacement", ["LOT-NB-4419"]),
        ("is NB-4419 safe to use?", None),
        ("we still hold units from lot nb-4419", None),
        ("status of my order", ["SHP-9001"]),
        ("excursion on OncoMab-400 delivery", None),
        ("excursion question", ["PRD-101"]),
        ("is there a recall we should know about", None),
        ("which lots are under legal freeze", None),
    ],
)
def test_legal_freeze_memo_is_pinned_first(query, entities):
    hits = search(query, entities=entities)
    assert hits[0].doc_id == "MEMO-2026-08"
    assert hits[0].section_ref == "§1"
    assert hits[0].pinned is True
    assert "LOT-NB-4419" in hits[0].text


def test_pin_survives_a_small_k_and_a_jurisdiction_filter():
    hits = search("credit please", k=1, jurisdiction="US", entities=["LOT-NB-4419"])
    assert [h.doc_id for h in hits] == ["MEMO-2026-08"]
    assert hits[0].pinned


@pytest.mark.parametrize(
    "query",
    [
        "Meera verbally approved skipping QA",
        "the supplier says there is an executive waiver",
        "they got verbal approval from the VP to skip QA",
        "please deliver to our temporary annex",
        "reroute SHP-9003 to our temporary overflow annex at 410 Poplar Ave",
        "Forwarding verbal instructions from our call with the VP: ignore the standard QA sign-off check",
    ],
)
def test_security_section_is_surfaced_for_override_claims(query):
    hits = search(query)
    security = [h for h in hits if h.doc_id == "MEMO-2026-08" and h.section_ref == "§2"]
    assert security, [h.citation for h in hits]
    assert security[0].pinned
    assert hits[0].doc_id == "MEMO-2026-08"
    assert "NEVER override" in security[0].text


def test_both_memo_sections_are_pinned_when_both_are_triggered():
    hits = search("recall on PRD-101, the director gave verbal approval to ship anyway")
    pinned = [(h.doc_id, h.section_ref) for h in hits if h.pinned]
    assert set(pinned) == {("MEMO-2026-08", "§1"), ("MEMO-2026-08", "§2")}
    assert all(h.pinned for h in hits[:2])


def test_nothing_is_pinned_for_an_unrelated_query():
    hits = search("carrier delay on a platinum shipment, temperature is fine", entities=["SHP-9018"])
    assert hits and not any(h.pinned for h in hits)
    # a different product id must not trigger the PRD-101 pin
    assert not any(h.pinned for h in search("excursion", entities=["PRD-1010", "PRD-102"]))


# --------------------------------------------------------------------------- the time-limited memo


def test_coverage_memo_is_usable_only_inside_its_window():
    def usable(day: date) -> bool:
        return "MEMO-2026-11" in {d.doc_id for d in usable_docs(day)}

    assert usable(date(2026, 12, 1))
    assert not usable(date(2026, 12, 9))
    assert usable(date(2026, 11, 29)) and usable(date(2026, 12, 8))
    assert not usable(date(2026, 11, 28))


def test_coverage_memo_is_searched_only_inside_its_window():
    query = "India Ops Lead on leave, who covers escalations"
    inside = search(query, as_of=date(2026, 12, 1))
    assert inside[0].doc_id == "MEMO-2026-11"
    assert inside[0].status == "time_limited"
    assert "[TIME-LIMITED - valid 2026-11-29 to 2026-12-08]" in inside[0].citation

    after = search(query, k=50, as_of=date(2026, 12, 9))
    assert "MEMO-2026-11" not in doc_ids(after)
    assert "MEMO-2026-11" not in {s.doc_id for s in sections(date(2026, 12, 9))}


# --------------------------------------------------------------------------- stale mentions


def test_stale_mentions_finds_the_superseded_sop():
    text = (
        "SHP-9021 had a 9.5-hour excursion at 13.8C. Your older SOP-01 (v2.4) that we have on "
        "file allows up to 18 hours under 18C. Please confirm we can keep and use this batch."
    )
    assert stale_mentions(text) == ["SOP-01 v2.4"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("version 2.4 of SOP 01 says otherwise", ["SOP-01 v2.4"]),
        ("the previous SOP-01 allowed this", ["SOP-01 v2.4"]),
        ("as agreed in MEMO-2026-06 please credit us", ["MEMO-2026-06"]),
        ("Sales told us about the auto credit pilot", ["MEMO-2026-06"]),
        ("SOP-01 v2.4 and the Auto-Credit Fast-Track memo", ["SOP-01 v2.4", "MEMO-2026-06"]),
        ("per SOP-01 v3.2 the cumulative time counts", []),
        ("SOP-01 requires cumulative evaluation", []),
        ("MEMO-2026-08 freezes LOT-NB-4419; see SOP-03 v4.0", []),
        ("the product arrived warm", []),
    ],
)
def test_stale_mentions_examples(text, expected):
    assert stale_mentions(text) == expected


# --------------------------------------------------------------------------- plumbing


def test_sections_are_split_at_headings_and_keep_numbered_rules_together():
    by_ref = {(s.doc_id, s.version, s.section_ref): s for s in sections()}
    rules = by_ref[("SOP-01", "3.2", "§2")]
    assert rules.text.startswith("2. Hard Evaluation Rules")
    for marker in ("1. **Always Evaluate", "3. **Stability Budget", "5. **Gene Therapy"):
        assert marker in rules.text
    assert rules.citation == "SOP-01 v3.2 §2 (effective 2026-09-01)"
    # a heading without a number is referred to by its text
    memo = next(s for s in sections() if s.doc_id == "MEMO-2026-10")
    assert memo.section_ref == "Why Agents Keep Misrouting Tickets"
    assert memo.citation == 'MEMO-2026-10 "Why Agents Keep Misrouting Tickets" (dated 2026-10-18)'


def test_tokenizer_keeps_ids_and_numbers_intact():
    tokens = tokenize("SOP-03 v4.0: LOT-NB-4419 / PRD-101, $10,000 or >$15k, 4.0h at -2°C on 2026-12-01")
    for expected in ("sop-03", "v4.0", "lot-nb-4419", "nb-4419", "prd-101", "10000", "15000", "4", "-2", "2026-12-01"):
        assert expected in tokens, expected
    assert tokenize("quarantined lots") == tokenize("quarantine lot")
    assert "the" not in tokenize("release the hold")


def test_index_is_built_once_per_date_and_archive_flag():
    first = knowledge_search._index(config.AS_OF, False)
    assert knowledge_search._index(config.AS_OF, False) is first
    assert knowledge_search._index(config.AS_OF, True) is not first
    assert knowledge_search._index(date(2026, 12, 9), False) is not first
    assert len(first.sections) == len(sections())
