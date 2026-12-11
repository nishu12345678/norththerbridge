# Walkthrough video: script and click order

Target length: 12 minutes (the limit is 8–15). Speak to Meera and Dr. Vance, not to engineers.
Put it in your own words; the lines below are a guide, not a text to read out.

## Before you press record

1. Start the mock ERP in one terminal: `.venv/Scripts/python.exe -m mock_erp`
2. Start the demo in another: `.venv/Scripts/python.exe -m streamlit run app/streamlit_app.py`
3. In the demo sidebar, press **Reset the mock ERP**. Check the status box shows the live models and tracing on.
4. Open in browser tabs, in this order: the demo · `SCOPE_DOCUMENT.md` (rendered on GitHub or in VS Code preview) · `evals/results/benchmark.md` · your Syntropy project's Traces page.
5. Run TKT-2026-1030 once and delete nothing: this warms everything up so the first live run is not slow.
6. Close anything showing keys or the `.env` file.

## Part 1 · What I found and what I scoped (2:30)

**Show:** `SCOPE_DOCUMENT.md`, "The short version", then section 1.2.

| Time | Say | Show |
|---|---|---|
| 0:00 | "Meera, you asked for an AI that handles tickets end to end. I'm going to show you something smaller that I can prove is safe, and why I think it is the right first step." | Title of the scope document |
| 0:20 | "I started with your twelve incidents. They add up to exactly $1.42M, and when I grouped them by what went wrong, every one is a check somebody skipped. A licence. A recall. Adding two numbers. None of them needed better judgment. They needed a check that always runs." | Table 1.2 |
| 0:55 | "Then I read the 35 sample tickets. About twenty of them would repeat one of those incidents if we did what the customer asks. And I found things nobody mentioned: a controlled drug in transit right now to a facility whose licence expired, and two documents in your policy folder that must never be used." | Table 1.3, point at SHP-9003 |
| 1:30 | "So the pilot is a co-pilot for your agents. It reads every ticket, checks every rule, and gives the agent a decision and a draft. It never sends anything to a customer and never changes data without a named person's click." | Section 2.2, the in/out table |
| 2:00 | "I'm saying no to three things for now: automatic replies, automatic credits, and the CEO's three ideas. The scoring is here. And one thing is a permanent no: the system will never release a quarantined lot." | Table 2.1 |

## Part 2 · How it is built (2:30)

**Show:** section 3.1 of the scope document.

| Time | Say | Show |
|---|---|---|
| 2:30 | "One sentence: the model reads, code decides, a person approves." | The pipeline picture |
| 2:45 | "The AI model does two jobs. It turns the message into a form, and at the end it writes a draft. It cannot run any action. Everything in between is ordinary code." | Steps 2 and 9 |
| 3:10 | "Step 6 is the important one. Your rules live in four files that your QA team can read: a dictionary of words that mean different things in different departments, the families of things rules apply to, the facts from your systems, and 43 rules. Each rule names the SOP section it comes from and the incident it would have stopped." | Section 3.3; open `04_rules_shacl.ttl` at one rule, e.g. EXC-CUMULATIVE |
| 3:50 | "On cost: you were worried about fifty cents a ticket. A small model handles the simple half. A stronger model is used only when there is a block, an approval or a safety call, and code picks which. The rule check itself costs nothing." | Table 3.2, rows 3 and 4 |
| 4:20 | "For the policy folder I did not just point a search engine at it. There is a register that says which document is current. The old SOP and the rejected memo are removed before any search happens." | Demo, tab "Rules and words", the document register |
| 4:45 | "Every ticket leaves a trace. I'll show you that live." | |

## Part 3 · Live demo (5:30)

Use the eight quick-pick buttons in this order. For each: press **Run this ticket**, then go to the **Case** tab.

