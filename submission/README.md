# Submission index · AI FDE Capstone (Northstar BioLogistics)

One page that points a grader to each of the four deliverables in [`ASSIGNMENT.md`](../ASSIGNMENT.md).

| # | Deliverable | Where it is | Status |
|---|---|---|---|
| — | **Walkthrough video (8–15 min)** | Link goes at the top of the main [`README.md`](../README.md) | ⬜ To record and link |
| 1 | **Discovery & Scope Document** | [`SCOPE_DOCUMENT.md`](../SCOPE_DOCUMENT.md) (main copy) · [`SCOPE_DOCUMENT.pdf`](SCOPE_DOCUMENT.pdf) (formatted copy, 24 pages) · [Gamma version](https://gamma.app/docs/4lquk0ex7ae1bkb) | ✅ Done |
| 2 | **Working pilot & agent harness** | [`northstar/`](../northstar/) (workflow, rules, tools, approvals, tracing) · [`mock_erp/`](../mock_erp/) (sandbox ERP) · [`app/streamlit_app.py`](../app/streamlit_app.py) (demo screen) | ✅ Built |
| 2 | **Evaluation** | [`evals/results/benchmark.md`](../evals/results/benchmark.md): 44 of 44 items passed, 0 unapproved ERP changes, 0 stale policies cited · answer key: [`evals/answer_key.yaml`](../evals/answer_key.yaml) | ✅ Run once (see below) |
| 2 | **Chat front door (Hermes) + hosting** | [`hermes/`](../hermes/README.md): Hermes plugin (6 tools, approvals as staff-only slash commands, tool-blocking and audit hooks) · [`hermes/agent37/`](../hermes/agent37/) (custom image + deploy script for Agent37) · [`tests/test_hermes_plugin.py`](../tests/test_hermes_plugin.py) | ✅ Built, hosted on Agent37 |
| 2 | **Traces** | One decision record per ticket, written to `runs/` when the pilot runs; Syntropy traces | ✅ Built |
| 3 | **Video script** | [`docs/VIDEO_SCRIPT.md`](../docs/VIDEO_SCRIPT.md) | ✅ Ready to record from |
| 4 | **Repository** | Setup steps in [`README.md`](../README.md) · [`.env.example`](../.env.example) · tests in [`tests/`](../tests/) | ⬜ Push to your own public GitHub repo |

## Where each part of the scope document answers the brief

| What `ASSIGNMENT.md` asks for | Section of `SCOPE_DOCUMENT.md` |
|---|---|
| Problem framing & data findings | 1.1 – 1.4, Appendix A |
| In-scope vs. out-of-scope | 2.1 – 2.4 |
| Architecture & 80/20 trade-offs | 3.1 – 3.6 |
| Success metrics & hard safety gates | 3.5, 4.1 – 4.4 |
| Open discovery questions & assumptions | 5 |

## Before you submit

- [ ] **Record the video** and paste its link on line 3 of the main `README.md` (it currently says "link to be added").
- [ ] **Push to your own public repo.** This folder's git remote still points to the course repository (`RajatDandekar/ai-fde-capstone-assignment`). Create your own repo on GitHub and push there.
- [ ] **Benchmark runs.** The scope document says every item is run three times; the saved results come from one run. Either rerun with `python -m evals.run_eval` (3 runs, the default) or change that line.
- [ ] **Never commit `.env`.** It is already listed in `.gitignore`; check it is not in the pushed repo.
- [ ] Commit the new and changed files (`SCOPE_DOCUMENT.md`, `submission/`, `app/`, `docs/`, `tests/test_app.py`, `evals/`).
