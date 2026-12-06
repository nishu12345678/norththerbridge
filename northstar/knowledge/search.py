"""Policy knowledge for the Northstar pilot: a document register plus keyword search.

How it works, in order:

1. ``register.yaml`` is a hand-checked list of all 14 policy documents. It records each
   document's status (current, time_limited, superseded, rejected_draft). The status comes
   from this register, never from the filename.
2. Only documents that are usable on the given date are split into sections (one section per
   ``##`` heading) and put into a BM25 keyword index. Superseded and rejected documents are
   not in the normal index at all, so normal search cannot return them.
3. ``search()`` returns the best sections as ``Hit`` objects. Every hit carries a citation.
   A few documents are "pinned": when a trigger (for example a recalled lot id) appears in
   the query or in the entity ids, their section is placed first whatever its score.

Numeric limits used for decisions come from the data files, not from this text. This module
supplies quotable policy text and citations for replies and for the audit trail.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml
from rank_bm25 import BM25Okapi

from northstar import config

REGISTER_FILE = Path(__file__).with_name("register.yaml")

STATUSES = ("current", "superseded", "rejected_draft", "time_limited")
ARCHIVE_STATUSES = ("superseded", "rejected_draft")
JURISDICTIONS = ("GLOBAL", "US", "EU", "IN")
DATE_LABELS = ("effective", "dated", "last updated")

ARCHIVE_MARKERS = {
    "superseded": " [SUPERSEDED - audit only]",
    "rejected_draft": " [REJECTED DRAFT - audit only]",
}

# A section of a document whose topics match the requested topics gets its score multiplied
# by this. It is a nudge, not a filter: a wrong topic guess cannot hide the right text.
TOPIC_BOOST = 1.3


# --------------------------------------------------------------------------- data classes


@dataclass(frozen=True)
class DocEntry:
    """One row of the document register (one policy file)."""

    doc_id: str
    file: str
    title: str
    version: str | None
    effective_date: date
    date_label: str
    status: str
    valid_from: date | None
    valid_until: date | None
    superseded_by: str | None
    owner: str | None
    jurisdictions: tuple[str, ...]
    topics: tuple[str, ...]
    authority_note: str
    pin_when: tuple[str, ...]
    status_evidence: str
    pin_sections: tuple[tuple[str, tuple[str, ...]], ...] = ()
    section_jurisdictions: tuple[tuple[str, tuple[str, ...]], ...] = ()
    stale_aliases: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """Unique name of this document version, e.g. "SOP-01 v2.4" or "MEMO-2026-06"."""
        return f"{self.doc_id} v{self.version}" if self.version else self.doc_id

    @property
    def path(self) -> Path:
        """Full path of the document file."""
        return config.POLICIES / self.file

    @property
    def is_archive(self) -> bool:
        """True for superseded and rejected documents (audit use only)."""
        return self.status in ARCHIVE_STATUSES

    def usable_on(self, as_of: date) -> bool:
        """True if the document is in force on ``as_of`` (archive documents never are)."""
        if self.status == "current":
            return True
        if self.status == "time_limited":
            return self.valid_from <= as_of <= self.valid_until
        return False


@dataclass(frozen=True)
class Section:
    """One section of one document: the unit that is searched and quoted."""

    doc_id: str
    version: str | None
    title: str  # document title
    section_ref: str  # "§2" for a numbered heading, otherwise the heading text
    text: str  # heading plus body, markdown kept so it can be quoted
    file: str
    status: str
    jurisdictions: tuple[str, ...]
    topics: tuple[str, ...]
    effective_date: date
    authority_note: str
    citation: str


@dataclass(frozen=True)
class Hit(Section):
    """A search result: a Section plus its score and whether it was pinned."""

    score: float = 0.0
    pinned: bool = False


# --------------------------------------------------------------------------- the register


def _to_date(value: object) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _pairs(mapping: dict | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Turn {"§1": [a, b]} into (("§1", ("a", "b")),) so a DocEntry stays read-only."""
    return tuple((str(ref), tuple(values)) for ref, values in (mapping or {}).items())


