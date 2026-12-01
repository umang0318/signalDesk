"""Strategy-agnostic intraday backtester, optionally net of trading charges.

Long trades: enter at the close of a BUY candle; exit at the next SELL candle's close
or at the square-off candle, whichever comes first.

Short trades (only when `allow_short`): a SELL with no long open is a short-sell call.
Enter short at that candle's close; cover at the next BUY candle (which then also opens
a long, since a BUY is a buy call) or at square-off. A SELL that closes a long never
opens a short; that matches the live page, where it is an exit call.

One open position per ticker at a time, flat at the end of every day; each trade is
sized with the strategy's `size()`, unless the strategy gives a `quantity` on the BUY
bar. A SELL bar's `exit_price` / `exit_reason` (e.g. a stop or target hit inside the
candle) replace the close and "sell signal" when present. A strategy's
`daily_loss_cap()` is applied across all tickers (see portfolio.py).
"""

from __future__ import annotations

import logging
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta

import pandas as pd

from . import trace
from .charges import ChargeRates, round_trip
from .marketdata import CandleStore
from .portfolio import cap_daily_loss_trades
from .strategies import BUY, SELL, Strategy

log = logging.getLogger(__name__)


@dataclass
class Trade:
    symbol: str
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    quantity: int
    exit_reason: str
    side: str = "LONG"  # LONG or SHORT
    charge_breakdown: dict = field(default_factory=dict)

    @property
    def direction(self) -> int:
        return 1 if self.side == "LONG" else -1

    @property
    def gross_pnl(self) -> float:
        return round((self.exit_price - self.entry_price) * self.quantity * self.direction, 2)

    @property
    def charges(self) -> float:
        return round(self.charge_breakdown.get("total", 0.0), 2)

    @property
    def pnl(self) -> float:
        """P&L after charges (equals gross when charges are off)."""
        return round(self.gross_pnl - self.charges, 2)

    @property
    def return_pct(self) -> float:
        return round((self.exit_price / self.entry_price - 1) * 100 * self.direction, 3)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["entry_time"] = self.entry_time.isoformat(sep=" ", timespec="minutes")
        d["exit_time"] = self.exit_time.isoformat(sep=" ", timespec="minutes")
        d["gross_pnl"] = self.gross_pnl
        d["charges"] = self.charges
        d["pnl"] = self.pnl
        d["return_pct"] = self.return_pct
        return d


def simulate(
    symbol: str, df: pd.DataFrame, strategy: Strategy, start: date, allow_short: bool = False
) -> list[Trade]:
    """Walk computed bars (output of strategy.compute) and produce trades from `start` on."""
    sq = strategy.square_off()
    trades: list[Trade] = []
    df = df[df.index >= pd.Timestamp(start)]
    has_qty = "quantity" in df.columns
    has_exit = "exit_price" in df.columns
    has_reason = "exit_reason" in df.columns
    for _, day in df.groupby(df.index.date):
        # (side, entry time, entry price, qty) or None when flat
        pos: tuple[str, datetime, float, int] | None = None

        def close(pos, ts, price: float, reason: str) -> None:
            side, et, ep, qty = pos
            trades.append(Trade(symbol, et, ep, ts.to_pydatetime(), price, qty, reason, side))

        def open_(side: str, ts, price: float, row=None):
            qty = strategy.size(price)
            if row is not None and has_qty and row["quantity"] == row["quantity"]:
                qty = int(row["quantity"])
            return (side, ts.to_pydatetime(), price, qty) if qty > 0 else None

        for ts, row in day.iterrows():
            t, sig, price = ts.time(), row["signal"], float(row["close"])
            exit_px = row["exit_price"] if has_exit else float("nan")
            if pos is not None and pos[0] == "LONG" and sig == SELL and exit_px == exit_px:
                # The strategy priced its own exit (stop/target/square-off).
                reason = (row["exit_reason"] if has_reason else "") or "sell signal"
                close(pos, ts, float(exit_px), reason)
                pos = None
                continue
            if pos is not None and t >= sq:
                close(pos, ts, price, "square-off")
                pos = None
                continue
            if pos is None:
                if t >= sq:
                    continue
                if sig == BUY:
                    pos = open_("LONG", ts, price, row)
                elif sig == SELL and allow_short:
                    pos = open_("SHORT", ts, price)
            elif pos[0] == "LONG" and sig == SELL:
                close(pos, ts, price, "sell signal")
                pos = None
            elif pos[0] == "SHORT" and sig == BUY:
                close(pos, ts, price, "buy signal (cover)")
                pos = open_("LONG", ts, price, row)
        if pos is not None:  # day ended early (missing bars): close at last bar
            close(pos, day.index[-1], float(day["close"].iloc[-1]), "end of data")
    return trades


