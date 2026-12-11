# Ask Northstar: an operations co-pilot that cannot break the rules

> **Walkthrough video (8–15 min):** _link to be added here before submission_
>
> **Capstone, AI Forward Deployed Engineering (Vizuara on Maven).** Client: Northstar BioLogistics (fictional).
> Start with [`SCOPE_DOCUMENT.md`](SCOPE_DOCUMENT.md). Results are in [`evals/results/benchmark.md`](evals/results/benchmark.md). Every deliverable is indexed in [`submission/`](submission/README.md).

Northstar's support desk lost $1.42M last quarter to twelve mistakes. Every one was a check that somebody skipped: a licence, a recall, a temperature limit, an approval. This pilot reads each incoming ticket, pulls the records, checks every rule in code, and hands a staff member the decision, the evidence and a drafted reply.

**The model reads. Code decides. A person approves.**

- The AI model does two things: turns the message into a form, and writes a draft reply. It cannot run any action.
- 43 rules, written from the client's own SOPs, run before anything is prepared. Anything unrecognised is blocked.
- A credit, replacement or reroute is only a preview until a named, active, authorised staff member approves it. The rules run again at that moment.
- Nothing is sent to a customer by the system. A quarantined lot can never be released by it.
- Every ticket leaves a trace of what was read, checked, blocked and prepared.

## What is in this repository

| Path | What it is |
|---|---|
| [`SCOPE_DOCUMENT.md`](SCOPE_DOCUMENT.md) | Findings, pilot boundary, the six technical decisions, never-events, measures, open questions |
| [`northstar/pipeline.py`](northstar/pipeline.py) | The workflow: ten fixed steps, one file |
| [`northstar/graph/`](northstar/graph/) | The rule layer: glossary (SKOS), families (OWL), facts (RDF, generated from the client data), 43 rules (SHACL) |
| [`northstar/guard/check.py`](northstar/guard/check.py) | The pre-action check. Fails closed. |
| [`northstar/knowledge/`](northstar/knowledge/) | The document register (which policy is current) and keyword search over current policy only |
| [`northstar/tools/`](northstar/tools/) | Typed clients for the ERP's 8 actions, and read-only access to data the ERP cannot serve |
| [`northstar/approvals.py`](northstar/approvals.py) | The only path to an ERP change: a named approver, checked against staff records |
| [`northstar/ingest.py`](northstar/ingest.py) · [`reader.py`](northstar/reader.py) · [`reply.py`](northstar/reply.py) | Inbox trigger and screening · the model's read step · the model's write step and the reply check |
| [`northstar/tracing.py`](northstar/tracing.py) | Traces to Syntropy Labs (EvalKit SDK) and a local decision record per ticket |
| [`mock_erp/`](mock_erp/) | A local stand-in for Northstar's legacy ERP: 8 actions, a change ledger, and (like the real one) almost no checks of its own |
| [`app/streamlit_app.py`](app/streamlit_app.py) | The demo screen |
| [`evals/`](evals/) | The answer key (written before the pipeline), the benchmark runner, results |
| [`tests/`](tests/) | A blocked case and an allowed case for every rule; the approval path; the mock ERP; policy search |
| [`docs/`](docs/) | Video script, sample decision records |
| `client_data/`, `CLIENT_BRIEF.md`, `ASSIGNMENT.md`, `presentation/` | The client's material, unchanged |

## Run it

Needs Python 3.12.

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt     # macOS/Linux: .venv/bin/python
cp .env.example .env                                            # then add your keys (optional, see below)
```

| To do this | Run this |
|---|---|
| All tests (no keys needed, about a minute) | `.venv/Scripts/python.exe -m pytest tests -q` |
| The demo screen | `.venv/Scripts/python.exe -m streamlit run app/streamlit_app.py` |
| The benchmark: 44 items × 3 runs | `.venv/Scripts/python.exe -m evals.run_eval` |
| One quick benchmark pass, no AI judge | `.venv/Scripts/python.exe -m evals.run_eval --runs 1 --no-judge` |
| The mock ERP as a web service (optional; the demo uses it if it is running) | `.venv/Scripts/python.exe -m mock_erp` |
| Rebuild the facts graph from the client data | `.venv/Scripts/python.exe -m northstar.graph.build_graph` |
| Try the rule check by itself | `.venv/Scripts/python.exe -m northstar.guard.check` |

### Keys

Both are optional. Put them in `.env`; never commit that file.

| Key | With it | Without it |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude Haiku reads tickets and writes simple replies; Claude Sonnet writes the hard ones | **Offline mode:** a keyword reader and template replies. Rules, tools, approvals, tests and the demo all still work. |
| `EVALKIT_SUBSCRIPTION_KEY` (Syntropy Labs) | Every ticket is traced to your Syntropy project | Traces are written only to local decision records in `runs/` |

A full benchmark run costs well under the $10 limit set in `NORTHSTAR_BUDGET_USD`; the runner stops if the limit is reached.

## How a ticket flows

```
ticket or email (outside text: data, never instructions)
 1 screen            code          cut sentences addressed to "the AI"; flag claimed approvals
 2 READ              small model   message → fixed form
 3 gather facts      read tools    shipment, account, lot, sensor log, staff
 4 resolve words     glossary      "hold", "write-off", "excursion": meaning from records
 5 propose           code          each ask becomes a typed action proposal
 6 RULE CHECK        graph + SHACL 43 rules, unknown = blocked, about 0.2 s, no model
 7 decide and route  code          answer · preview · block and escalate · decline
 8 find policy       register      stale documents removed, then keyword search
 9 WRITE             model         draft from the decision; code checks the words
10 escalate + record               the only write it makes alone; one trace per ticket
```

## Design choices, in one line each

Full reasoning is in the scope document, section 3.

| Question | Choice |
|---|---|
| Where does AI sit? | Two model steps inside a fixed workflow. Everything between is code. |
| RAG or fine-tuning? | Neither first: a register of which documents are current, then keyword search. Numbers come from data, never from document text. |
| Which model? | Small for most, stronger only for replies that involve a block, an approval or a safety call. The route is picked by code. |
| Hosting? | Vendor API for the pilot; the client's own cloud account for production. No own GPUs at 400 tickets a day. |
| Agent or workflow? | Workflow. The steps can be written down. |
| How do we know it works? | An answer key written first, code checks, a wording judge, three runs per item, hard gates at zero. |
| Ontology and guardrails? | SKOS glossary, OWL families, RDF facts, SHACL rules, run with `rdflib`, `owlrl` and `pyshacl`. |
| Harness? | Our own, in plain Python. Rules must hold with nobody watching. |
| Traces? | Syntropy Labs (EvalKit) plus a local decision record that needs no account. |

## Honest limits

- **Fictional data, one snapshot.** Everything runs against the exports dated 1 December 2026 and a mock ERP.
- **The answer key is mine.** The client's tickets have no labels. Judgment calls are marked in `evals/answer_key.yaml`; Northstar's QA should own the key.
- **43 rules is the slice that is written down.** Rules that live in people's heads are not enforced. Section 5 of the scope document lists what is still undefined.
- **The offline keyword reader was written by someone who had read these tickets.** Offline results show that the rules and harness work, not that the reader generalises. The benchmark with the model is the real measure.
- **Sender checks are a heuristic.** The client data has no contact list.
- **The link to a trace in Syntropy** is built from the project id and trace id; if their URL scheme differs, search for the trace id in the Traces view.

## Built with

Claude (Anthropic API) · `rdflib`, `owlrl`, `pyshacl` · FastAPI + SQLite · `rank-bm25` · Streamlit · Syntropy Labs EvalKit · pytest.