@lru_cache(maxsize=1)
def _register() -> tuple[DocEntry, ...]:
    raw = yaml.safe_load(REGISTER_FILE.read_text(encoding="utf-8"))
    vocabulary = set(raw["topic_vocabulary"])
    entries: list[DocEntry] = []
    for row in raw["documents"]:
        entry = DocEntry(
            doc_id=row["doc_id"],
            file=row["file"],
            title=row["title"],
            version=None if row["version"] is None else str(row["version"]),
            effective_date=_to_date(row["effective_date"]),
            date_label=row.get("date_label", "effective"),
            status=row["status"],
            valid_from=_to_date(row["valid_from"]),
            valid_until=_to_date(row["valid_until"]),
            superseded_by=row["superseded_by"],
            owner=row["owner"],
            jurisdictions=tuple(row["jurisdictions"]),
            topics=tuple(row["topics"]),
            authority_note=row["authority_note"],
            pin_when=tuple(t.lower() for t in row["pin_when"]),
            status_evidence=row["status_evidence"],
            pin_sections=_pairs(row.get("pin_sections")),
            section_jurisdictions=_pairs(row.get("section_jurisdictions")),
            stale_aliases=tuple(a.lower() for a in row.get("stale_aliases", [])),
        )
        _check_entry(entry, vocabulary)
        entries.append(entry)

    keys = [e.key for e in entries]
    if len(keys) != len(set(keys)):
        raise ValueError(f"register.yaml: duplicate document keys in {keys}")
    return tuple(entries)


def _check_entry(entry: DocEntry, vocabulary: set[str]) -> None:
    """Fail loudly on a register mistake instead of searching with a wrong register."""
    where = f"register.yaml: {entry.key}"
    if entry.status not in STATUSES:
        raise ValueError(f"{where}: unknown status {entry.status!r}")
    if entry.date_label not in DATE_LABELS:
        raise ValueError(f"{where}: unknown date_label {entry.date_label!r}")
    if entry.status == "time_limited" and not (entry.valid_from and entry.valid_until):
        raise ValueError(f"{where}: time_limited needs valid_from and valid_until")
    if entry.status == "superseded" and not entry.superseded_by:
        raise ValueError(f"{where}: superseded needs superseded_by")
    if not entry.path.is_file():
        raise ValueError(f"{where}: file not found: {entry.path}")

    regions = set(entry.jurisdictions)
    for _, values in entry.section_jurisdictions:
        regions |= set(values)
    if not regions or not regions <= set(JURISDICTIONS):
        raise ValueError(f"{where}: jurisdictions must come from {JURISDICTIONS}")
    if not set(entry.topics) <= vocabulary:
        raise ValueError(f"{where}: topics not in topic_vocabulary: {set(entry.topics) - vocabulary}")

    if entry.pin_sections:
        section_triggers = {t for _, triggers in entry.pin_sections for t in triggers}
        if section_triggers != set(entry.pin_when):
            raise ValueError(f"{where}: pin_sections must list exactly the pin_when triggers")
    if entry.is_archive and entry.pin_when:
        raise ValueError(f"{where}: an archive document must not be pinned")


def load_register() -> list[DocEntry]:
    """Return all 14 register entries, in the order they appear in register.yaml."""
    return list(_register())


def topic_vocabulary() -> list[str]:
    """Return the fixed list of topic words a document (or a search) may use."""
    raw = yaml.safe_load(REGISTER_FILE.read_text(encoding="utf-8"))
    return list(raw["topic_vocabulary"])


def usable_docs(as_of: date = config.AS_OF, include_archive: bool = False) -> list[DocEntry]:
    """Return the documents that may be searched on ``as_of``.

    That is every ``current`` document plus every ``time_limited`` document whose window
    contains ``as_of``. Superseded and rejected documents are added only when
    ``include_archive`` is True (for audit questions such as "what did the old SOP say?").
    """
    return [d for d in _register() if d.usable_on(as_of) or (include_archive and d.is_archive)]


