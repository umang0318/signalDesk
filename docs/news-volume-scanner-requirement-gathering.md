# News + volume scanner: requirement gathering

**Goal (Umang, 2026-12-23):** "shortlist stocks with fresh news and unusually high volume."

**Status:** design agreed; first version built 2026-12-23 (`/scanner`, see README).

## Questions and answers

| # | Question | Suggestion | Umang's answer | Agreed requirement |
|---|---|---|---|---|
| 1 | When will you use it: during market hours, or after close to plan the next day? | Market hours, with an after-close view too | "during market hours, with an after-close view too" | Works live in market hours and has an after-close view |
| 2 | Which stocks: watchlist, Nifty 500, or all of NSE? | Nifty 500, because very small stocks give many false volume spikes | "Nifty 500" | Nifty 500 |
| 3 | What is unusually high volume? | At least 2 times the stock's 20-day average for the same time of day | "suggestion accepted" | Volume so far today ≥ 2 × the 20-day average up to the same time of day |
| 4 | What is fresh news? | Anything since the previous market close, so overnight news counts | "suggestion accepted" | Published since the previous market close (15:30 IST on the last trading day) |
| 5 | Which news: exchange announcements, news sites, or both? | Start with announcements (timestamped and tied to a stock), then add news sites | "suggestion accepted" | NSE announcements first; news sites added later |
| 6 | Must a stock have both? | Yes for the main list, with volume-only stocks shown separately | "suggestion accepted" | Main list needs both; separate volume-only list |
| 7 | Any filters, such as minimum price, minimum traded value, or only stocks that are up? | A minimum traded value, and show the direction | "stockes with market cap greater that 30k crores and are up. Adjustbale filter with option to seeing failing ticker as well" | Market cap above ₹30,000 crore **and** price up. Filters are adjustable, with an option to also show tickers that fail them. Replaces the suggested traded-value filter |
| 8 | Do you want the optional LLM step (label news good, bad or routine)? | Leave it out of the first version | "suggestion accepted" | No LLM in the first version |
| 9 | Should routine filings count as news? | Ignore them (fund NAVs, trading window notices). Count orders, results, acquisitions and press releases | "suggestion accepted" | Routine filings ignored |
| 10 | Scan only on click, or refresh by itself with a desktop notification? | Auto-refresh with notifications for use in market hours | "suggestion accepted" | Auto-refresh with desktop notifications |

## Design questions and answers

| # | Question | Suggestion | Umang's answer |
|---|---|---|---|
| 1 | Normal application, no agent? | Yes | "suggestion accepted" |
| 2 | Does "up" mean above yesterday's close or today's open? | Yesterday's close | "suggestion accepted" |
| 3 | Can SignalDesk stay running in the evening? | Yes, with a warning if there is a gap | "no, but when it restarted it reconciles the news and preps for next day" |
| 4 | How often should one stock notify? | Once a day, and again only on new news | "suggestion accepted" |
| 5 | Save each day's shortlist? | Yes | "suggestion accepted" |

## Additions after the first version (2026-12-23)

- "in scanner add seprate tab for unusual volume trading for a stock": the *Unusual volume* tab, with or without news.
- "add suggested functionality independently": the *Stock lookup* tab, one stock's volume against its usual level.
- "also add functionality to look for specific watch list only": *Stocks to scan* limits the scan to one watchlist.

## Standing rules that apply

- Read-only on the Groww account: the scanner only alerts and never places orders.
- Modular design: its own module and page, with news sources that can be added later.
