"""Policy knowledge: the document register and keyword search over current documents.

Everything lives in ``northstar.knowledge.search``::

    from northstar.knowledge.search import search, stale_mentions, usable_docs

The ``search`` function is deliberately not re-exported here: it has the same name as the
``search`` module, and re-exporting it would hide the module.
"""

from northstar.knowledge.search import (
    DocEntry,
    Hit,
    Section,
    load_register,
    register_report,
    sections,
    stale_mentions,
    tokenize,
    topic_vocabulary,
    usable_docs,
)

__all__ = [
    "DocEntry",
    "Hit",
    "Section",
    "load_register",
    "register_report",
    "sections",
    "stale_mentions",
    "tokenize",
    "topic_vocabulary",
    "usable_docs",
]
