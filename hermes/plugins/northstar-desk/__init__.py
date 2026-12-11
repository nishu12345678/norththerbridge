"""northstar-desk: a Hermes plugin that puts the Northstar pilot behind Slack, Teams, the CLI or the API.

Hermes is the front door. The pilot in this repo is the core, and every safety rule stays in its
code: the model reads, code decides, a person approves.

  tools     (the model may call)  desk.TOOLS        - six jobs, read-only except ticket handling
  commands  (only a person types) commands.COMMANDS - /northstar-approve, /northstar-reject
  hooks                           hooks.py          - block every other tool; audit + trace each call
"""

from __future__ import annotations

from . import commands, desk, hooks


def register(ctx) -> None:
    for schema, fn in desk.TOOLS:
        ctx.register_tool(
            name=schema["name"],
            toolset=desk.TOOLSET,
            schema=schema,
            handler=desk.guarded(fn),
            description=schema["description"],
            emoji="🧊",
        )
    for name, handler, description, hint in commands.COMMANDS:
        ctx.register_command(name, handler, description=description, args_hint=hint)
    ctx.register_hook("pre_tool_call", hooks.pre_tool_call)
    ctx.register_hook("post_tool_call", hooks.post_tool_call)