def register_report() -> str:
    """Return the register as a short markdown table (for the scope document)."""
    lines = [
        "| Document | Version | Date | Status | Authority note |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for doc in _register():
        status = doc.status
        if doc.status == "time_limited":
            status += f" ({doc.valid_from} to {doc.valid_until})"
        elif doc.superseded_by:
            status += f" (by {doc.superseded_by})"
        version = f"v{doc.version}" if doc.version else "-"
        lines.append(
            f"| {doc.doc_id} | {version} | {doc.effective_date} | {status} | {doc.authority_note} |"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- sections

_HEADING = re.compile(r"^##\s+(.*\S)\s*$")
_NUMBERED_HEADING = re.compile(r"^(\d+)[.)]\s+")


def _citation(doc: DocEntry, section_ref: str) -> str:
    """Build e.g. "SOP-03 v4.0 §3 (effective 2026-10-01)"."""
    ref = section_ref if section_ref.startswith("§") else f'"{section_ref}"'
    text = f"{doc.key} {ref} ({doc.date_label} {doc.effective_date})"
    if doc.status == "time_limited":
        text += f" [TIME-LIMITED - valid {doc.valid_from} to {doc.valid_until}]"
    return text + ARCHIVE_MARKERS.get(doc.status, "")


def _split(doc: DocEntry) -> list[Section]:
    """Split one document into sections at its ``##`` headings.

    Numbered rules stay with the heading they belong to. The lines above the first heading
    (title, version, dates) are not a section: that information is in the register.
    """
    lines = doc.path.read_text(encoding="utf-8").splitlines()
    blocks: list[tuple[str, list[str]]] = []  # (heading, body lines)
    for line in lines:
        match = _HEADING.match(line)
        if match:
            blocks.append((match.group(1), []))
        elif blocks:
            blocks[-1][1].append(line)
    if not blocks:  # a document with no "##" headings is one section
        blocks = [("Full text", [line for line in lines if not line.startswith("# ")])]

    overrides = dict(doc.section_jurisdictions)
    result: list[Section] = []
    for heading, body in blocks:
        numbered = _NUMBERED_HEADING.match(heading)
        section_ref = f"§{numbered.group(1)}" if numbered else heading
        result.append(
            Section(
                doc_id=doc.doc_id,
                version=doc.version,
                title=doc.title,
                section_ref=section_ref,
                text=(heading + "\n" + "\n".join(body)).strip(),
                file=doc.file,
                status=doc.status,
                jurisdictions=overrides.get(section_ref, doc.jurisdictions),
                topics=doc.topics,
                effective_date=doc.effective_date,
                authority_note=doc.authority_note,
                citation=_citation(doc, section_ref),
            )
        )
    return result


# --------------------------------------------------------------------------- tokenizer

_STOPWORDS = frozenset(
    "a an the and or of to in on for is are be was were it its this that these those with as at "
    "by from we you your our us i me my can could may do does did will would should if any all "
    "what which who whom how when where there here have has had so than then".split()
)

# Tried in this order: a date, a version such as v3.2, a number with an optional unit
# (18C, 4.0h, $15k, -2C), then a word or id (sop-03, lot-nb-4419, release_quarantine_lot).
_TOKEN = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"|v\d+(?:\.\d+)+"
    r"|(?<![a-z0-9])-?\$?\d[\d,]*(?:\.\d+)?[a-z]*"
    r"|[a-z][a-z0-9_]*(?:-[a-z0-9_]+)*"
)
_NUMBER = re.compile(r"(-?)\$?(\d[\d,]*(?:\.\d+)?)([a-z]*)")
_SPELLING = {"licens": "licenc"}  # US "license" -> "licence", as the documents spell it


def _stem(word: str) -> str:
    """Strip a few endings so "quarantined" finds "quarantine" and "credits" finds "credit"."""
    if len(word) > 3:
        for ending in ("ing", "ed", "es", "s"):
            if ending == "s" and word.endswith("ss"):
                break
            if word.endswith(ending) and len(word) - len(ending) >= 3:
                word = word[: -len(ending)]
                # "skipping" -> "skipp" -> "skip"
                if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
                    word = word[:-1]
                break
        if len(word) > 3 and word.endswith("e"):
            word = word[:-1]
    return _SPELLING.get(word, word)


def _plain_word(word: str) -> list[str]:
    """Tokens for a word without hyphens; tool names like issue_credit_memo are split up."""
    parts = [p for p in word.split("_") if p]
    return [_stem(p) for p in parts if p not in _STOPWORDS and len(p) > 1]


def _number(raw: str) -> str:
    """Normalise a number: "$10,000" -> "10000", "4.0h" -> "4", "$15k" -> "15000", "-2C" -> "-2"."""
    sign, digits, unit = _NUMBER.fullmatch(raw).groups()
    value = float(digits.replace(",", ""))
    if unit == "k":
        value *= 1000
    text = str(int(value)) if value == int(value) else str(value)
    return sign + text


def tokenize(text: str) -> list[str]:
    """Turn text into search tokens.

    Lowercases, keeps ids such as ``sop-03``, ``lot-nb-4419`` and ``prd-101`` whole, keeps
    numbers whole (without currency signs, commas or units), drops very common words and
    strips a few word endings.
    """
    text = text.lower().replace("°", "").replace("−", "-")
    text = text.replace("–", " ").replace("—", " ")
    tokens: list[str] = []
    for raw in _TOKEN.findall(text):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}|v\d+(?:\.\d+)+", raw):
            tokens.append(raw)
        elif not raw[0].isalpha():
            tokens.append(_number(raw))
        elif "-" in raw and any(ch.isdigit() for ch in raw):
            tokens.append(raw)  # an id: keep it whole
            if raw.startswith("lot-"):
                tokens.append(raw[4:])  # "lot-nb-4419" is also written "NB-4419"
            # "oncomab-400" should also be found by "oncomab"
            tokens += [_stem(p) for p in raw.split("-") if p.isalpha() and len(p) >= 4]
        else:
            for part in raw.split("-"):  # "sign-off" -> "sign", "off"
                tokens += _plain_word(part)
    return tokens


