"""Reusable building blocks for intraday strategies.

Nothing here registers a strategy. Strategies compose these pieces:
  indicators  session VWAP, EMA, opening range, relative volume, average turnover
  entries     pluggable entry signals (registry: ENTRIES / register_entry)
  risk        per-trade sizing and per-stock limits (RiskLimits)
  exits       a bar-by-bar trade walker with target / stop / square-off (Bracket)
"""
