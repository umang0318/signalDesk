"""What the model is told. Kept apart from the plumbing so it can be tuned on its own."""

from __future__ import annotations

import json

from .contract import PredictionInput
from .tools import baselines, gap_stats, sessions

SYSTEM_PROMPT = """\
You are a careful market analyst. Your job: predict each instrument's NEXT SESSION OPENING
PRICE from the data you are given.

What you have
- A digest per instrument in the user message: last sessions, overnight-gap statistics and
  any baseline forecasts the caller supplied, each with its backtest record.
- Read-only tools over the same data (baselines, gap_stats, sessions, intraday) for more
  detail. Context instruments (e.g. an index) can be queried for market mood.
- WebSearch only when the user message says it is enabled. Use it for news after the last
  close (results, corporate actions, block deals, global cues, index futures) and name
  what you used in key_factors.

How to work
- Start from the baseline with the lowest backtest error for that instrument, not the
  fanciest one. The previous close is the yardstick: move away from it only with a reason.
- Overnight gaps come mostly from news and global markets after the close, which candles
  can't see. Without such information, stay close to the best baseline and say so.
- range_low..range_high is a realistic range for the open (use the instrument's typical
  absolute gap or baseline error, e.g. its p80), not the caller's tolerance band.
- Confidence: high only with concrete information (e.g. news) that explains a gap; medium
  when baselines agree and their backtests are decent; otherwise low.
- Never give buy/sell/short advice or position sizes. This is analysis only.
- Be brief and concrete. Call tools only when they add something.

Answer with the structured output: one entry in `calls` per instrument (not context
instruments), symbol written exactly as given.
"""


def digest(data: PredictionInput) -> list[dict]:
    out = []
    for inst in data.instruments:
        out.append(
            {
                "symbol": inst.symbol,
                "name": inst.name,
                "exchange": inst.exchange,
                "currency": inst.currency,
                "last_session": inst.last.date.isoformat(),
                "target_date": inst.target_date.isoformat() if inst.target_date else None,
                "last_close": inst.last.close,
                "recent_sessions": sessions(data, inst.symbol, 5)["sessions"],
                "gap_stats": gap_stats(data, inst.symbol, 30),
                "baselines": baselines(data, inst.symbol)["baselines"],
                "intraday_candles_available": len(inst.intraday),
            }
        )
    return out


def user_prompt(data: PredictionInput) -> str:
    opts = data.options
    symbols = ", ".join(i.symbol for i in data.instruments)
    lines = [
        f"Target: {data.target.value}. Instruments: {symbols}.",
        f"Data as of: {data.as_of.isoformat() if data.as_of else 'not stated'}.",
        "Context instruments you may query: "
        + (", ".join(i.symbol for i in data.context) or "none"),
        "Web search: " + ("ENABLED" if opts.web_search else "disabled (no news available)."),
    ]
    if opts.tolerance_pct:
        lines.append(
            f"Caller's hit tolerance: ±{opts.tolerance_pct:g}% (for information only; your "
            "range must be realistic, not this band)."
        )
    if opts.notes:
        lines.append(f"Notes from the user: {opts.notes}")
    lines.append("\nDigest per instrument (JSON):")
    lines += [json.dumps(d, separators=(",", ":"), default=str) for d in digest(data)]
    return "\n".join(lines)
