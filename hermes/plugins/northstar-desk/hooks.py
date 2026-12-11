"""Two hooks around every tool call Hermes makes.

pre_tool_call  - the wall. Any tool that is not one of the six Northstar tools is blocked,
                 whatever the model, a skill or a ticket asks for. config.yaml already switches
                 Hermes's terminal, file, browser, web, code and memory tools off; this hook is the
                 second lock, in code, in case a toolset is switched back on by mistake.
post_tool_call - the record. One line per call in runs/hermes_audit.jsonl (no account needed to
                 read it), and, when EVALKIT_SUBSCRIPTION_KEY is set, one `execute_tool <name>` trace
                 in Syntropy Labs, labelled with the Hermes session, the platform user and the versions.

Private data is masked before it leaves this process: e-mail addresses, card-like and phone-like
numbers. Hook failures never stop a turn (post) and fail closed (pre: Hermes blocks on error).
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone

from . import desk

# Hermes's own helpers that only ask the person a question or describe the tools that exist.
# They cannot read files, run code or reach the network, so blocking them only makes the model stumble.
ALWAYS_ALLOWED = frozenset({"clarify", "tool_search", "tool_describe"})

RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
RE_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
RE_PHONE = re.compile(r"\+\d[\d ()-]{7,}\d|\(\d{2,4}\)[\d -]{6,}\d")   # needs a + or (area): dates stay readable


def allowed_tools() -> frozenset[str]:
    extra = {t.strip() for t in os.environ.get("NORTHSTAR_HERMES_EXTRA_TOOLS", "").split(",") if t.strip()}
    return desk.TOOL_NAMES | ALWAYS_ALLOWED | extra


def mask(text: str) -> str:
    text = RE_EMAIL.sub("[email]", text)
    text = RE_CARD.sub("[number]", text)
    return RE_PHONE.sub("[phone]", text)


def _plain(value, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = mask(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _audit(line: dict) -> None:
    try:
        root = desk.repo_root()
        from northstar import config

        config.RUNS.mkdir(parents=True, exist_ok=True)
        with open(config.RUNS / "hermes_audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(line, default=str, ensure_ascii=False) + "\n")
        _ = root
    except Exception:
        pass


def pre_tool_call(tool_name: str = "", args: dict | None = None, task_id: str = "", **kwargs):
    if tool_name in allowed_tools():
        return None
    _audit({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "blocked",
            "tool": tool_name, "args": _plain(args or {}, 500), "task_id": task_id,
            "session_id": kwargs.get("session_id")})
    return {"action": "block",
            "message": (f"'{tool_name}' is not available on the Northstar desk. Only the northstar_* tools may be "
                        "used. Do not try another way; tell the person what you can do with those tools.")}


def _result_fields(result) -> dict:
    try:
        data = json.loads(result) if isinstance(result, str) else (result or {})
    except (TypeError, ValueError):
        return {"ok": None}
    if not isinstance(data, dict):
        return {"ok": None}
    return {"ok": data.get("ok"), "system_code": data.get("system_code"), "case_id": data.get("case_id"),
            "outcome": data.get("outcome"), "trace_url": data.get("trace_url")}


def _send_to_syntropy(tool_name, args, result, duration_ms, fields, kwargs) -> None:
    desk.repo_root()
    from northstar import config
    from northstar.tracing import init_tracing

    if not init_tracing():
        return
    import evalkit

    attributes = {
        **{k: str(v) for k, v in config.VERSIONS.items()},
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool_name,
        "harness": "hermes",
        "hermes.platform": str(kwargs.get("platform") or ""),
        "hermes.task_id": str(kwargs.get("task_id") or ""),
        "duration_ms": str(duration_ms or ""),
        "ok": str(fields.get("ok")),
        "system_code": str(fields.get("system_code") or ""),
        "case_id": str(fields.get("case_id") or ""),
        "writes_erp": str(tool_name == "northstar_handle_ticket"),
    }
    _, end, _ = evalkit.start_trace(
        f"execute_tool {tool_name}", attributes,
        session_id=str(kwargs.get("session_id") or kwargs.get("task_id") or "hermes"),
        user_id=str(kwargs.get("user_id") or "") or None, agent=config.AGENT_NAME)
    end("OK" if fields.get("ok") is not False else "ERROR",
        prompt=_plain(args or {}), completion=_plain(result if isinstance(result, str) else json.dumps(result, default=str)),
        attributes={}, exception=None)


def post_tool_call(tool_name: str = "", args: dict | None = None, result=None, task_id: str = "",
                   duration_ms=None, **kwargs):
    if tool_name not in desk.TOOL_NAMES:
        return None
    fields = _result_fields(result)
    _audit({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "tool_call",
            "tool": tool_name, "args": _plain(args or {}, 1000), "task_id": task_id,
            "session_id": kwargs.get("session_id"), "duration_ms": duration_ms, **fields})
    try:
        _send_to_syntropy(tool_name, args, result, duration_ms, fields, {**kwargs, "task_id": task_id})
    except Exception as exc:  # tracing must never stop a turn
        _audit({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "trace_error",
                "tool": tool_name, "error": f"{type(exc).__name__}: {exc}", "t": time.time()})
    return None
