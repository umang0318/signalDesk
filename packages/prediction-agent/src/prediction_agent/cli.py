"""`prediction-agent` command.

  prediction-agent serve                 run the HTTP API (its own process)
  prediction-agent check                 prove Claude Code uses your subscription login
  prediction-agent predict input.json    one prediction, no server; prints PredictionOutput
  prediction-agent schema                print the JSON schemas of the contracts

Global: --config PATH (else PREDICTION_AGENT_CONFIG, else ./prediction_agent.toml).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import anyio
from pydantic import ValidationError

from . import __version__, logs, trace
from .agent import PredictionAgent, PredictionError
from .auth import LOGIN_HELP, SubscriptionAuthError, has_oauth_token, scrub_env
from .config import load_config
from .contract import AgentHealth, LlmAnswer, PredictionInput, PredictionJob, PredictionOutput
from .llm import ClaudeBackend
from .server import JobStore, serve

log = logging.getLogger("prediction_agent.cli")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prediction-agent", description=__doc__.split("\n")[0])
    ap.add_argument("--config", help="Path to prediction_agent.toml")
    ap.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="Run the HTTP API on 127.0.0.1")
    sub.add_parser("check", help="Check the Claude subscription login with a tiny run")
    p = sub.add_parser("predict", help="Run one PredictionInput JSON file ('-' = stdin)")
    p.add_argument("input")
    sub.add_parser("schema", help="Print the contracts' JSON schemas")
    args = ap.parse_args(argv)

    if args.cmd == "schema":
        schemas = {
            m.__name__: m.model_json_schema()
            for m in (PredictionInput, LlmAnswer, PredictionOutput, PredictionJob, AgentHealth)
        }
        print(json.dumps(schemas, indent=2))
        return 0

    config = load_config(args.config)
    logs.configure(config.logging, verbose=args.verbose)
    trace.configure(config.trace)
    with trace.span("startup", tag="startup", cmd=args.cmd):
        trace.event("config", source=config.source or "defaults", port=config.port)
        removed = scrub_env()  # before Claude Code is ever started from this process
        trace.event("auth.scrub_env", removed=",".join(removed) or "none")
    log.info(
        "prediction-agent %s %s: config %s, model %s, effort %s, CLI %s, log file %s, "
        "transcripts %s",
        __version__,
        args.cmd,
        config.source or "built-in defaults",
        config.model or "Claude Code default",
        config.effort or "default",
        config.cli_path or "bundled",
        config.logging.file or "off",
        config.transcripts_dir if config.logging.transcripts else "off",
    )
    if config.trace:
        log.info("Trace mode on: every request and prediction run below is traced stage by stage")
    backend = ClaudeBackend(config)

    if args.cmd == "check":
        try:
            out = anyio.run(backend.check)
        except SubscriptionAuthError as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"FAIL: Claude Code couldn't run: {exc}\n{LOGIN_HELP}", file=sys.stderr)
            return 2
        if out.error:
            print(f"FAIL: {out.error}\n{LOGIN_HELP}", file=sys.stderr)
            return 2
        token = "set" if has_oauth_token() else "not set"
        print(
            f"OK: Claude subscription login in use (apiKeySource={out.api_key_source}, "
            f"model={out.llm_model}, CLAUDE_CODE_OAUTH_TOKEN={token}"
            + (f", ignored {', '.join(removed)}" if removed else "")
            + ")"
        )
        return 0

    agent = PredictionAgent(config, backend)
    if args.cmd == "predict":
        raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text()
        logs.job_id.set("cli")
        transcript = logs.Transcript(
            config.transcripts_dir if config.logging.transcripts else None, "cli", "-"
        )
        logs.current.set(transcript)
        try:
            data = PredictionInput.model_validate_json(raw)
            transcript.set(request_id=data.request_id)
            output = anyio.run(agent.predict, data)
            transcript.set(status="done", output=output)
        except ValidationError as exc:
            print(f"Invalid input: {exc}", file=sys.stderr)
            return 1
        except (PredictionError, SubscriptionAuthError) as exc:
            transcript.set(status="failed", error=str(exc))
            print(f"FAIL: {exc}", file=sys.stderr)
            return 2
        finally:
            if path := transcript.save():
                log.info("Transcript: %s", path)
        print(output.model_dump_json(indent=2))
        return 0

    store = JobStore(agent, config)
    store.removed_env = removed
    serve(store, config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
