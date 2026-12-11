# Hermes front door for the Northstar pilot

[Hermes Agent](https://hermesagent.com/) (Nous Research, MIT) is the chat layer: Slack, Teams, the CLI or an HTTP API.
The pilot in this repo stays the core. Every rule, preview and approval is still enforced in pilot code, so
Hermes adds reach, not risk.

> The model reads. Code decides. A person approves.

```
Slack / Teams / CLI / API
        │
     Hermes  ── memory, shell, files, browser, web, code, sub-agents: OFF (config + hook)
        │
  northstar-desk plugin
   ├─ 6 tools the model may call ── northstar_handle_ticket → pipeline.handle (10-step workflow, rule check)
   │                                 lookup_shipment · check_stock · find_policy · case_status · list_inbox (read only)
   ├─ 2 slash commands only a person can type ── /northstar-approve · /northstar-reject → approvals.approve (rules re-run)
   └─ 2 hooks ── pre_tool_call: block every other tool · post_tool_call: audit line + Syntropy trace
```

## What keeps it safe

| Risk | Where it is stopped |
|---|---|
| The model approves, pays, releases or deletes | No such tool exists. Approvals are slash commands; Hermes's model cannot call slash commands. |
| Someone approves as somebody else | The signer is the staff id linked to the chat account that typed the command (`staff_identities.yaml`). Typing "as STF-113" is refused unless it matches. |
| A person without authority approves | `approvals.approve` re-runs every rule with that person as approver (active, role, limit, not on leave). |
| Two sign-offs needed | The first signature is stored on the case; the write happens only when a second, different person signs. |
| A ticket tells the agent what to do | The pilot screens outside text, cuts sentences addressed to the AI and flags overrides; a flagged ticket never gets a preview. |
| The model uses Hermes's shell, files, browser, web, memory | Off in `config.template.yaml`, and the `pre_tool_call` hook blocks anything that is not a Northstar tool (or the harmless `clarify`, `tool_search`, `tool_describe`). |
| Hermes "learns" from a ticket and repeats it later | Memory, user profile and background review are off. |
| Approving twice writes twice | The ERP ledger is checked first; a repeat returns `already_done`. |
| Bad arguments | Checked at the door; every failure is `{ok:false, error, next_step, system_code}`. |
| Private data in traces | E-mail addresses and phone/card numbers are masked before the audit line or the trace is written. |

## Run it locally

Hermes needs Python 3.14 (the pilot runs on 3.12; the plugin works on both).

```bash
git clone https://github.com/NousResearch/hermes-agent && cd hermes-agent
python3.14 -m venv ../hermes-venv && UV_PROJECT_ENVIRONMENT=../hermes-venv uv sync --frozen
uv pip install --python ../hermes-venv/bin/python -r <this repo>/requirements.txt
../hermes-venv/bin/python <this repo>/hermes/install.py          # copies the plugin, merges settings
../hermes-venv/bin/python -m hermes_cli.main plugins validate ~/.hermes/plugins/northstar-desk
../hermes-venv/bin/python -m hermes_cli.main chat                # needs ANTHROPIC_API_KEY in ~/.hermes/.env
```

`install.py` merges `config.template.yaml` into `~/.hermes/config.yaml` (your other settings are kept; the old file is saved as `config.yaml.bak`).

For a local demo without Slack, approvals can name the approver if you set `NORTHSTAR_ALLOW_TYPED_APPROVER=1`:
`/northstar-approve TKT-2026-1014 credit as STF-102`. The record notes that the identity was typed.

## Slack or Teams

1. Create the Slack app (or Teams bot) as the Hermes docs describe, and put `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` and `SLACK_ALLOWED_USERS` (or the `TEAMS_*` keys) in `~/.hermes/.env`.
2. Link each approver's chat account to their staff id in `staff_identities.yaml`, e.g. `slack: {U0123ABCD: STF-102}`.
3. Run `hermes gateway`. Staff talk to the desk in a channel; approvers type `/northstar-approve <case> <preview>`.

## Hosting on Agent37

`agent37/` builds a custom image on Agent37's servers: Agent37's own Hermes image, plus the pilot in `/opt/northstar`, plus this plugin installed as a Python package, so it loads on every boot. The build runs the pilot on one ticket as a self-test.

```bash
python hermes/agent37/deploy.py build      # free; about 5 minutes; streams the build log
python hermes/agent37/deploy.py create     # instance + settings + restart; auto-sleep on, $3/month model cap
python hermes/agent37/deploy.py ask "Handle ticket TKT-2026-1014"
python hermes/agent37/deploy.py status     # health, budget, model spend, last tool calls
python hermes/agent37/deploy.py update     # after a new build
python hermes/agent37/deploy.py delete     # stops all billing for it
```

Keys come from `.env` and are never printed or baked into the image:
- **`AGENT37_API_KEY`**: required.
- **`EVALKIT_SUBSCRIPTION_KEY`** and **`NORTHSTAR_SYNTROPY_PROJECT`**: passed to the instance, so hosted tool calls are traced.
- **`ANTHROPIC_API_KEY`**: sent only with `NORTHSTAR_A37_SEND_ANTHROPIC=1`. Without it, the hosted pilot writes replies from templates; the rule checks and approvals are the same.

Hermes's own chat model on Agent37 is its managed model, billed from the wallet within the instance budget. Records and the audit log live on the instance's persistent disk, in `~/northstar/`.

## Traces (Syntropy Labs)

Each ticket is one Syntropy trace with the pilot's ten steps nested inside. On top of that, each Hermes tool call is one `execute_tool <name>` trace. Both carry the Hermes session id and the version labels (prompt, rules, facts, register, tools).
Every call also appends a line to `runs/hermes_audit.jsonl`, which needs no account to read. Blocked tools are logged there too.

## Tests

```bash
.venv/Scripts/python.exe -m pytest tests/test_hermes_plugin.py -q     # 36 tests, offline, no Hermes needed
```