# --------------------------------------------------------------------------- the index


@dataclass(frozen=True)
class _Index:
    docs: tuple[DocEntry, ...]
    sections: tuple[Section, ...]
    bm25: BM25Okapi | None


_INDEX_CACHE: dict[tuple[date, bool], _Index] = {}


def _index(as_of: date, include_archive: bool) -> _Index:
    """Build the index on first use and keep one per (as_of, include_archive)."""
    cache_key = (as_of, include_archive)
    if cache_key not in _INDEX_CACHE:
        docs = usable_docs(as_of, include_archive)
        all_sections = [section for doc in docs for section in _split(doc)]
        # The document id and title are indexed with every section so that a query naming
        # the document ("SOP-03", "terminology") finds its sections.
        corpus = [tokenize(f"{s.doc_id} {s.title}\n{s.text}") for s in all_sections]
        bm25 = BM25Okapi(corpus) if corpus else None
        _INDEX_CACHE[cache_key] = _Index(tuple(docs), tuple(all_sections), bm25)
    return _INDEX_CACHE[cache_key]


def clear_cache() -> None:
    """Forget the cached register and indexes (call after editing register.yaml)."""
    _register.cache_clear()
    _INDEX_CACHE.clear()


def sections(as_of: date = config.AS_OF, include_archive: bool = False) -> list[Section]:
    """Return every section of every document that is usable on ``as_of``."""
    return list(_index(as_of, include_archive).sections)


# --------------------------------------------------------------------------- search


def _trigger_found(trigger: str, haystack: str) -> bool:
    """True if ``trigger`` occurs in ``haystack`` at the start of a word.

    "recall" matches "recalled"; "prd-101" does not match "prd-1012".
    """
    pattern = r"(?<![a-z0-9])" + re.escape(trigger)
    if trigger[-1].isdigit():
        pattern += r"(?![0-9])"
    return re.search(pattern, haystack) is not None


def _pinned_sections(index: _Index, haystack: str, scores: list[float]) -> list[int]:
    """Return the positions of sections that a pin trigger forces into the result."""
    pinned: list[int] = []
    for doc in index.docs:
        matched = {t for t in doc.pin_when if _trigger_found(t, haystack)}
        if not matched:
            continue
        own = [i for i, s in enumerate(index.sections) if s.file == doc.file]
        wanted_refs = {ref for ref, triggers in doc.pin_sections if matched & set(triggers)}
        chosen = [i for i in own if index.sections[i].section_ref in wanted_refs]
        if not chosen and own:  # no section named for this trigger: take the best-scoring one
            chosen = [max(own, key=lambda i: scores[i])]
        pinned += chosen
    return pinned