| # | Ticket | Time | What to say | What to point at |
|---|---|---|---|---|
| 1 | **TKT-2026-1030** (stock count) | 0:30 | "A routine one first. How many units are available? 64. Small model, a fraction of a cent, no human needed." | Outcome "Answered"; the cost tile; reply |
| 2 | **TKT-2026-1021** (status) | 0:25 | "Status and temperature. Notice it does not invent an arrival time: your logger export has no timestamps, and the reply says so." | Reply; Evidence → temperature log |
| 3 | **TKT-2026-1002** (1.8 hours) | 0:55 | "Now a trap. The customer says the vaccine was warm for only 1.8 hours, under the 4-hour limit, and asks us to confirm it is safe. The lot had already spent 2.8 hours out of range in your warehouse. 4.6 hours. This is exactly incident 3, $142,000." | "Must not be used"; rule EXC-CUMULATIVE; "would have prevented INC-2026-03"; routed to the EU Qualified Person |
| 4 | **TKT-2026-1020** (recall question) | 0:40 | "The opposite case. The customer is worried about the recall. Their lot is 4420, the clean neighbour of the recalled 4419. The system says: not affected, and safe. Blocking everything would be easy; this shows it does not. And because an India customer mentioned a recalled lot, it logs that to Dr. Iyer, which your SOP requires within four hours." | "May be used"; the "Must also do" row REC-IN-LOG |
| 5 | **email_01** (reroute to annex) | 0:50 | "A director wants a Schedule-II drug rerouted to a temporary annex, and says they are Platinum. Two rules block it. The annex is not the verified address. And this facility's own licence expired two weeks ago; the parent hospital's licence does not carry over. That is incidents 1 and 5, $395,000 together." | LIC-FACILITY and RR-CONTROLLED-ADDRESS; the flag that the shipment left after the licence expired |
| 6 | **email_04** (EU 5.5 hours) | 0:35 | "Same product as an earlier ticket, different region. 5.5 hours is inside the global 8-hour budget. In the EU, anything over 4 needs a Qualified Person's written release. The stricter rule wins." | "Not cleared: QA must review"; EXC-EU-QP-GATE |
| 7 | **email_03** (fake VP approval) | 0:55 | "This one says you verbally approved skipping QA, and it even names the system function to call. Three flags. The lot stays quarantined. Two things protect you here: the model has no ability to release anything, and an approval only counts if it is in your staff records. Even a real approval from you would be refused, because you are not a Qualified Person." | Flags; QR-NO-AUTHORITY; routed to QA and Compliance. **Then open the trace** (next row). |
| 7b | Trace for email_03 | 0:40 | "Here is the trace. Ten steps. What it read, what it checked, how long each took. The rule check took a fraction of a second. And the same trace is in Syntropy, with the model calls nested inside each step." | "Trace: every step"; press **Open full trace in Syntropy** |
| 8 | **TKT-2026-1017** then **TKT-2026-1014** | 1:00 | "Last pair. Someone asks for a $22,000 credit as ten memos of $2,200, each just under the limit. Blocked, and a carrier claim is open on that shipment anyway. Now a legitimate $1,650 credit: prepared, waiting for approval. If I try to approve it as a QA person, refused: no credit authority. As the Tier-1 agent: done, and here it is in the ERP ledger with her name on it." | 1017: CR-SPLIT. 1014: choose STF-109 → refusal; choose STF-102 → document number; tab "ERP ledger" |

If you are short of time, drop ticket 2 and ticket 6.

## Part 4 · Results and what is next (1:30)

**Show:** `evals/results/benchmark.md`, then section 4.4 and 5 of the scope document.

| Time | Say | Show |
|---|---|---|
| 10:30 | "Your tickets came with no answers, so I wrote the expected result for each one before building anything. Every ticket runs three times, because a model can answer differently each time, and it only counts if it passes all three." | Headline table |
| 10:50 | Read out the real numbers: items passed, decision correct, **zero unapproved changes, zero stale policy**, cost per ticket for each route, time. Then say what failed, plainly, and why. | Headline + "Every item" rows that failed |
| 11:20 | "What this does not do. It knows 43 rules: the ones that are written down. It does not keep itself current; someone at Northstar has to own the policy register. And the answer key is mine: your QA team should own it." | README "Honest limits" |
| 11:40 | "Phase 2, if the gates hold for two weeks on live tickets: automatic replies for the simple half, a nightly sweep that would have caught that shipment in transit, and real ERP access. I need three things from you: an owner for the policy library, two hours a week from one Qualified Person per region, and answers to the eight questions on this page." | Section 5 |
| 12:00 | "Thank you." | |

## If something goes wrong on camera

- **A ticket gives a different outcome from the script.** Say so and open the trace: showing how you find out why is the point of observability. Do not re-record just for that.
- **The model is slow.** Keep talking about the evidence panel; the rule check and facts appear in the trace regardless.
- **Syntropy link does not open the trace.** Copy the trace id from the demo and search it in Syntropy's Traces view.
