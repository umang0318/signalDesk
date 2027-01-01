"""The `intraday-scan` command. Prints to the terminal and saves CSV files."""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

from ..broker import BrokerError, RateLimiter, ReadOnlyGroww
from ..config import PROJECT_ROOT, Credentials, CredentialsError, load_settings
from ..logging_setup import configure_logging
from ..marketdata import CandleSource, now_ist
from ..scanner.calendar import TradingCalendar
from ..scanner.config import ScannerConfig
from ..scanner.nse import NseError
from ..services import DatabaseUnavailable, Services
from .base import Scan, ScanContext, ScanReport, StaleData, load_scans
from .config import ScanConfig
from .daily import DailyStore
from .filters import FAIL, MISSING, RULES
from .nse_files import NseFiles
from .output import as_text, save_report, save_shortlist
from .prepare import Prepared, calendar_for, prepare, upcoming_session
from .radar import SETTLE
from .runner import Runner
from .saved import SCAN_FOLDER, RunnerStatus

NSE_FOLDER = PROJECT_ROOT / "data" / "nse"
LTP_BATCH = 50  # most symbols Groww allows in one live price request
SESSION_HELP = "session as YYYY-MM-DD (default: today, else the last session)"
LOG_FILE = PROJECT_ROOT / "logs" / "intraday-scan.log"  # the web app rotates its own file


def env_credentials() -> Credentials:
    """Groww keys from environment variables (or .env) only, never the `keys` file."""
    load_dotenv(PROJECT_ROOT / ".env")
    key, secret = os.getenv("GROWW_API_KEY"), os.getenv("GROWW_API_SECRET")
    if not (key and secret):
        raise CredentialsError("Set GROWW_API_KEY and GROWW_API_SECRET, for example in .env")
    return Credentials(api_key=key, api_secret=secret)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="intraday-scan", description="Intraday scanners. They only find and alert."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser("prepare", help="download daily data and apply the common filters")
    cmd.add_argument(
        "--date", type=date.fromisoformat, help="session as YYYY-MM-DD (default: the next one)"
    )
    scans = load_scans()
    for name, scan in scans.items():
        scan_cmd = commands.add_parser(name, help=scan.help)
        scan_cmd.add_argument("--date", type=date.fromisoformat, help=SESSION_HELP)
    commands.add_parser(
        "run", help="run every scan at its own time, each trading day, until stopped with Ctrl-C"
    )
    pick = commands.add_parser("shortlist", help="save the 1 to 3 names you chose for the day")
    pick.add_argument("symbols", nargs="+", metavar="SYMBOL")
    pick.add_argument("--date", type=date.fromisoformat, help=SESSION_HELP)
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        cfg = ScanConfig.from_dict(settings.intraday_scan)
        configure_logging(replace(settings.logging, console=False, file=LOG_FILE))
        if args.command == "prepare":
            run_prepare(args.date, cfg)
        elif args.command == "shortlist":
            run_shortlist(args.symbols, args.date)
        elif args.command == "run":
            run_all(list(scans.values()), cfg, ScannerConfig.from_dict(settings.scanner))
        else:
            run_scan(
                scans[args.command](), args.date, cfg, ScannerConfig.from_dict(settings.scanner)
            )
    except KeyboardInterrupt:
        print("\nStopped")
    except (
        NseError,
        BrokerError,
        StaleData,
        CredentialsError,
        DatabaseUnavailable,
        ValueError,
    ) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    return 0


def run_prepare(day: date | None, cfg: ScanConfig) -> None:
    files = NseFiles(NSE_FOLDER)
    now = now_ist()
    cal = calendar_for(files, day or now.date())
    session = day or upcoming_session(now, cal)
    if session > upcoming_session(now, cal):
        raise ValueError(f"{session:%d %b %Y} is too far ahead: its data doesn't exist yet")
    services = Services(ReadOnlyGroww(env_credentials))  # logs in only if Groww is needed
    result = prepare(session, cal, files, DailyStore(services.Session), cfg)
    print(report(result))
    print(f"\nSaved {save_csv(result, SCAN_FOLDER)}")


def _session(day: date | None, cal: TradingCalendar) -> date:
    """The given session, else today, else the last one that opened."""
    today = now_ist().date()
    session = day or (today if cal.is_trading_day(today) else cal.previous(today))
    if not cal.is_trading_day(session):
        raise ValueError(f"{session:%d %b %Y} isn't a trading day")
    return session


class PacedSource:
    """A candle source that keeps to the scanners' share of Groww's request limit."""

    def __init__(self, source: CandleSource, per_minute: float) -> None:
        self.name, self.max_days_per_request = source.name, source.max_days_per_request
        self._source, self._limiter = source, RateLimiter(3, per_minute)

    def fetch(self, symbol: str, start: datetime, end: datetime):
        self._limiter.acquire()
        return self._source.fetch(symbol, start, end)


