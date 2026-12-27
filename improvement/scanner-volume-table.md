# Improvement idea: drop the `scanner_volume` table

**Status (2026-12-27):** idea only, not approved for building. Claude's recommendation: leave the table as it is for now.

## The idea

Umang's point: the values in `scanner_volume` are simple calculations (a sum, an average and a division), so why store them in a separate table?

The simpler design: remove `scanner_volume`, calculate the volume ratios from `candles`, and keep the latest results in memory while the app runs.

## How it works today

| | `candles` | `scanner_volume` |
|---|---|---|
| One row is | One 5-minute bar for a stock | One stock's volume result for the day |
| Rows per stock per day | About 75 | 1, overwritten at each recheck |
| Used by | Strategies, charts, backtests and the scanner | The current scanner only |
| If deleted | Must be downloaded from Groww again | Can be recalculated from `candles` |

`ratio` = volume so far today ÷ average volume by the same time over the past 20 sessions.

## Trade-offs

**For dropping the table**
- One less table, with no second copy of data that can be recalculated.
- Results can't be behind `candles` because of an old saved row. Results held in memory would still need refreshing.

**For keeping it**
- The scanner page reads about 500 saved rows. Calculating all 500 stocks means reading roughly 7.5 lakh candle rows (*estimate*: 500 stocks × about 1,500 rows each).
- Removing it means changing and retesting a working scanner for little gain.
- After a restart, the scanner uses the saved rows to see which stocks it has already checked (`_load_progress` in `scanner/service.py`). Without the table, it would need another way to know this, or would recheck every stock. *(Found in the code while writing this note; not part of the discussion.)*

**Not measured:** the time to calculate all 500 stocks from `candles`. The guess is seconds at most on Umang's Mac.

Raw candles and results stay separate in both designs: a ratio describes the whole day so far, so it doesn't belong on a 5-minute bar.

## If we pick this up later

1. Time the calculation for all 500 stocks from `candles`.
2. Decide how a restart knows which stocks are already checked, and which were read after the close.
3. Change `scanner/service.py` and `scanner/store.py`, then retest the scanner.

## Related

- The planned volume radar already follows the simpler approach: it calculates from `candles` and adds no results table.
- The proposed `preopen_snapshots` table is a different case. Its data can't be calculated from anything we have, and NSE only shows the latest session, so it has to be saved.
