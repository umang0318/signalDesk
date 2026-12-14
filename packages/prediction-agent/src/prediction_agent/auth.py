"""Make the agent use the Claude subscription you are logged in with, never an API key.

Claude Code (the CLI the Agent SDK drives) picks its credential roughly in this order:
cloud-provider switches (Bedrock / Vertex / Foundry), ANTHROPIC_AUTH_TOKEN,
ANTHROPIC_API_KEY, an apiKeyHelper in settings, and only then the claude.ai login (Pro/Max
subscription, the same account as the Claude desktop app). So a stray ANTHROPIC_API_KEY in
your shell would silently bill the API instead of using your subscription.

Two guards, applied in the agent process only (a separate process, so nothing else is
affected):
  1. scrub_env() removes every variable that would override the login before Claude Code
     starts. CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) is a subscription token,
     so it is kept.
  2. require_subscription() checks Claude Code's own report (`apiKeySource` in the init
     message, sent before any model call) and stops the run unless it is "none", i.e. no
     API key is in use. The agent's Claude Code session also loads no settings files
     (setting_sources=[]), so an apiKeyHelper in ~/.claude can't kick in.
"""

from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping

log = logging.getLogger(__name__)

OVERRIDING_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
SUBSCRIPTION_SOURCES = frozenset({"none"})  # apiKeySource when no API key is in use

LOGIN_HELP = (
    "Log Claude Code in with your Claude account: run `claude` in a terminal, type /login "
    "and pick your Claude subscription (or run `claude setup-token` and set "
    "CLAUDE_CODE_OAUTH_TOKEN). Then run `prediction-agent check`."
)


class SubscriptionAuthError(RuntimeError):
    """Claude Code would not use the subscription login."""


def scrub_env(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Drop API-key/provider variables; returns the names removed (never the values)."""
    env = os.environ if environ is None else environ
    removed = [name for name in OVERRIDING_ENV if name in env]
    for name in removed:
        del env[name]
    if removed:
        log.warning("Ignoring %s so the agent uses your Claude subscription", ", ".join(removed))
    return removed


def has_oauth_token(environ: MutableMapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get(OAUTH_TOKEN_ENV))


def require_subscription(api_key_source: str | None) -> None:
    if api_key_source in SUBSCRIPTION_SOURCES:
        return
    raise SubscriptionAuthError(
        f"Claude Code would use {api_key_source or 'an unknown credential'} instead of your "
        "Claude subscription, so the run was stopped before calling the model. " + LOGIN_HELP
    )
