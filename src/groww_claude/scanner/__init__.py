"""News + volume scanner: shortlist stocks with fresh news and unusually high volume.

  config.py    settings from config.toml [scanner] and the adjustable Filters
  nse.py       NSE's public files and announcement search (universe, market cap, holidays)
  news.py      NewsSource registry (add news sites here) and the routine-filing filter
  calendar.py  trading days, previous close
  volume.py    volume so far today vs the usual volume by the same time of day
  rules.py     which rules a stock passes or fails, and which list it belongs to
  store.py     database reads/writes
  service.py   Scanner: catch-up, next-day preparation, the background loop, page data

Plain rules only: no LLM and no orders.
"""

from .config import Filters, ScannerConfig
from .service import Scanner

__all__ = ["Filters", "Scanner", "ScannerConfig"]
