"""The LLM side, behind a small interface (`LlmBackend`) so the agent core and tests don't
depend on the Claude Agent SDK.

`ClaudeBackend` drives Claude Code through `claude-agent-sdk`:
  - the data tools (tools.py) are served in-process as an MCP server, read-only;
  - built-in tools are off (no Bash/Read/Edit...), except WebSearch when asked;
  - no settings, hooks, CLAUDE.md or other MCP servers from the machine are loaded;
  - the answer must match contract.LlmAnswer (structured output);
  - auth is the Claude subscription login only (auth.py), checked before any model call.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio

from . import trace
from .auth import require_subscription
from .config import AgentConfig
from .contract import PredictionInput
from .logs import record, short
from .tools import TOOLS, ToolError
from .tools import call as call_tool

log = logging.getLogger(__name__)

SERVER = "data"  # MCP server name: tools are named mcp__data__<tool>


@dataclass
class LlmOutcome:
    structured: Any = None  # structured output, if the model produced one
    text: str | None = None  # final text, as a fallback
    llm_model: str | None = None
    api_key_source: str | None = None
    session_id: str | None = None
    num_turns: int = 0
    duration_ms: int = 0
    cost_usd: float | None = None
    error: str | None = None
    tool_calls: list[str] = field(default_factory=list)


class LlmBackend(Protocol):
    async def run(
        self, *, system_prompt: str, prompt: str, data: PredictionInput, output_schema: dict
    ) -> LlmOutcome: ...


def tool_names(web_search: bool) -> list[str]:
    names = [f"mcp__{SERVER}__{n}" for n in TOOLS]
    return [*names, "WebSearch"] if web_search else names


def input_schema(params: dict[str, tuple[type, str, bool]]) -> dict:
    kinds = {str: "string", int: "integer", float: "number", bool: "boolean"}
    return {
        "type": "object",
        "properties": {n: {"type": kinds[t], "description": d} for n, (t, d, _) in params.items()},
        "required": [n for n, (_, _, req) in params.items() if req],
    }


def mcp_tools(data: PredictionInput, calls: list[str]) -> list:
    """tools.TOOLS as SDK MCP tools bound to this run's input."""
    from claude_agent_sdk import ToolAnnotations, tool

    out = []
    for name, (_, description, params) in TOOLS.items():

        async def handler(args: dict[str, Any], _name: str = name) -> dict[str, Any]:
            label = f"{_name}({', '.join(f'{k}={v}' for k, v in args.items())})"
            calls.append(label)
            started = time.monotonic()
            try:
                with trace.span(f"tool.{_name}", **args) as sp:
                    result = call_tool(data, _name, args)
                    sp["chars"] = len(json.dumps(result, default=str))
            except (ToolError, TypeError, ValueError) as exc:
                log.warning("Tool %s refused: %s", label, exc)
                record("tool_error", tool=_name, args=args, error=str(exc))
                return {"content": [{"type": "text", "text": f"Error: {exc}"}], "is_error": True}
            text = json.dumps(result, default=str)
            ms = (time.monotonic() - started) * 1000
            log.info("Tool %s -> %d chars in %.1f ms", label, len(text), ms)
            log.debug("Tool %s result: %s", _name, short(text, 500))
            record("tool", tool=_name, args=args, ms=round(ms, 1), result=result)
            return {"content": [{"type": "text", "text": text}]}

        annotations = ToolAnnotations(readOnlyHint=True)
        out.append(tool(name, description, input_schema(params), annotations)(handler))
    return out


