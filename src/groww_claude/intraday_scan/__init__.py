"""Intraday scanners run from the terminal (`intraday-scan`). They only find and alert.

config.py      settings from config.toml [intraday_scan]
nse_files.py   NSE's dated daily files (kept in data/nse) and AMFI's size list
actions.py     splits, bonuses and other corporate actions; adjusts older prices
daily.py       daily candles in the shared `candles` table (source "nse", interval "1day")
indicators.py  ATR and average volume
filters.py     the filters every scan shares
prepare.py     builds the filtered stock list for one session, using earlier data only
preopen.py     saved pre-open snapshots
base.py        what a scan is (registry), its results, ranking
gap.py         the gap scan
news.py        filings since the previous close
sectors.py     Nifty 50 and sector index changes
output.py      terminal text, CSV files, shortlist
cli.py         the `intraday-scan` command
"""
