"""The agent core: PredictionInput in, PredictionOutput out.

  1. Show the model a digest of the input (prompts.py) with read-only tools over the same
     data (tools.py), through an LlmBackend (llm.py).
  2. Validate its answer against contract.LlmAnswer.
  3. Check every call against the input (known symbol, sane distance from the last close)
     and turn it into a contract.Prediction. Bad calls go to `errors`, never to output.

Usable on its own:  `await PredictionAgent(load_config()).predict(data)`.
"""

from __future__ import annotations

import json
import logging

from pydantic import ValidationError

from . import trace
from .auth import SubscriptionAuthError
from .config import AgentConfig
from .contract import (
    Direction,
    LlmAnswer,
    Prediction,
    PredictionInput,
    PredictionOutput,
    RunInfo,
)
from .llm import ClaudeBackend, LlmBackend, LlmOutcome
from .logs import record
from .prompts import SYSTEM_PROMPT, user_prompt

log = logging.getLogger(__name__)

FLAT_BELOW_PCT = 0.01


class PredictionError(RuntimeError):
    """The run as a whole failed (the message is safe to show)."""


def parse_answer(out: LlmOutcome) -> LlmAnswer:
    """The structured output, or a JSON object found in the final text as a fallback."""
    raw = out.structured
    if raw is None and out.text:
        start, end = out.text.find("{"), out.text.rfind("}")
        if start != -1 and end > start:
            try:
                raw = json.loads(out.text[start : end + 1])
            except json.JSONDecodeError:
                raw = None
    if raw is None:
        raise PredictionError(out.error or "The model returned no answer")
    try:
        return LlmAnswer.model_validate(raw)
    except ValidationError as exc:
        raise PredictionError(f"The model's answer didn't match the contract: {exc}") from exc


def check_calls(
    data: PredictionInput, answer: LlmAnswer, max_change_pct: float
) -> tuple[list[Prediction], dict[str, str]]:
    calls = {c.symbol.strip().upper(): c for c in answer.calls}
    preds, errors = [], {}
    for inst in data.instruments:
        call = calls.get(inst.symbol)
        if call is None:
            log.warning("%s: the model gave no prediction", inst.symbol)
            errors[inst.symbol] = "The model gave no prediction"
            continue
        close = inst.last.close
        change = (call.predicted_open / close - 1) * 100
        lo, hi = close * (1 - max_change_pct / 100), close * (1 + max_change_pct / 100)
        if abs(change) > max_change_pct or call.range_low < lo or call.range_high > hi:
            log.warning(
                "%s rejected: predicted %g (%+.2f%%), range %g-%g vs close %g",
                inst.symbol,
                call.predicted_open,
                change,
                call.range_low,
                call.range_high,
                close,
            )
            errors[inst.symbol] = (
                f"Rejected: predicted open {call.predicted_open:g} ({change:+.1f}%) or its "
                f"range is more than {max_change_pct:g}% from the last close {close:g}"
            )
            continue
        if abs(change) < FLAT_BELOW_PCT:
            direction = Direction.FLAT
        else:
            direction = Direction.UP if change > 0 else Direction.DOWN
        if direction != call.direction:
            log.info("%s: model said %s, numbers say %s", inst.symbol, call.direction, direction)
        preds.append(
            Prediction(
                symbol=inst.symbol,
                as_of=inst.last.date,
                target_date=inst.target_date,
                last_close=close,
                predicted_open=round(call.predicted_open, 4),
                predicted_change_pct=round(change, 3),
                range_low=round(call.range_low, 4),
                range_high=round(call.range_high, 4),
                direction=direction,  # from the numbers, so it can't contradict them
                confidence=call.confidence,
                based_on=call.based_on,
                rationale=call.rationale,
                key_factors=call.key_factors,
            )
        )
    extra = calls.keys() - {i.symbol for i in data.instruments}
    if extra:
        log.info("Model answered for symbols not asked: %s (ignored)", ", ".join(sorted(extra)))
    return preds, errors


class PredictionAgent:
    def __init__(self, config: AgentConfig, backend: LlmBackend | None = None) -> None:
        self.config = config
        self.backend = backend or ClaudeBackend(config)

    async def predict(self, data: PredictionInput) -> PredictionOutput:
        """Raises PredictionError / SubscriptionAuthError / TimeoutError if the run fails."""
        with trace.span(
            "predict",
            request=data.request_id,
            instruments=len(data.instruments),
            context=len(data.context),
            web=data.options.web_search,
        ) as sp:
            output = await self._predict(data)
            sp["predicted"] = len(output.predictions)
            sp["skipped"] = len(output.errors)
            return output

    async def _predict(self, data: PredictionInput) -> PredictionOutput:
        with trace.span("prompt.build") as sp:
            prompt = user_prompt(data)
            sp["chars"] = len(prompt)
        log.info(
            "Prediction %s: %s (context %s, web search %s, %d sessions, %d baselines)%s",
            data.request_id,
            ", ".join(i.symbol for i in data.instruments),
            ", ".join(i.symbol for i in data.context) or "none",
            data.options.web_search,
            sum(len(i.sessions) for i in data.instruments),
            sum(len(i.baselines) for i in data.instruments),
            " with notes" if data.options.notes else "",
        )
        log.debug("Prompt (%d chars):\n%s", len(prompt), prompt)
        record("prompt", system=SYSTEM_PROMPT, user=prompt)
        try:
            out = await self.backend.run(
                system_prompt=SYSTEM_PROMPT,
                prompt=prompt,
                data=data,
                output_schema=LlmAnswer.model_json_schema(),
            )
        except SubscriptionAuthError:
            raise
        except TimeoutError as exc:
            raise PredictionError(
                f"No answer within {self.config.timeout_seconds} s (llm.timeout_seconds)"
            ) from exc
        try:
            with trace.span("answer.parse", structured=out.structured is not None) as sp:
                answer = parse_answer(out)
                sp["calls"] = len(answer.calls)
        except PredictionError as exc:
            log.warning("Answer rejected: %s", exc)
            record("answer_rejected", error=str(exc))
            raise
        with trace.span("answer.check", calls=len(answer.calls)) as sp:
            preds, errors = check_calls(data, answer, self.config.max_change_pct)
            sp["predicted"], sp["rejected"] = len(preds), len(errors)
        record("checked", predictions=len(preds), errors=errors)
        for p in preds:
            log.info(
                "%s: %g -> %g (%+.3f%%, %s confidence, range %g-%g)",
                p.symbol,
                p.last_close,
                p.predicted_open,
                p.predicted_change_pct,
                p.confidence.value,
                p.range_low,
                p.range_high,
            )
        log.info(
            "Prediction %s: %d predicted, %d skipped, %d turns, %d tool calls",
            data.request_id,
            len(preds),
            len(errors),
            out.num_turns,
            len(out.tool_calls),
        )
        return PredictionOutput(
            request_id=data.request_id,
            target=data.target,
            predictions=preds,
            summary=answer.summary,
            caveats=answer.caveats,
            errors=errors,
            run=RunInfo(
                llm_model=out.llm_model,
                api_key_source=out.api_key_source,
                session_id=out.session_id,
                num_turns=out.num_turns,
                duration_ms=out.duration_ms,
                tool_calls=out.tool_calls,
                api_equivalent_cost_usd=out.cost_usd,
            ),
        )