def summarize(trades: list[Trade]) -> dict:
    trades = sorted(trades, key=lambda t: t.exit_time)
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    equity, peak, max_dd, curve = 0.0, 0.0, 0.0, []
    for t in trades:
        equity += t.pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        curve.append(
            {"time": t.exit_time.isoformat(sep=" ", timespec="minutes"), "equity": round(equity, 2)}
        )
    gross_loss = -sum(losses)
    breakdown: dict[str, float] = {}
    for t in trades:
        for k, v in t.charge_breakdown.items():
            breakdown[k] = breakdown.get(k, 0.0) + v
    by_side = {
        side.lower(): {
            "trades": len(ts),
            "win_rate": round(100 * sum(t.pnl > 0 for t in ts) / len(ts), 1) if ts else 0.0,
            "gross_pnl": round(sum(t.gross_pnl for t in ts), 2),
            "charges": round(sum(t.charges for t in ts), 2),
            "net_pnl": round(sum(t.pnl for t in ts), 2),
        }
        for side in ("LONG", "SHORT")
        for ts in [[t for t in trades if t.side == side]]
    }
    return {
        "by_side": by_side,
        "gross_pnl": round(sum(t.gross_pnl for t in trades), 2),
        "charges": round(sum(t.charges for t in trades), 2),
        "charge_breakdown": {k: round(v, 2) for k, v in breakdown.items()},
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(100 * len(wins) / len(trades), 1) if trades else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "avg_pnl": round(sum(pnls) / len(trades), 2) if trades else 0.0,
        "best": max(pnls, default=0.0),
        "worst": min(pnls, default=0.0),
        "profit_factor": round(sum(wins) / gross_loss, 2) if gross_loss else None,
        "max_drawdown": round(max_dd, 2),
        "equity_curve": curve,
    }


def apply_charges(trades: list[Trade], rates: ChargeRates) -> None:
    for t in trades:
        buy, sell = (
            (t.entry_price, t.exit_price) if t.side == "LONG" else (t.exit_price, t.entry_price)
        )
        t.charge_breakdown = round_trip(rates, t.symbol, t.quantity, buy, sell)


def load_references(
    store: CandleStore, strategy: Strategy, start: date, end: date, errors: dict
) -> None:
    """Load the strategy's reference symbols (e.g. an index) and hand them over.
    Failures are reported per symbol; the strategy decides what missing data means."""
    frames = {}
    for ref in strategy.reference_symbols():
        try:
            with trace.span("references.load", _sym=ref):
                frames[ref] = store.frame(ref, start, end)
        except Exception as exc:  # noqa: BLE001 - shown per ticker in the UI
            errors[ref] = f"Reference data unavailable: {exc}"
            continue
        if frames[ref].empty:
            errors[ref] = "Reference data unavailable: no candles"
    strategy.use_references(frames)


def _backtest_symbol(store, strategy, sym, warm_start, start, end, allow_short):
    """One ticker's trades, or None when it has no bars. Errors propagate."""
    bars = store.frame(sym, warm_start, end)
    if bars.empty:
        return None
    with trace.span("strategy.compute", _slug=strategy.slug, bars=len(bars)):
        df = strategy.compute(bars)
    with trace.span("backtest.simulate") as sp:
        trades = simulate(sym, df, strategy, start, allow_short)
        sp["trades"] = len(trades)
    return trades


def run_backtest(
    store: CandleStore,
    strategy: Strategy,
    symbols: list[str],
    start: date,
    end: date,
    rates: ChargeRates | None = None,
    allow_short: bool = False,
) -> dict:
    """`rates=None` means a gross backtest with no charges."""
    started = _time.monotonic()
    log.info(
        "Backtest %s: %d tickers, %s to %s, charges=%s, shorts=%s, settings=%s",
        strategy.slug,
        len(symbols),
        start,
        end,
        rates is not None,
        allow_short,
        strategy.settings,
    )
    warm_start = start - timedelta(days=strategy.lookback_days() * 7 // 5 + 4)
    per_symbol, all_trades, errors = [], [], {}
    load_references(store, strategy, warm_start, end, errors)
    for sym in symbols:
        with trace.span("backtest.symbol", _sym=sym) as sp:
            try:
                trades = _backtest_symbol(store, strategy, sym, warm_start, start, end, allow_short)
            except Exception as exc:  # noqa: BLE001 - shown per ticker in the UI
                errors[sym] = str(exc)
                sp["result"] = "error"
                continue
            sp["trades"] = len(trades) if trades is not None else None
        if trades is None:
            errors[sym] = "No candles returned for this period"
            continue
        if rates is not None:
            apply_charges(trades, rates)
        all_trades.extend(trades)
    all_trades, blocked = cap_daily_loss_trades(all_trades, strategy.daily_loss_cap())
    for sym in symbols:
        if sym in errors:
            continue
        s = summarize([t for t in all_trades if t.symbol == sym])
        s.pop("equity_curve")
        s.pop("charge_breakdown")
        s.pop("by_side")
        per_symbol.append({"symbol": sym, **s})
    summary = summarize(all_trades)
    summary["blocked_by_daily_cap"] = len(blocked)
    for sym, err in errors.items():
        log.warning("Backtest %s: %s skipped: %s", strategy.slug, sym, err)
    log.info(
        "Backtest %s done: %d trades, net %.2f, charges %.2f, %.1fs",
        strategy.slug,
        summary["trades"],
        summary["net_pnl"],
        summary["charges"],
        _time.monotonic() - started,
    )
    return {
        "summary": summary,
        "per_symbol": per_symbol,
        "trades": [t.as_dict() for t in sorted(all_trades, key=lambda t: t.entry_time)],
        "errors": errors,
        "charges_applied": rates is not None,
        "shorts_included": allow_short,
        "charge_rates": rates.as_dict() if rates else None,
    }