class ClaudeBackend:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.last_api_key_source: str | None = None

    def options(self, system_prompt: str, output_schema: dict | None, web: bool, tools: list):
        from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server

        c = self.config
        c.workdir.mkdir(parents=True, exist_ok=True)  # empty folder: nothing to read there
        return ClaudeAgentOptions(
            system_prompt=system_prompt,
            tools=["WebSearch"] if web else [],
            allowed_tools=tool_names(web) if tools else (["WebSearch"] if web else []),
            permission_mode="dontAsk",  # anything not allowed above is denied, never asked
            mcp_servers={SERVER: create_sdk_mcp_server(SERVER, tools=tools)} if tools else {},
            strict_mcp_config=True,  # ignore MCP servers configured elsewhere on the machine
            setting_sources=[],  # no ~/.claude settings, hooks, apiKeyHelper or CLAUDE.md
            max_turns=c.max_turns,
            model=c.model,
            effort=c.effort,
            output_format={"type": "json_schema", "schema": output_schema}
            if output_schema
            else None,
            cwd=str(c.workdir),
            cli_path=c.cli_path,
            client_app="prediction-agent/1",
            stderr=lambda line: log.debug("claude stderr: %s", line.rstrip()),
        )

    async def _query(self, prompt: str, options, out: LlmOutcome) -> LlmOutcome:
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ToolUseBlock,
            query,
        )

        started = time.monotonic()
        turn = 0
        log.info(
            "LLM run starting (model %s, effort %s, max %d turns, timeout %d s, web search %s)",
            self.config.model or "default",
            self.config.effort or "default",
            self.config.max_turns,
            self.config.timeout_seconds,
            "WebSearch" in (options.tools or []),
        )
        with (
            trace.span(
                "llm.run",
                model=self.config.model or "default",
                effort=self.config.effort,
                max_turns=self.config.max_turns,
            ) as span_note,
            anyio.fail_after(self.config.timeout_seconds),
        ):
            async for msg in query(prompt=prompt, options=options):
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    out.api_key_source = msg.data.get("apiKeySource")
                    self.last_api_key_source = out.api_key_source
                    out.llm_model = msg.data.get("model")
                    out.session_id = msg.data.get("session_id")
                    log.info(
                        "Claude Code %s ready: model %s, apiKeySource=%s, session %s",
                        msg.data.get("claude_code_version"),
                        out.llm_model,
                        out.api_key_source,
                        out.session_id,
                    )
                    trace.event(
                        "claude.init",
                        version=msg.data.get("claude_code_version"),
                        model=out.llm_model,
                        api_key_source=out.api_key_source,
                    )
                    record(
                        "init",
                        model=out.llm_model,
                        api_key_source=out.api_key_source,
                        session_id=out.session_id,
                        tools=msg.data.get("tools"),
                    )
                    try:
                        require_subscription(out.api_key_source)  # fail closed, before any call
                    except Exception:
                        log.error("Stopped: not the Claude subscription login")
                        raise
                elif isinstance(msg, AssistantMessage):
                    turn += 1
                    trace.event(
                        "model.turn",
                        n=turn,
                        blocks=",".join(
                            type(b).__name__.removesuffix("Block") for b in msg.content
                        ),
                    )
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            log.debug("Model (turn %d): %s", turn, short(block.text, 800))
                            record("text", turn=turn, text=block.text)
                        elif isinstance(block, ToolUseBlock):
                            name = block.name.removeprefix(f"mcp__{SERVER}__")
                            if name == "StructuredOutput":  # the final answer, not a tool
                                log.info("Model answers: %s", short(block.input, 200))
                            else:
                                log.info("Model calls %s %s", name, short(block.input, 200))
                            record("tool_use", turn=turn, tool=block.name, input=block.input)
                    if msg.error:
                        log.warning("Model turn %d error: %s", turn, msg.error)
                elif isinstance(msg, ResultMessage):
                    out.structured = msg.structured_output
                    out.text = msg.result
                    out.num_turns = msg.num_turns
                    out.duration_ms = msg.duration_ms
                    out.cost_usd = msg.total_cost_usd
                    out.session_id = msg.session_id or out.session_id
                    if msg.is_error:
                        out.error = "; ".join(msg.errors or []) or msg.subtype
                    span_note.update(
                        turns=msg.num_turns,
                        tools=len(out.tool_calls),
                        cost_usd=f"{msg.total_cost_usd or 0:.4f}",
                    )
                    if msg.is_error:
                        span_note["error"] = out.error
                    record(
                        "result",
                        subtype=msg.subtype,
                        is_error=msg.is_error,
                        turns=msg.num_turns,
                        duration_ms=msg.duration_ms,
                        api_ms=msg.duration_api_ms,
                        cost_usd=msg.total_cost_usd,
                        usage=msg.usage,
                        structured_output=msg.structured_output,
                        text=msg.result,
                    )
        out.duration_ms = out.duration_ms or int((time.monotonic() - started) * 1000)
        level = logging.WARNING if out.error else logging.INFO
        log.log(
            level,
            "LLM run %s: %d turns, %d tool calls, %.1f s, API-equivalent $%s%s",
            "failed" if out.error else "finished",
            out.num_turns,
            len(out.tool_calls),
            out.duration_ms / 1000,
            f"{out.cost_usd:.4f}" if out.cost_usd is not None else "?",
            f" ({out.error})" if out.error else "",
        )
        return out

    async def run(
        self, *, system_prompt: str, prompt: str, data: PredictionInput, output_schema: dict
    ) -> LlmOutcome:
        out = LlmOutcome()
        tools = mcp_tools(data, out.tool_calls)
        opts = self.options(system_prompt, output_schema, data.options.web_search, tools)
        return await self._query(prompt, opts, out)

    async def check(self) -> LlmOutcome:
        """A tiny run with no tools: proves the subscription login works."""
        opts = self.options("Reply with exactly: OK", None, False, [])
        return await self._query("Say OK.", opts, LlmOutcome())
