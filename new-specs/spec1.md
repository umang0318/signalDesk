# Spec 1: gap and volume scanner

**Status: approved by Umang on 2026-12-27.** Steps 1 to 3 are built, plus a read-only SignalDesk page for the results (Umang on 2026-12-27: "it should be modular and run on its own", so `intraday-scan run` does every scan at its own time); work stops after each step for review.

**Decided:** pre-open data goes into a new `preopen_snapshots` table, with no migration tool for now. See [Database](#database).

Contents: [Part 1, the original request](#part-1-original-request) and [Part 2, the build plan](#part-2-build-plan). Where they differ, the plan's [Decisions](#decisions-needed) table says so.

---

# Part 1: original request

Umang's words, 2026-12-27.

Build a Python stock scanner for NSE cash-market intraday trading. It only finds and alerts; it must never place, modify or cancel orders.

### Before coding

I already have a Groww API implementation. Read my existing code first and reuse its authentication, data client, rate limiting and caching; add only what is missing and do not change how existing features behave. Then read the current official Groww API docs and NSE. Do not guess endpoints, limits or market timings. Show me your plan and any data you cannot get, then wait for my approval.

### Scanners

1. Gap (after the pre-open price is set): gap from previous close at least 2% up or down, with pre-open traded quantity above PREOPEN_MIN (config; log values for 2-3 weeks before setting it).
2. Volume radar (every 5 minutes from 9:20): volume so far at least 2x the 20-day average for the same time of day, and a day move of at least VOLRADAR_MIN_MOVE_PCT (config, start 2%).

### Common filters (all in config.yaml)

* Price Rs 10 to 20,000
* 20-day average daily volume above 10 lakh shares
* ATR(14, daily) at least 2% of price
* Exclude trade-to-trade stocks; flag ASM/GSM stocks and stocks at or near a circuit limit
* Show change against Nifty 50 and the sector index
* Show recent NSE corporate announcements; if unavailable, show "news not checked". Mark a stock as a candidate only when news is confirmed
* Flag "sector move" when 3 or more results belong to the same sector
* Market cap at least MCAP_MIN_CR (config, start Rs 30,000 crore)
* Label each result large, mid or small cap using the latest AMFI classification; show free float if available
* If market cap data is missing, flag the stock; do not silently pass or drop it

### Output

Top 10 per scan, ranked by relative volume: symbol, gap %, day change %, relative volume, ATR %, sector change %, flags, news. Let me shortlist 2-3 names for the day. Print to console, save to CSV, optional Telegram alert.

### Later (not in this build)

Momentum (bull flag) and reversal scanners. Keep the scanner interface open for them.

### Engineering

* Use my existing Groww client for all broker data; keep the scanner in its own module
* Keys only from environment variables; never log them
* I already save Groww data in a database. Inspect its schema first and use it for history and replay; fetch only missing candles; no duplicate rows (unique on symbol, interval, timestamp); ask before any schema change
* Respect rate limits; retry with backoff
* Use IST and the NSE holiday calendar
* Fail loudly on missing or stale data
* A replay mode for any past date that uses only data available at that time (no look-ahead)
* Unit tests for gap, ATR and relative volume with small sample data
* README with setup and daily run steps

### Build order

1. Data download and cache 2. Gap scanner 3. Volume radar 4. Replay 5. Alerts. After each step, run the tests, show me the output and stop.

---

# Part 2: build plan

Both scanners can be built on the existing Groww client and database. The main gaps are past pre-open quantities, free float, and live Groww prices, which are still unconfirmed.

## Decisions needed

| # | Decision | Recommendation | Why |
| --- | --- | --- | --- |
| 1 | Relation to the existing `/scanner` page | New separate module; `/scanner` stays exactly as it is | `/scanner` wants news and rising stocks only. The new one covers both directions and adds liquidity and ATR filters. It reuses `/scanner`'s NSE download, holiday, news and volume code. |
| 2 | Where to save pre-open data | One new table, `preopen_snapshots`; no existing table changes | See [Database](#database) |
| 3 | Settings file (request says config.yaml) | A new section in the existing `config.toml` | One settings file for the whole app |
| 4 | API keys | New commands accept keys only from environment variables, including the git-ignored `.env`. The existing app keeps reading the `keys` file. | Umang needs to copy the two Groww values into `.env` |
| 5 | Share of Groww candle requests | 30 a minute for the radar | `/scanner` uses up to 60 of the app's own limit of 100, leaving 10 for strategy pages |
| 6 | Ranking the gap scan at first | Pre-open quantity as a % of 20-day average daily volume | True pre-open relative volume needs about 20 days of saved snapshots. The scan switches over once they exist. |
| 7 | Stock universe | Current Nifty 500 | 147 of its stocks pass the price, volume, ATR, market cap and trade-to-trade filters on 24 December data. All NSE stocks would add only about 2. |

## Database

**Option A, chosen: a new `preopen_snapshots` table.** One row per stock per day.

| Column | Meaning |
| --- | --- |
| `day`, `symbol` | Unique key |
| `price` | Pre-open (equilibrium) price |
| `previous_close` | Previous close adjusted for splits and bonuses, worked out as pre-open price minus NSE's reported change (NSE's own "previous close" is not adjusted) |
| `quantity` | Pre-open traded quantity |
| `captured_at` | When the snapshot was saved |

**Option B: extra columns on `scanner_daily`.** It already has one row per stock per day, but:

- `/scanner` deletes and rewrites a day's rows when NSE's market-cap file arrives in the evening. That would erase the morning's pre-open values unless `/scanner`'s code changes too.
- Its close and market cap columns are required, and neither is known at 9:12.
- An existing table would have to be altered. A new table is created automatically.

Either way, the data must be saved daily because NSE only shows the latest session.

**What goes elsewhere:**

- Daily prices go into `candles` as separate daily rows, under their own source and interval.
- NSE's dated reference files (series, price bands, ASM/GSM) are kept in the `data` folder.
- Scan results and the shortlist are saved as CSV.
- The radar does not write to `scanner_volume`, because it would overwrite `/scanner`'s readings.

**What is already there:**

- 5-minute candles for about 500 stocks from 25 November 2026, and about 50 from 4 August 2026.
- `candles` is already unique on source, symbol, interval and timestamp, so duplicate rows are impossible.
- If `/scanner` and the radar request the same stock at once, one request can be wasted, but no duplicate is stored. That code is left alone.

## Data that is missing or unconfirmed

| Data | Status | What the scanner will do |
| --- | --- | --- |
| Pre-open quantity for past dates | Not available. Groww does not document it, and NSE's page returned only the last session. | Save it daily from step 2. Older gap replays use the official opening price and show "pre-open quantity not available". |
| Free float | Not available. NSE refused the stock-quote request, and AMFI's file lacks it. | Show "not available" |
| Live Groww prices and exact circuit limits | Not confirmed. Login was refused on 27 December, probably because the key needs daily approval. The key was refused live prices in November. | Work from 5-minute candles. Use live prices only if a test succeeds. |
| Circuit limits without live access | Partly available. NSE publishes bands of 2, 5, 10 or 20%, but lists many stocks as "No Band". | Calculate from the band and previous close; show "no fixed band" for the rest |
| Sector index for every stock | Partly available. No matching NSE index found for Capital Goods, Consumer Services, Power, Services, Construction, Telecom, Textiles or Diversified: about 41 of the 147 stocks. | Show "no sector index" |
| Sector change at 9:12 | Not confirmed; needs a check on a trading morning | Show "not available" if NSE has not updated it |
| Sector indices during past days | Partly available. Groww lists Auto, IT, Metal, Pharma, FMCG, Realty, Media, Financial Services and banks; their candles are untested. | Radar replay leaves other sectors blank |
| Past Nifty 500 membership | No dated list found | Replay uses today's list and says so |
| AMFI size list for past periods | June 2026 works; December 2025 was not at the matching address | Replay before August 2026 shows size as "not available" |
| News beyond company filings | Only NSE announcements are connected | Candidate only with a non-routine filing since the previous close; a failed check shows "news not checked" |
| Groww's candle request limit | Not documented | Keep the app's cautious limit and back off on errors |

## How it will work

### Market timings

- **Pre-open, since 7 September 2026:** order entry closes at a random moment between 9:08 and 9:10, and matching ends by 9:12. The gap scan runs just after 9:12 and stops with an error if the snapshot is not from today.
- **Closing auction, since 7 December 2026:** normal trading runs to 3:30 pm and an auction follows. The previous close comes from NSE's official file, not the last candle.
- **Volume after 3:15 pm:** Reliance candles from 2 and 4 December show almost no trading from 3:15 to 3:25 pm under the earlier auction timings. The radar stops at 3:15 pm to avoid comparing unlike days. The same mismatch can inflate `/scanner`'s late readings until about 5 January 2027.

### Splits and bonuses

Found during step 1: neither NSE's daily files nor the saved Groww candles are adjusted. A 1:1 bonus looks like a 50% fall and doubled volume. Earlier prices and volumes are rescaled using NSE's corporate actions list. Rights issues and demergers have no exact ratio, so their overnight jump is left out of the ATR and the stock is flagged.

### Sources of each item

| Item | Source |
| --- | --- |
| 5-minute candles, Nifty 50 | Groww, through the existing client and cache |
| Daily prices and volume, ATR, average volume, previous close | NSE daily file |
| Pre-open price and quantity | NSE pre-open page |
| Trade-to-trade series, price bands, ASM/GSM | NSE daily files, also available for past dates |
| Market cap, announcements, holidays | NSE, through the existing `/scanner` code |
| Large, mid or small cap | AMFI list for the six months to June 2026, until a newer one is out |

NSE's pre-open, index and announcement pages are not documented for programs and could change without notice. Any failure is shown as an error.

### Radar speed

- At 30 requests a minute, 147 stocks take about 5 minutes. The first complete list arrives around 9:25, and a reading can be about 5 minutes old. Each row shows its candle time.
- If live prices work, three requests find the stocks that have moved 2%, and only those need candles. Over the last 20 sessions, 20 to 66 of the 147 closed at least 2% up or down.

### Expected gap results

Expect a short list, not a full top 10. On each of the last 20 sessions, 0 to 6 of the 147 stocks opened with a 2% gap, before any quantity filter. The count uses the stocks that pass the filters now.

### Replay without look-ahead

- Each replay has a cut-off time. It uses only candles closed by then, announcements published by then, and daily files from the previous session or earlier. A test fails if later data gets in.
- Exception, marked on the row: if a stock had no pre-open trade, its official open is the first trade after 9:15.
- Radar replay has 20 earlier sessions stored for dates from 23 December 2026. Earlier dates download the missing candles first.

## Build steps

After each step: run the tests, show the output and stop.

1. **Data download and cache.** Daily files, reference data, pre-open storage and the common filters. Shows how many stocks pass or fail each filter and which have missing data. Includes the ATR tests.
2. **Gap scanner.** Includes the daily pre-open log. `PREOPEN_MIN` stays unset, and results say so, until Umang chooses a value from 2 to 3 weeks of logs. Includes the gap tests.
3. **Volume radar.** Every 5 minutes from 9:20 to 3:15 pm. Includes the relative volume tests.
4. **Replay.** Either scan, for a past date, with the cut-off rule.
5. **Alerts.** Optional Telegram message, with its token read from environment variables, and the finished README.

The scanners run as terminal commands, print to the console and save CSV files. A shortlist command saves 2 or 3 names for the day. Each scanner is a plug-in, so momentum and reversal can be added later. Nothing in the module can place an order.

## Sources

- Groww: [rate limits](https://groww.in/trade-api/docs/curl), [live data](https://groww.in/trade-api/docs/python-sdk/live-data), [historical candles](https://groww.in/trade-api/docs/python-sdk/backtesting)
- NSE: [pre-open FAQ, effective 7 September 2026](https://nsearchives.nseindia.com/web/mediaattachment/2026-09/Annexure_Faq_on_Pre-open_Session_in_Equity_CM_Segment_20260903181927.pdf), [closing auction timings](https://www.nseindia.com/static/products-services/closing-auction-session)
- Closing auction change on 7 December 2026: [Kotak Neo](https://www.kotakneo.com/news/regulations/nse-new-closing-auction-and-f-and-o-trading-rules-from-7-december/)
- AMFI: [market cap list, June 2026](https://portal.amfiindia.com/spages/AverageMarketCapitalization30Jun2026.xlsx)
- Stock counts: calculated from 25 NSE daily files up to 24 December 2026 and the current Nifty 500 list