def make_context(
    session: date, cal: TradingCalendar, cfg: ScanConfig, news_cfg: ScannerConfig
) -> ScanContext:
    services = Services(ReadOnlyGroww(env_credentials))  # logs in only if Groww is needed
    candles = services.store("groww")
    candles.source = PacedSource(candles.source, cfg.candle_requests_per_minute)
    candles.clock = lambda: now_ist() - SETTLE  # never store a candle Groww is still finishing

    def prices(symbols: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        for i in range(0, len(symbols), LTP_BATCH):
            batch = services.broker.ltp(f"NSE_{s}" for s in symbols[i : i + LTP_BATCH])
            out |= {k.removeprefix("NSE_"): float(v) for k, v in batch.items() if v}
        return out

    return ScanContext(
        session,
        cal,
        NseFiles(NSE_FOLDER),
        services.Session,
        cfg,
        news_cfg,
        now_ist,
        candles,
        prices if session == now_ist().date() else None,
    )


def publish(scan: Scan, result: ScanReport, top: int) -> None:
    print(as_text(result, top))
    path = save_report(result, SCAN_FOLDER, keep_rounds=scan.every is not None)
    print(f"\nSaved {path}\n", flush=True)


def run_all(scans: list[type[Scan]], cfg: ScanConfig, news_cfg: ScannerConfig) -> None:
    status = RunnerStatus(SCAN_FOLDER)

    def say(text: str) -> None:
        now = now_ist()
        print(f"[{now:%d %b %H:%M}] {text}", flush=True)
        status.note(now, text)

    runner = Runner(
        scans,
        calendar=lambda day: calendar_for(NseFiles(NSE_FOLDER), day),
        context=lambda day, cal: make_context(day, cal, cfg, news_cfg),
        publish=lambda scan, result: publish(scan, result, cfg.top),
        clock=now_ist,
        say=say,
    )
    times = ", ".join(
        f"{s.name} from {s.first_run:%H:%M}"
        for s in sorted(runner.scans, key=lambda s: s.first_run)
    )
    with status:
        say(f"Running {times} on trading days. Stop with Ctrl-C")
        runner.run()


def run_scan(scan: Scan, day: date | None, cfg: ScanConfig, news_cfg: ScannerConfig) -> None:
    cal = calendar_for(NseFiles(NSE_FOLDER), day or now_ist().date())
    publish(scan, scan.run(make_context(_session(day, cal), cal, cfg, news_cfg)), cfg.top)


def run_shortlist(symbols: list[str], day: date | None) -> None:
    names = list(dict.fromkeys(s.upper() for s in symbols))
    if len(names) > 3:
        raise ValueError("Choose at most 3 names")
    cal = calendar_for(NseFiles(NSE_FOLDER), day or now_ist().date())
    path = save_shortlist(names, _session(day, cal), SCAN_FOLDER, now_ist())
    print(f"Shortlisted {', '.join(names)}\nSaved {path}")


def report(p: Prepared) -> str:
    statuses = Counter(s.verdict.status for s in p.stocks)
    out = [
        f"Session {p.session:%a %d %b %Y}, using data up to {p.data_day:%a %d %b %Y}",
        f"{p.files_downloaded} files downloaded, {p.candles_added} daily candles added",
        "",
        f"{'Filter':<16}{'Pass':>6}{'Fail':>6}{'No data':>9}",
    ]
    for rule, label in RULES.items():
        n = Counter(s.verdict.rules[rule] for s in p.stocks)
        out.append(f"{label:<16}{n[True]:>6}{n[False]:>6}{n[None]:>9}")
    out += [
        "",
        f"{len(p.stocks)} stocks: {len(p.passing)} pass, {statuses[FAIL]} fail, "
        f"{statuses[MISSING]} can't be judged",
    ]
    if missing := [s for s in p.stocks if s.verdict.status == MISSING]:
        out += ["", "Can't be judged:"] + [_line(s) for s in missing]
    if flagged := [s for s in p.passing if s.flags]:
        out += ["", "Passing, with flags:"] + [_line(s) for s in flagged]
    sizes = Counter(s.size or "size not available" for s in p.passing)
    out += ["", "Passing by size: " + ", ".join(f"{n} {size}" for size, n in sizes.most_common())]
    source = f"AMFI list to {p.size_list:%d %b %Y}" if p.size_list else "no AMFI list in force"
    return "\n".join([*out, f"({source}; today's Nifty 500 members; free float not available)"])


def _line(s) -> str:
    return f"  {s.symbol:<12}{'; '.join(s.flags)}"


def save_csv(p: Prepared, folder: Path) -> Path:
    path = folder / p.session.isoformat() / "stocks.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = [
        "symbol",
        "name",
        "sector",
        "size",
        "series",
        "band_pct",
        "previous_close",
        "avg_volume",
        "atr",
        "atr_pct",
        "market_cap",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        out.writerow([*columns, "status", "failed", "flags"])
        for s in p.stocks:
            values = [getattr(s, c) for c in columns]
            failed = [RULES[r] for r, ok in s.verdict.rules.items() if ok is False]
            out.writerow(
                [round(v, 2) if isinstance(v, float) else v for v in values]
                + [s.verdict.status, "; ".join(failed), "; ".join(s.flags)]
            )
    return path
