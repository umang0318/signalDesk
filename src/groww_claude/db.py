"""Database models and session handling (Postgres by default, any SQLAlchemy URL works)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import (
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


class Base(DeclarativeBase):
    pass


class Candle(Base):
    """One OHLCV bar. `ts` is the bar's start time in IST (naive). `source` keeps
    sample data apart from real Groww data."""

    __tablename__ = "candles"
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    interval: Mapped[str] = mapped_column(String(16), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float, default=0)


class FetchLog(Base):
    """Days already downloaded per symbol, so holidays and complete days aren't re-fetched."""

    __tablename__ = "fetch_log"
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    interval: Mapped[str] = mapped_column(String(16), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    complete: Mapped[bool] = mapped_column(default=False)


class Watchlist(Base):
    __tablename__ = "watchlists"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    items: Mapped[list[WatchlistItem]] = relationship(
        back_populates="watchlist", cascade="all, delete-orphan", order_by="WatchlistItem.id"
    )

    @property
    def symbols(self) -> list[str]:
        return [i.symbol for i in self.items]


class WatchlistItem(Base):
    __tablename__ = "watchlist_items"
    __table_args__ = (UniqueConstraint("watchlist_id", "symbol"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    watchlist_id: Mapped[int] = mapped_column(ForeignKey("watchlists.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(40))
    watchlist: Mapped[Watchlist] = relationship(back_populates="items")


class JournalTrade(Base):
    """A trade the user actually took, entered by hand."""

    __tablename__ = "journal_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date)
    symbol: Mapped[str] = mapped_column(String(40))
    side: Mapped[str] = mapped_column(String(4))  # BUY / SELL (the opening side)
    quantity: Mapped[int] = mapped_column(Integer)
    entry_price: Mapped[float] = mapped_column(Float)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    exit_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    strategy: Mapped[str | None] = mapped_column(String(60), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def pnl(self) -> float | None:
        if self.exit_price is None:
            return None
        sign = 1 if self.side == "BUY" else -1
        return round(sign * (self.exit_price - self.entry_price) * self.quantity, 2)


class JournalLeg(Base):
    """One executed buy or sell, entered by hand. Sells are matched to earlier buys
    (FIFO) to work out open positions and realised P&L."""

    __tablename__ = "journal_legs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date)
    trade_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    symbol: Mapped[str] = mapped_column(String(40))
    side: Mapped[str] = mapped_column(String(4))  # BUY / SELL
    quantity: Mapped[int] = mapped_column(Integer)
    price: Mapped[float] = mapped_column(Float)
    product: Mapped[str] = mapped_column(String(10), default="INTRADAY")  # INTRADAY/MTF/DELIVERY
    strategy: Mapped[str | None] = mapped_column(String(60), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class TradeDecision(Base):
    """Whether the user took the trade for a ticker's strategy signal (Taken / Not taken).
    One row per strategy + ticker + day + signal time; separate from the journal."""

    __tablename__ = "trade_decisions"
    __table_args__ = (UniqueConstraint("strategy", "symbol", "trade_date", "signal_time"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy: Mapped[str] = mapped_column(String(60))
    symbol: Mapped[str] = mapped_column(String(40))
    trade_date: Mapped[date] = mapped_column(Date)
    signal_time: Mapped[str] = mapped_column(String(5), default="")  # "" = no signal yet
    signal: Mapped[str | None] = mapped_column(String(5), nullable=True)  # BUY/SELL/SHORT
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    taken: Mapped[bool] = mapped_column()
    decided_at: Mapped[datetime] = mapped_column(DateTime)


class Alert(Base):
    """A strategy alert, kept permanently (never deleted). One row per buy (updated in
    place when its sell/exit arrives) or per short-sell call. `id` is a UUID that the UI
    never shows."""

    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("strategy", "source", "symbol", "trade_date", "kind", "open_time"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    strategy: Mapped[str] = mapped_column(String(60))
    source: Mapped[str] = mapped_column(String(16))  # groww / sample, kept apart
    symbol: Mapped[str] = mapped_column(String(40))
    trade_date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(5))  # LONG (buy, then exit) or SHORT (info)
    open_time: Mapped[str] = mapped_column(String(5))  # HH:MM of the buy / short call
    open_price: Mapped[float] = mapped_column(Float)
    quantity: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(8))  # open / closed / info
    exit_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    charges: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class NewsItem(Base):
    """One announcement or article tied to a ticker, kept permanently."""

    __tablename__ = "news_items"
    __table_args__ = (UniqueConstraint("source", "external_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16))
    external_id: Mapped[str] = mapped_column(String(80))
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    published_at: Mapped[datetime] = mapped_column(DateTime, index=True)  # IST, naive
    category: Mapped[str] = mapped_column(Text, default="")
    headline: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")


class ScannerState(Base):
    """Small JSON values the scanner remembers: universe, holidays, filters, news progress."""

    __tablename__ = "scanner_state"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class ScannerDaily(Base):
    """Official close and market cap (in crore) per ticker and day."""

    __tablename__ = "scanner_daily"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    close: Mapped[float] = mapped_column(Float)
    market_cap: Mapped[float] = mapped_column(Float)


class ScannerVolume(Base):
    """Latest volume reading per ticker and session."""

    __tablename__ = "scanner_volume"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), primary_key=True)  # candle source
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    as_of: Mapped[datetime] = mapped_column(DateTime)
    price: Mapped[float] = mapped_column(Float)
    previous_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float] = mapped_column(Float)
    average: Mapped[float | None] = mapped_column(Float, nullable=True)
    ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    sessions: Mapped[int] = mapped_column(Integer, default=0)
    final: Mapped[bool] = mapped_column(default=False)  # read after the close


class ScannerPick(Base):
    """A stock that made the main list, as it looked then. Never deleted."""

    __tablename__ = "scanner_picks"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    picked_at: Mapped[datetime] = mapped_column(DateTime)  # candle time it first qualified
    price: Mapped[float] = mapped_column(Float)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    ratio: Mapped[float] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    headline: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")


class PreopenSnapshot(Base):
    """A stock's pre-open result, saved daily because NSE only shows the latest session."""

    __tablename__ = "preopen_snapshots"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), primary_key=True)
    price: Mapped[float] = mapped_column(Float)
    previous_close: Mapped[float] = mapped_column(Float)  # adjusted for splits and bonuses
    quantity: Mapped[float] = mapped_column(Float)
    captured_at: Mapped[datetime] = mapped_column(DateTime)  # IST, naive


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite:///"):
        db_file = url.removeprefix("sqlite:///")
        if db_file and db_file != ":memory:":
            Path(db_file).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, future=True, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _sqlite_fk(dbapi_conn, _):  # enforce ON DELETE CASCADE
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        return engine
    return create_engine(url, pool_pre_ping=True, future=True)


def describe(url: str) -> str:
    """Human label for the sidebar, without credentials."""
    if url.startswith("sqlite"):
        return f"SQLite ({Path(url.removeprefix('sqlite:///')).name})"
    if url.startswith("postgresql"):
        return f"Postgres ({url.rsplit('/', 1)[-1]})"
    return url.split(":", 1)[0]


def init_db(engine: Engine) -> sessionmaker:
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)
