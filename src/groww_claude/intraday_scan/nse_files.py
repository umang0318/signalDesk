"""NSE's dated daily files, kept on disk once downloaded, plus AMFI's size list.

Extends the /scanner page's NseClient, so holidays, market caps and announcements come
from the same code. A missing file or an unexpected format raises NseError.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from xml.etree import ElementTree

import requests

from ..scanner.nse import FILES, MAX_MEMBER_BYTES, NotPublished, NseClient, NseError

AMFI = "https://portal.amfiindia.com/spages/AverageMarketCapitalization{}.xlsx"
TRADE_TO_TRADE = ("BE", "BZ", "BT")
SHARES = ("EQ", *TRADE_TO_TRADE, "RR", "IV")  # RR/IV: REITs and InvITs
NOT_LISTED = "100"  # NSE's code for "not under this measure"


@dataclass(frozen=True)
class DayBar:
    series: str
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Member:
    name: str
    sector: str
    isin: str


@dataclass(frozen=True)
class PreopenQuote:
    price: float
    base_price: float  # previous close, adjusted for a split or bonus effective that day
    quantity: float


@dataclass(frozen=True)
class IndexQuote:
    open: float
    close: float  # latest value
    previous_close: float


@dataclass(frozen=True)
class StoredFile:
    """The two parts of a requests.Response that the NSE readers use."""

    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")


class NseFiles(NseClient):
    def __init__(self, folder: Path, session: requests.Session | None = None) -> None:
        super().__init__(session)
        self.folder = folder
        self.downloads = 0

    def _get(self, url: str, **params: str):
        """Files with a date in their name never change, so each is downloaded once."""
        name = url.rsplit("/", 1)[-1]
        if params or not (url.startswith(FILES) or "amfiindia" in url) or not _dated(name):
            return super()._get(url, **params)
        path = self.folder / name
        if path.exists():
            return StoredFile(path.read_bytes())
        body = super()._get(url).content
        self.downloads += 1
        if name.endswith((".zip", ".xlsx")):
            if not body.startswith(b"PK"):
                raise NseError(f"{name} isn't the expected kind of file")
        elif body.lstrip()[:1] in (b"", b"<"):
            raise NseError(f"{name} isn't the expected kind of file")
        self.folder.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(path.suffix + ".part")
        part.write_bytes(body)
        part.replace(path)  # never leaves half a file behind
        return StoredFile(body)

    def _rows(self, url: str) -> list[dict[str, str]]:
        text = self._get(url).text.lstrip("\ufeff")
        return [
            {k.strip(): (v or "").strip() for k, v in row.items() if isinstance(k, str)}
            for row in csv.DictReader(io.StringIO(text))
        ]

    def universe(self) -> dict[str, Member]:
        """Today's Nifty 500. NSE has no dated list, so past dates get this one too."""
        out = {
            r["Symbol"]: Member(r["Company Name"], r["Industry"], r["ISIN Code"])
            for r in self._rows(FILES + "/content/indices/ind_nifty500list.csv")
            if r.get("Symbol") and r.get("Industry")
        }
        if len(out) < 450:
            raise NseError("NSE's Nifty 500 list looks incomplete")
        return out

    def prices(self, day: date) -> dict[str, DayBar]:
        """Official prices and volume. Not adjusted for splits or bonuses."""
        rows = self._rows(f"{FILES}/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv")
        out: dict[str, DayBar] = {}
        for r in rows:
            if r.get("SERIES") not in SHARES:
                continue
            try:
                if datetime.strptime(r["DATE1"], "%d-%b-%Y").date() != day:
                    raise NseError(f"NSE's price file for {day:%d %b %Y} holds another day")
                bar = DayBar(
                    r["SERIES"],
                    *(float(r[f"{k}_PRICE"]) for k in ("OPEN", "HIGH", "LOW", "CLOSE")),
                    float(r["TTL_TRD_QNTY"]),
                )
            except (KeyError, ValueError):
                continue
            if r["SYMBOL"] not in out or bar.volume > out[r["SYMBOL"]].volume:
                out[r["SYMBOL"]] = bar
        if len(out) < 500:
            raise NseError(f"NSE's price file for {day:%d %b %Y} looks incomplete")
        return out

    def bands(self, day: date) -> dict[str, tuple[str, float | None]]:
        """{ticker: (series, daily price band in %)}; None = no fixed band."""
        out = {}
        for r in self._rows(f"{FILES}/content/equities/sec_list_{day:%d%m%Y}.csv"):
            if r.get("Series") in SHARES:
                band = r.get("Band", "")
                out[r["Symbol"]] = (r["Series"], float(band) if _number(band) else None)
        if len(out) < 500:
            raise NseError(f"NSE's price-band file for {day:%d %b %Y} looks incomplete")
        return out

    def surveillance(self, day: date) -> dict[str, tuple[str, ...]]:
        """{ticker: flags such as "ASM long-term stage 2"}. Applies to the next session."""
        rows = self._rows(f"{FILES}/content/cm/REG1_IND{day:%d%m%y}.csv")
        columns = {
            "GSM": "GSM",
            "Long_Term_Additional": "ASM long-term",
            "Short_Term_Additional": "ASM short-term",
        }
        names = {
            label: next((c for c in (rows[0] if rows else {}) if c.startswith(start)), None)
            for start, label in columns.items()
        }
        if len(rows) < 500 or None in names.values():
            raise NseError(f"NSE's surveillance file for {day:%d %b %Y} has an unexpected format")
        return {
            r["Symbol"]: tuple(
                f"{label} stage {r[col]}"
                for label, col in names.items()
                if r[col] not in ("", NOT_LISTED)
            )
            for r in rows
            if r.get("Series") in SHARES
        }

    def preopen(self) -> tuple[datetime, dict[str, PreopenQuote]]:
        """(time of the data, {ticker: pre-open result}) for the latest session only."""
        data = self._json("/api/market-data-pre-open", key="ALL")
        out = {}
        try:
            as_of = datetime.strptime(data["timestamp"], "%d-%b-%Y %H:%M:%S")
            for item in data["data"]:
                m = item["metadata"]
                if m["series"] not in SHARES or not (m["iep"] and m["finalQuantity"]):
                    continue  # no trade in the pre-open session
                price = float(m["iep"])
                # NSE's own previousClose ignores that day's split or bonus; the change doesn't.
                base = round(price - float(m["change"]), 2)
                if base > 0:
                    out[m["symbol"]] = PreopenQuote(price, base, float(m["finalQuantity"]))
        except (KeyError, TypeError, ValueError):
            raise NseError("NSE's pre-open data has an unexpected format") from None
        return as_of, out

    def index_quotes(self) -> tuple[datetime, dict[str, IndexQuote]]:
        """(time of the data, {index name in capitals: latest values})"""
        data = self._json("/api/allIndices")
        try:
            as_of = datetime.strptime(data["timestamp"], "%d-%b-%Y %H:%M")
            return as_of, {
                r["index"].upper(): IndexQuote(
                    float(r["open"] or 0), float(r["last"] or 0), float(r["previousClose"] or 0)
                )
                for r in data["data"]
            }
        except (KeyError, TypeError, ValueError, AttributeError):
            raise NseError("NSE's index data has an unexpected format") from None

    def index_day(self, day: date) -> dict[str, IndexQuote]:
        """Official index values of a past day. `previous_close` is worked out from them."""
        out = {}
        for r in self._rows(f"{FILES}/content/indices/ind_close_all_{day:%d%m%Y}.csv"):
            try:
                close = float(r["Closing Index Value"])
                quote = IndexQuote(
                    float(r["Open Index Value"]), close, close - float(r["Points Change"])
                )
            except (KeyError, ValueError):
                continue  # some indices have no open
            out[r["Index Name"].upper()] = quote
        if len(out) < 20:
            raise NseError(f"NSE's index file for {day:%d %b %Y} looks incomplete")
        return out

    def holidays_in(self, years: Iterable[int]) -> list[date]:
        out: list[date] = []
        for year in sorted(set(years)):
            data = self._json("/api/holiday-master", type="trading", year=str(year))
            try:
                days = [datetime.strptime(h["tradingDate"], "%d-%b-%Y").date() for h in data["CM"]]
            except (KeyError, TypeError, ValueError):
                raise NseError("NSE's holiday list has an unexpected format") from None
            days = [d for d in days if d.year == year]
            if not days:
                raise NseError(f"NSE hasn't published its {year} holidays")
            out += days
        return out

    def corporate_actions(self, start: date, end: date) -> list[dict]:
        data = self._json(
            "/api/corporates-corporateActions",
            index="equities",
            from_date=f"{start:%d-%m-%Y}",
            to_date=f"{end:%d-%m-%Y}",
        )
        if not isinstance(data, list):
            raise NseError("NSE's corporate actions have an unexpected format")
        return data

    def sizes(self, session: date) -> tuple[date, dict[str, str]] | None:
        """(period end, {ticker and ISIN: Large/Mid/Small Cap}) from the AMFI list in force
        on `session`, or None. A half-year's list applies from a month after it ends."""
        for end in _half_years(session):
            try:
                content = self._get(AMFI.format(f"{end:%d%b%Y}")).content
            except NotPublished:
                continue
            return end, _read_amfi(content)
        return None


