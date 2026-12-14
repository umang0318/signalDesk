"""Standalone next-open prediction agent (Claude Agent SDK, Claude subscription login).

Independent of any app: callers send a PredictionInput (their own market data) and get a
PredictionOutput back, in-process (`PredictionAgent`) or over HTTP (`AgentClient` against
`prediction-agent serve`). See README.md.
"""

__version__ = "0.1.0"

from .contract import (  # noqa: E402
    CONTRACT_VERSION,
    BaselineForecast,
    Candle,
    Instrument,
    LlmAnswer,
    LlmCall,
    Prediction,
    PredictionInput,
    PredictionJob,
    PredictionOptions,
    PredictionOutput,
    Session,
)

__all__ = [
    "CONTRACT_VERSION",
    "BaselineForecast",
    "Candle",
    "Instrument",
    "LlmAnswer",
    "LlmCall",
    "Prediction",
    "PredictionInput",
    "PredictionJob",
    "PredictionOptions",
    "PredictionOutput",
    "Session",
    "__version__",
]
