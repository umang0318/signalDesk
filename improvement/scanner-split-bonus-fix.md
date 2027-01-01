# Known bug: `/scanner` doesn't adjust for splits and bonuses

**Status (2026-12-27):** known bug, not yet approved for fixing. Claude recommends fixing it, as a separate change from the new intraday scanner.

## What happened

On 23 December, Bosch (BOSCHLTD) started trading after a 3:1 bonus and a face value split from ₹10 to ₹2. Together, 1 old share became 20 new shares (4 × 5).

| Bosch | Scanner's data gives | Adjusted for 20:1 |
|---|---|---|
| Volume on 23 Dec | 102.6x normal | about 5.1x |
| Price change on 23 Dec | about -94% | about +19.5% |
| Volume on 24 Dec | 16.4x normal | about 4.1x |

The adjusted figures were worked out from the saved candles and closes while writing this note. Volume really was high, but nowhere near 102.6x.

## Cause

Groww's candles and NSE's closing prices aren't adjusted for splits or bonuses.

- **Volume:** `measure` in `scanner/volume.py` divides today's volume, in new shares, by an average of past volumes in old shares.
- **Price:** `rows` in `scanner/service.py` compares today's price with the previous close in old shares.

## Effect

- After a split or bonus, the volume ratio is too high, so a stock can pass the 2x rule wrongly. This fades over the next 20 sessions as old days leave the average.
- On the first day, the price seems to crash. A stock that is really up fails the "price up" filter, so it can be missing from the main list.
- A share consolidation does the opposite: volume looks too low and price too high.
- The page shows a "check for split" label when the price moves more than 25%, but it doesn't correct anything. The label normally goes after the first day, while the volume ratio stays wrong.

## Suggested fix

Reuse the adjustment in the new intraday scanner. The code suggests this is practical: `adjust` in `intraday_scan/actions.py` restates older prices and volumes in today's shares, and it takes the same kind of candle table that the current scanner reads. This hasn't been built or tested.

1. Move `actions.py` and the download of NSE's corporate actions (`corporate_actions` in `intraday_scan/nse_files.py`) somewhere both scanners can use. The new scanner already imports from the current one, so importing back the other way would tangle them.
2. Get the corporate actions once a day, before the first volume check, covering the 20-session lookback.
3. Adjust the candles before calling `measure`, and apply the same factor to the previous official close.
4. Decide what to do if NSE's list can't be downloaded. Suggestion: keep scanning and show a warning.
5. Recalculate affected saved rows in `scanner_volume`, such as Bosch on 23 and 24 December.
6. Test with Bosch: about 5.1x and +19.5% on 23 December.

**Limit:** rights issues and demergers have no exact ratio, so they can't be corrected this way. The new scanner flags them, and the current one could do the same.

**Timing:** the intraday scanner is still being built, so start this once its code has settled.
