"""Tracing: every ticket leaves a record of what the assistant looked up, checked, blocked and did.

Two places, written from the same steps:
  * Syntropy Labs (EvalKit SDK): the full trace, with model calls and ERP calls nested under
    each workflow step. Needs EVALKIT_SUBSCRIPTION_KEY in .env.
  * A local decision record (runs/<ticket>.json): the audit trail a QA officer can read with no
    account, which also feeds the demo screen and the benchmark.

One ticket = one trace = one session. The first row carries the labels asked for later:
who (account), which case (ticket), which versions (prompt, rules, facts, register, tools, models)
and what it cost. Without a key, Syntropy is skipped and everything else works.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from northstar import config

_state = {"on": False, "tried": False}


def init_tracing() -> bool:
    """Switch Syntropy tracing on if a key is present. Safe to call many times."""
    if _state["tried"]:
        return _state["on"]
    _state["tried"] = True
    key = os.environ.get("EVALKIT_SUBSCRIPTION_KEY", "").strip()
    if not key or os.environ.get("EVALKIT_DISABLED", "").lower() in ("1", "true", "yes"):
        return False
    try:
        import evalkit

        evalkit.init(
            subscription_key=key,
            service_name=config.SERVICE_NAME,
            environment=os.environ.get("NORTHSTAR_ENV", "development"),
            app_version="+".join(f"{k}-{v}" for k, v in config.VERSIONS.items()),
            function_tracing=False,      # we name our own steps; no noise from helper functions
        )
        _state["on"] = True
    except Exception as exc:  # tracing must never stop a ticket
        print(f"[tracing] Syntropy tracing is off: {exc}")
    return _state["on"]


def tracing_on() -> bool:
    return _state["on"]


def flush() -> None:
    if _state["on"]:
        import evalkit

        evalkit.flush(timeout=10.0)


def _plain(value: Any, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class TicketTrace:
    """Collects the steps of one ticket, locally and (when on) in Syntropy."""

    ticket_id: str
    account_id: str = ""
    labels: dict = field(default_factory=dict)
    steps: list[dict] = field(default_factory=list)
    trace_id: str = ""
    _end: Callable | None = None
    _t0: float = field(default_factory=time.perf_counter)

    def start(self, prompt: str = "") -> "TicketTrace":
        self._prompt = prompt
        if _state["on"]:
            import evalkit

            attributes = {k: str(v) for k, v in {**config.VERSIONS, **self.labels}.items()}
            self.trace_id, self._end, _ = evalkit.start_trace(
                f"ticket {self.ticket_id}", attributes,
                session_id=self.ticket_id, user_id=self.account_id or None, agent=config.AGENT_NAME,
            )
        return self

    def step(self, name: str, fn: Callable[..., Any], **inputs) -> Any:
        """Run one workflow step and record its inputs, output and time."""
        t0 = time.perf_counter()
        record = {"step": name, "inputs": json.loads(json.dumps(inputs, default=str)), "status": "OK"}
        try:
            if _state["on"]:
                import evalkit

                traced = evalkit.trace_function(name=name, capture_io=True)(fn)
                result = traced(**inputs)
            else:
                result = fn(**inputs)
            record["output"] = json.loads(json.dumps(result, default=str))
            return result
        except Exception as exc:
            record["status"] = "ERROR"
            record["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            record["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self.steps.append(record)

    def finish(self, *, completion: str = "", attributes: dict | None = None, error: BaseException | None = None) -> None:
        if self._end is not None:
            try:
                self._end(
                    "ERROR" if error else "OK",
                    prompt=_plain(getattr(self, "_prompt", "")),
                    completion=_plain(completion),
                    attributes={k: _plain(v, 1000) for k, v in (attributes or {}).items()},
                    exception=error,
                )
            except Exception as exc:  # pragma: no cover
                print(f"[tracing] could not close the Syntropy trace: {exc}")
            self._end = None

    @property
    def ms(self) -> float:
        return round((time.perf_counter() - self._t0) * 1000, 1)

    def trace_url(self) -> str:
        """Where to open this trace in Syntropy (project id from NORTHSTAR_SYNTROPY_PROJECT)."""
        project = os.environ.get("NORTHSTAR_SYNTROPY_PROJECT", "").strip()
        if not (self.trace_id and project):
            return ""
        return f"https://syntropylabs.ai/dashboard/projects/{project}/traces/{self.trace_id}"


def save_record(record: dict, folder=None) -> str:
    folder = folder or config.RUNS
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{record['ticket_id']}.json"
    path.write_text(json.dumps(record, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
    return str(path)
