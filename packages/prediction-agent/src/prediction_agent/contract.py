"""Pydantic contracts of the prediction agent. Everything that enters or leaves it is one
of these models, so any caller (a web app, a script, a notebook) can use the agent
without knowing how it works inside.

  PredictionInput    caller -> agent: the instruments and their market data. This is also
                     exactly what the LLM is shown (it is the LLM's input contract).
  LlmAnswer          LLM -> agent: the JSON schema handed to the model as its structured
                     output format; its reply is validated against it (LLM output contract).
  PredictionOutput   agent -> caller: the model's calls checked against the input data.
  PredictionJob      the HTTP envelope around an output while the agent works on it.
  AgentHealth        GET /health.

Bump CONTRACT_VERSION when a field is removed or changes meaning; adding an optional
field is backwards compatible. The agent knows nothing about brokers, databases or where
the data comes from: the caller supplies it. It is analysis only: nothing here is an
order or a buy/sell recommendation.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

CONTRACT_VERSION = "1"

_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9_&.:\-]{0,39}$")


def _symbol(raw: str) -> str:
    sym = raw.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise ValueError(f"{raw!r} is not a valid symbol (letters, digits, _ & . : -)")
    return sym


Symbol = Annotated[str, AfterValidator(_symbol)]
Price = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------------------- enums
class Target(StrEnum):
    """What to predict. New targets get a value here and a branch in prompts.py."""

    NEXT_OPEN = "next_open"


class Direction(StrEnum):
    UP = "up"
    DOWN = "down"
    FLAT = "flat"


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


# ============================================================ LLM input (from caller)
class Session(_Model):
    """One trading session (day), oldest first in a list."""

    date: date
    open: Price
    high: Price
    low: Price
    close: Price
    volume: float = Field(0, ge=0)
    vwap: Price | None = None

    @model_validator(mode="after")
    def _ohlc(self) -> Session:
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError(f"{self.date}: needs low <= open, close <= high")
        return self


class Candle(_Model):
    """An intraday candle of the latest session (any interval)."""

    ts: datetime
    open: Price
    high: Price
    low: Price
    close: Price
    volume: float = Field(0, ge=0)


class BaselineForecast(_Model):
    """A forecast the caller already has (e.g. a statistical model), with its track
    record if known. The agent may lean on, adjust or ignore it."""

    model: str = Field(max_length=60)
    description: str | None = Field(None, max_length=300)
    predicted: Price
    backtest_days: int = Field(0, ge=0)
    hit_rate_pct: float | None = Field(None, ge=0, le=100)
    mae_pct: float | None = Field(None, ge=0)
    median_abs_error_pct: float | None = Field(None, ge=0)
    p80_abs_error_pct: float | None = Field(None, ge=0)
    bias_pct: float | None = None
    direction_right_pct: float | None = Field(None, ge=0, le=100)


class Instrument(_Model):
    symbol: Symbol
    name: str | None = Field(None, max_length=120)
    exchange: str | None = Field(None, max_length=20)
    currency: str = Field("INR", max_length=3)
    sessions: list[Session] = Field(min_length=2, max_length=250, description="Oldest first")
    intraday: list[Candle] = Field(default_factory=list, max_length=400)
    baselines: list[BaselineForecast] = Field(default_factory=list, max_length=10)
    target_date: date | None = Field(None, description="Session being predicted, if known")

    @field_validator("sessions")
    @classmethod
    def _ordered(cls, v: list[Session]) -> list[Session]:
        days = [s.date for s in v]
        if days != sorted(set(days)):
            raise ValueError("sessions must be oldest first with no duplicate dates")
        return v

    @property
    def last(self) -> Session:
        return self.sessions[-1]


class PredictionOptions(_Model):
    web_search: bool = Field(False, description="Let the agent search the web for news")
    notes: str | None = Field(None, max_length=2000, description="Extra context from the user")
    tolerance_pct: float | None = Field(None, gt=0, le=5, description="Caller's hit band, info")


class PredictionInput(_Model):
    contract_version: Literal["1"] = CONTRACT_VERSION
    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12], max_length=64)
    target: Target = Target.NEXT_OPEN
    as_of: datetime | None = Field(None, description="When the data was taken")
    instruments: list[Instrument] = Field(min_length=1, max_length=25)
    context: list[Instrument] = Field(
        default_factory=list, max_length=5, description="E.g. an index, for market mood"
    )
    options: PredictionOptions = Field(default_factory=PredictionOptions)

    @model_validator(mode="after")
    def _unique(self) -> PredictionInput:
        syms = [i.symbol for i in [*self.instruments, *self.context]]
        if len(set(syms)) != len(syms):
            raise ValueError("each symbol may appear only once across instruments and context")
        return self


# =========================================================== LLM output (from model)
class LlmCall(_Model):
    """One instrument as the model must answer it."""

    symbol: str = Field(description="Exactly as given in the input")
    predicted_open: float = Field(gt=0, description="Predicted next opening price")
    range_low: float = Field(gt=0, description="Low end of a realistic range for the open")
    range_high: float = Field(gt=0, description="High end of a realistic range for the open")
    direction: Direction = Field(description="Predicted open vs last close")
    confidence: Confidence
    based_on: str | None = Field(None, description="Baseline model leaned on most, if any")
    rationale: str = Field(max_length=1500, description="Plain-English reasoning, 2-5 sentences")
    key_factors: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def _range_holds_prediction(self) -> LlmCall:
        if not self.range_low <= self.predicted_open <= self.range_high:
            raise ValueError("range_low <= predicted_open <= range_high must hold")
        return self


class LlmAnswer(_Model):
    """The model's whole answer (its structured-output schema)."""

    calls: list[LlmCall]
    summary: str = Field(max_length=2000, description="Overall view across the instruments")
    caveats: list[str] = Field(default_factory=list, max_length=8)