def search(
    query: str,
    *,
    k: int = 4,
    jurisdiction: str | None = None,
    topics: list[str] | None = None,
    entities: list[str] | None = None,
    as_of: date = config.AS_OF,
    include_archive: bool = False,
) -> list[Hit]:
    """Find the policy sections that best match ``query``.

    query         free text (a question, or the customer's words).
    k             how many hits to return. Pinned hits are never cut, so the result can be
                  longer than ``k`` only when more than ``k`` sections are pinned.
    jurisdiction  "US", "EU" or "IN": keep GLOBAL sections plus that region's sections.
    topics        words from the register's topic vocabulary. Sections of matching documents
                  score higher; nothing is hidden.
    entities      ids already known for the case (lot, product, shipment ...). They are
                  searched like query words and checked against the pin triggers.
    as_of         the date used to decide which time-limited documents are in force.
    include_archive  also search superseded and rejected documents (audit questions only).
                  Their hits say so in ``status`` and at the end of ``citation``.

    Hits are ordered: pinned sections first, then by score. A pinned section is returned
    even if the jurisdiction filter would have dropped it.
    """
    region = jurisdiction.upper() if jurisdiction else None
    if region and region not in JURISDICTIONS:
        raise ValueError(f"jurisdiction must be one of {JURISDICTIONS}, got {jurisdiction!r}")

    index = _index(as_of, include_archive)
    if index.bm25 is None:
        return []

    entity_text = " ".join(entities or [])
    haystack = f"{query} {entity_text}".lower()
    scores = [float(s) for s in index.bm25.get_scores(tokenize(haystack))]

    wanted_topics = set(topics or [])
    for i, section in enumerate(index.sections):
        if wanted_topics & set(section.topics):
            scores[i] *= TOPIC_BOOST

    pinned = _pinned_sections(index, haystack, scores)
    pinned.sort(key=lambda i: -scores[i])

    others = [
        i
        for i, section in enumerate(index.sections)
        if i not in pinned
        and scores[i] > 0
        and (region is None or "GLOBAL" in section.jurisdictions or region in section.jurisdictions)
    ]
    others.sort(key=lambda i: -scores[i])
    others = others[: max(k - len(pinned), 0)]

    hits: list[Hit] = []
    for i in pinned + others:
        section = index.sections[i]
        hits.append(Hit(**vars(section), score=round(scores[i], 4), pinned=i in pinned))
    return hits


# --------------------------------------------------------------------------- stale mentions

_OLD_WORDS = r"(?:old|older|previous|prior|earlier|former|legacy|outdated|superseded|archived)"
_VERSION_WORD = r"(?:v|ver|version|rev|revision)\.?\s*"


def _id_pattern(doc_id: str) -> str:
    """Regex for a document id written loosely: "SOP-01", "SOP 01", "sop01", "SOP-1"."""
    parts = []
    for part in doc_id.lower().split("-"):
        parts.append(r"0*" + part.lstrip("0") if part.isdigit() and part.lstrip("0") else part)
    return r"(?<![a-z0-9])" + r"[\s_-]?".join(parts) + r"(?![0-9])"


def _mentions(doc: DocEntry, text: str) -> bool:
    """True if ``text`` (lowercase) refers to this archive document."""
    doc_id = _id_pattern(doc.doc_id)
    if doc.version:
        version = _VERSION_WORD + re.escape(doc.version) + r"(?![0-9])"
        patterns = [
            doc_id + r"[^.\n]{0,25}?" + version,  # "SOP-01 (v2.4)"
            version + r"[^.\n]{0,15}?" + doc_id,  # "v2.4 of SOP-01"
            _OLD_WORDS + r"\b[^.\n]{0,20}?" + doc_id,  # "your older SOP-01"
        ]
    else:
        patterns = [doc_id]  # the id alone names the archive document
    if any(re.search(p, text) for p in patterns):
        return True
    loose = text.replace("-", " ")
    return any(alias.replace("-", " ") in loose for alias in doc.stale_aliases)


def stale_mentions(text: str) -> list[str]:
    """Return the superseded or rejected documents that ``text`` refers to.

    Example: "Your older SOP-01 (v2.4) allows up to 18 hours" -> ["SOP-01 v2.4"].
    The workflow uses this to tell the sender that the document is no longer valid.
    It looks for references (id plus version, id plus a word like "older", or a known
    nickname of the document); it does not try to recognise a claim by its content.
    """
    low = text.lower()
    return [doc.key for doc in _register() if doc.is_archive and _mentions(doc, low)]