def _dated(name: str) -> bool:
    return re.search(r"\d{6}|\d{2}[A-Z][a-z]{2}\d{4}", name) is not None


def _number(text: str) -> bool:
    return re.fullmatch(r"\d+(\.\d+)?", text) is not None


def _half_years(session: date) -> list[date]:
    """The newest two lists that could be in force, newest first."""
    y = session.year
    in_force = [
        (date(y, 8, 1), date(y, 6, 30)),
        (date(y, 2, 1), date(y - 1, 12, 31)),
        (date(y - 1, 8, 1), date(y - 1, 6, 30)),
    ]
    return [end for start, end in in_force if start <= session][:2]


def _read_amfi(content: bytes) -> dict[str, str]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            parts = []
            for name in ("xl/sharedStrings.xml", "xl/worksheets/sheet1.xml"):
                if z.getinfo(name).file_size > MAX_MEMBER_BYTES:
                    raise NseError("AMFI's list is unexpectedly large")
                parts.append(ElementTree.fromstring(z.read(name)))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
        raise NseError("AMFI's list has an unexpected format") from None
    strings = ["".join(t.text or "" for t in si.iter(ns + "t")) for si in parts[0]]
    out: dict[str, str] = {}
    header: dict[str, str] = {}  # column letter -> heading
    for row in parts[1].iter(ns + "row"):
        cells = {}
        for c in row.iter(ns + "c"):
            v = c.find(ns + "v")
            if v is not None and v.text:
                text = strings[int(v.text)] if c.get("t") == "s" else v.text
                cells[re.sub(r"\d", "", c.get("r", ""))] = text.strip()
        if "ISIN" in cells.values():
            header = cells
        elif header:
            named = {header[k]: v for k, v in cells.items() if k in header}
            size = next((v for k, v in named.items() if k.startswith("Categorization")), "")
            if size.endswith("Cap"):
                for key in (named.get("NSE Symbol"), named.get("ISIN")):
                    if key and key != "-":
                        out[key] = size
    if len(out) < 500:
        raise NseError("AMFI's list has an unexpected format")
    return out