# ========================================================= agent output (to caller)
class Prediction(_Model):
    symbol: str
    as_of: date = Field(description="Session whose close the prediction starts from")
    target_date: date | None = None
    last_close: float
    predicted_open: float
    predicted_change_pct: float = Field(description="Predicted open vs last close, in %")
    range_low: float
    range_high: float
    direction: Direction
    confidence: Confidence
    based_on: str | None = None
    rationale: str
    key_factors: list[str] = Field(default_factory=list)


class RunInfo(_Model):
    llm_model: str | None = None
    auth: Literal["subscription"] = "subscription"
    api_key_source: str | None = Field(None, description='Claude Code\'s report; "none" = login')
    session_id: str | None = None
    num_turns: int = 0
    duration_ms: int = 0
    tool_calls: list[str] = Field(default_factory=list)
    api_equivalent_cost_usd: float | None = Field(
        None, description="What the run would cost on the API; not billed on a subscription"
    )


class PredictionOutput(_Model):
    contract_version: Literal["1"] = CONTRACT_VERSION
    request_id: str
    target: Target = Target.NEXT_OPEN
    predictions: list[Prediction] = Field(default_factory=list)
    summary: str | None = None
    caveats: list[str] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict, description="symbol -> why skipped")
    run: RunInfo | None = None


# ============================================================== HTTP envelope/health
def _now() -> datetime:
    return datetime.now(UTC)


class PredictionJob(_Model):
    contract_version: Literal["1"] = CONTRACT_VERSION
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    request_id: str
    status: Status = Status.QUEUED
    created_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    symbols: list[str] = Field(default_factory=list)
    output: PredictionOutput | None = None
    error: str | None = Field(None, description="Why the whole run failed")

    @property
    def finished(self) -> bool:
        return self.status in (Status.DONE, Status.FAILED)


class AuthInfo(_Model):
    mode: Literal["subscription"] = "subscription"
    removed_env: list[str] = Field(
        default_factory=list, description="API-key variables dropped so they can't override"
    )
    oauth_token_env: bool = Field(False, description="CLAUDE_CODE_OAUTH_TOKEN is set")
    cli: str = Field(description='"bundled" or the configured Claude Code path')
    last_api_key_source: str | None = None


class AgentHealth(_Model):
    contract_version: Literal["1"] = CONTRACT_VERSION
    ok: bool = True
    version: str
    llm_model: str | None = None
    web_search_default: bool = False
    auth: AuthInfo
    queued: int = 0
    running: int = 0


class ErrorReply(_Model):
    error: str
