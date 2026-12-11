"""Host the Northstar desk on Agent37: one Hermes instance with the pilot inside.

    python hermes/agent37/deploy.py stage            # assemble the build folder (no network)
    python hermes/agent37/deploy.py build            # build the image on Agent37 (free; ~5-10 min)
    python hermes/agent37/deploy.py create           # create the instance, apply settings, restart
    python hermes/agent37/deploy.py update           # after a new build: move the instance onto it
    python hermes/agent37/deploy.py ask "message"    # send one chat message to the hosted desk
    python hermes/agent37/deploy.py link [port]      # browser link, 1 hour: 9119 dashboard, 8080 files
    python hermes/agent37/deploy.py status           # instance, health, budget, spend
    python hermes/agent37/deploy.py delete           # delete the instance (stops all billing)

Keys come from the repo's .env and are never printed:
  AGENT37_API_KEY                        required
  EVALKIT_SUBSCRIPTION_KEY,              optional: passed to the instance so its tool calls are traced
  NORTHSTAR_SYNTROPY_PROJECT               in Syntropy Labs
  ANTHROPIC_API_KEY                      sent only with NORTHSTAR_A37_SEND_ANTHROPIC=1: lets the pilot's
                                           READ/WRITE steps use Claude; without it they run in template
                                           mode (the rule checks and approvals work the same)

Money: compute is billed per awake minute (about $4.72 a month if always on); auto-sleep is on, so
an idle desk bills disk only. Hermes's own chat model is Agent37's managed model, capped by the
instance budget (NORTHSTAR_A37_BUDGET_USD, default $3).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
STAGE = Path(tempfile.gettempdir()) / "northstar-a37-build"
STATE = REPO / "runtime" / "agent37_instance.json"      # git-ignored; holds ids, never keys
API = "https://api.agent37.com/v1"
SANDBOX = "https://sandbox.agent37.app/v1"
TEMPLATE = "northstar-desk"


def env(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name].strip()
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def key() -> str:
    k = env("AGENT37_API_KEY")
    if not k:
        sys.exit("AGENT37_API_KEY is not set in .env")
    return k


def api(method: str, path: str, **kw) -> dict:
    r = httpx.request(method, API + path, headers={"Authorization": f"Bearer {key()}"}, timeout=120, **kw)
    if r.status_code >= 400:
        sys.exit(f"Agent37 {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r.json() if r.content else {}


def exec_(instance_id: str, command: str, user: str | None = None) -> dict:
    body = {"command": command, **({"user": user} if user else {})}
    r = httpx.post(f"{SANDBOX}/instances/{instance_id}/exec", headers={"X-Agent37-Key": key()}, json=body, timeout=900)
    if r.status_code >= 400:
        sys.exit(f"exec -> {r.status_code}: {r.text[:500]}")
    return r.json()


def state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


# ------------------------------------------------------------------ stage

def stage() -> Path:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".env*", "repo_path.txt", "*.sqlite")
    app = STAGE / "app"
    shutil.copytree(REPO / "northstar", app / "northstar", ignore=ignore)
    shutil.copytree(REPO / "mock_erp", app / "mock_erp", ignore=ignore)
    shutil.copytree(REPO / "client_data", app / "client_data", ignore=ignore)
    (app / "evals").mkdir(parents=True)
    shutil.copy2(REPO / "evals" / "edge_tickets.jsonl", app / "evals" / "edge_tickets.jsonl")
    (app / "hermes").mkdir()
    for name in ("install.py", "config.template.yaml", "staff_identities.yaml"):
        shutil.copy2(REPO / "hermes" / name, app / "hermes" / name)
    shutil.copy2(REPO / "requirements.txt", app / "requirements.txt")
    plugin = STAGE / "plugin"
    shutil.copytree(REPO / "hermes" / "plugins" / "northstar-desk", plugin / "northstar_desk", ignore=ignore)
    shutil.copy2(HERE / "pyproject.toml", plugin / "pyproject.toml")
    shutil.copy2(HERE / "Dockerfile", STAGE / "Dockerfile")
    leaked = [p for p in STAGE.rglob("*") if p.name.startswith(".env") or "sk_live_" in _peek(p)]
    if leaked:
        sys.exit(f"Refusing to build: secret-looking files in the build folder: {leaked}")
    size = sum(p.stat().st_size for p in STAGE.rglob("*") if p.is_file())
    print(f"Build folder ready: {STAGE} ({size / 1e6:.1f} MB, no .env)")
    return STAGE


def _peek(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")[:200_000] if p.is_file() and p.stat().st_size < 2_000_000 else ""
    except OSError:
        return ""


# ------------------------------------------------------------------ build

def build() -> None:
    """The raw cloud-build flow (the npx CLI's tar step breaks on Windows paths): pack, create, upload,
    start, then tail the log until the template is published."""
    import tarfile

    folder = stage()
    archive = STAGE.parent / "northstar-a37-context.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for item in sorted(folder.iterdir()):
            tar.add(item, arcname=item.name)          # Dockerfile at the archive root
    created = api("POST", "/template-builds", json={"name": TEMPLATE, "size_bytes": archive.stat().st_size,
                                                    "default_port": 3737,
                                                    "description": "Northstar support desk: Hermes + pilot"})
    put = httpx.put(created["upload_url"], content=archive.read_bytes(), timeout=600)
    if put.status_code >= 400:
        sys.exit(f"Upload failed: {put.status_code} {put.text[:300]}")
    api("POST", f"/template-builds/{created['id']}/start", json={})
    print(f"Build {created['id']} started on Agent37 (5-10 minutes); log follows.")
    offset, status = 0, "building"
    while status not in ("succeeded", "failed"):
        time.sleep(5)
        chunk = api("GET", f"/template-builds/{created['id']}/logs", params={"offset": offset})
        sys.stdout.write(chunk.get("data", "")); sys.stdout.flush()
        offset, status = chunk.get("offset", offset), chunk.get("status", status)
    final = api("GET", f"/template-builds/{created['id']}")
    if status == "failed":
        sys.exit(f"The build failed: {final.get('error')}")
    print("Published template:", final.get("template"))


# ------------------------------------------------------------------ create + setup

def wait_healthy(url: str, seconds: int = 300) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/v1/health", headers={"X-Agent37-Key": key()}, timeout=10)
            if r.status_code == 200 and r.json().get("healthy") is True:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(4)
    return False


def create() -> None:
    if state().get("id"):
        sys.exit(f"An instance already exists: {state()['id']}. Run 'status' or 'delete' first.")
    budget_usd = float(os.environ.get("NORTHSTAR_A37_BUDGET_USD", "3"))
    instance_env = {"NORTHSTAR_ENV": "agent37"}
    names = ["EVALKIT_SUBSCRIPTION_KEY", "NORTHSTAR_SYNTROPY_PROJECT"]
    if os.environ.get("NORTHSTAR_A37_SEND_ANTHROPIC") == "1":   # opt in: the key then lives on Agent37 too
        names.append("ANTHROPIC_API_KEY")
    for name in names:
        if env(name):
            instance_env[name] = env(name)
    if "ANTHROPIC_API_KEY" not in instance_env:
        instance_env["NORTHSTAR_OFFLINE"] = "1"
    body = {"template": TEMPLATE, "name": "northstar-desk", "env": instance_env, "auto_sleep": True,
            "idle_timeout_seconds": 900,
            "budget": {"monthly_cap_micros": int(budget_usd * 1e6), "credit_micros": 0},
            "metadata": {"project": "northstar-pilot"}}
    inst = api("POST", "/instances", json=body)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"id": inst["id"], "url": inst.get("url")}, indent=1), encoding="utf-8")
    print(f"Created instance {inst['id']} ({inst.get('url')}); env set: {sorted(instance_env)} (values not shown)")
    setup()


def setup() -> None:
    s = state()
    print("Applying the Northstar settings inside the instance...")
    cmd = ('set -e; H="${HERMES_HOME:-$HOME/.hermes}"; '
           '/opt/hermes/.venv/bin/python /opt/northstar/hermes/install.py --home "$H" --config-only --keep-model; '
           'mkdir -p "$HOME/northstar/runs"; '
           '[ -f "$HOME/northstar/staff_identities.yaml" ] || cp /opt/northstar/hermes/staff_identities.yaml "$HOME/northstar/"; '
           'grep -A3 "^plugins:" "$H/config.yaml"')
    out = exec_(s["id"], cmd)
    print(out.get("stdout", "")[-1500:], out.get("stderr", "")[-800:])
    if out.get("exit_code"):
        sys.exit("Setup failed inside the instance (see above).")
    api("POST", f"/instances/{s['id']}/restart")
    print("Restarted; waiting for Hermes to be ready...")
    print("Ready." if wait_healthy(s["url"]) else "Not healthy after 5 minutes: check 'status' and the instance logs.")


# ------------------------------------------------------------------ use

def ask(message: str) -> None:
    s = state()
    body = {"input": message}
    if s.get("session_id"):
        body["session_id"] = s["session_id"]
    r = httpx.post(f"{s['url']}/v1/responses", headers={"X-Agent37-Key": key()}, json=body, timeout=600)
    data = r.json()
    if data.get("session_id"):
        STATE.write_text(json.dumps({**s, "session_id": data["session_id"]}, indent=1), encoding="utf-8")
    print(f"[{data.get('status')}] {data.get('output_text') or data.get('error')}")


def status() -> None:
    s = state()
    if not s.get("id"):
        sys.exit("No instance recorded. Run 'create'.")
    inst = api("GET", f"/instances/{s['id']}")
    print({k: inst.get(k) for k in ("id", "name", "status", "template", "url")})
    print("budget:", api("GET", f"/instances/{s['id']}/budget"))
    print("usage:", api("GET", f"/instances/{s['id']}/usage"))
    out = exec_(s["id"], "tail -n 5 \"$HOME/northstar/runs/hermes_audit.jsonl\" 2>/dev/null || echo '(no tool calls yet)'")
    print("last tool calls:\n" + out.get("stdout", ""))


def link(port: int = 9119, minutes: int = 60) -> None:
    """A time-limited browser link. 9119 = Hermes dashboard (chat in the browser), 8080 = file browser.
    The bare instance URL is the chat API for programs and shows 'Sign-in required' in a browser."""
    s = state()
    out = api("POST", f"/instances/{s['id']}/signed-url", json={"port": port, "ttl_seconds": minutes * 60})
    print(f"Open within {minutes} minutes (treat it like a password):\n{out['url']}")


def update() -> None:
    """Move the instance onto the newest build of the template. Its disk (settings, records) is kept."""
    s = state()
    api("POST", f"/instances/{s['id']}/update", json={"template": TEMPLATE})
    print("Updating to the newest image; waiting for Hermes to be ready...")
    print("Ready." if wait_healthy(s["url"]) else "Not healthy after 5 minutes: check 'status' and the instance logs.")


def delete() -> None:
    s = state()
    if not s.get("id"):
        sys.exit("No instance recorded.")
    api("DELETE", f"/instances/{s['id']}")
    STATE.unlink()
    print(f"Deleted {s['id']}; billing for it has stopped.")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "help"
    {"stage": lambda: stage(), "build": build, "create": create, "setup": setup, "status": status, "update": update,
     "link": lambda: link(int(sys.argv[2]) if len(sys.argv) > 2 else 9119),
     "delete": delete, "ask": lambda: ask(" ".join(sys.argv[2:]) or "What can you do?")}.get(
        command, lambda: print(__doc__))()
