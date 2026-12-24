"""NSE's public data: Nifty 500 list, daily market caps and closes, holidays, announcements.

Plain HTTP GETs of files and the JSON search behind NSE's own announcements page. The
search takes a date range, which is what lets a restart catch up on missed news. It isn't
a documented API, so every failure becomes an NseError the scanner reports and retries.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import zipfile
from datetime import date, datetime

import requests

log = logging.getLogger(__name__)

SITE = "https://www.nseindia.com"
FILES = "https://nsearchives.nseindia.com"
TIMEOUT = 30
MAX_MEMBER_BYTES = 20_000_000
CRORE = 1e7


class NseError(RuntimeError):
    pass


class NotPublished(NseError):
    """The file for that day doesn't exist (holiday, or not out yet)."""


class NseClient:
    def __init__(self, session: requests.Session | None = None) -> None:
        self.http = session or requests.Session()
        self.http.headers["User-Agent"] = "SignalDesk/1.0"

    def _get(self, url: str, **params: str) -> requests.Response:
        try:
            resp = self.http.get(url, params=params or None, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise NseError(f"Couldn't reach NSE ({type(exc).__name__})") from None
        if resp.status_code == 404:
            raise NotPublished("NSE hasn't published that file")
        if resp.status_code != 200:
            raise NseError(f"NSE answered HTTP {resp.status_code}")
        return resp

    def _json(self, path: str, **params: str):
        try:
            return json.loads(self._get(SITE + path, **params).text, strict=False)
        except ValueError:
            raise NseError("NSE sent something other than the expected data") from None

    def nifty500(self) -> dict[str, str]:
        """{ticker: company name}"""
        text = self._get(FILES + "/content/indices/ind_nifty500list.csv").text
        rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        out = {
            r["Symbol"].strip(): r["Company Name"].strip()
            for r in rows
            if (r.get("Symbol") or "").strip() and r.get("Company Name")
        }
        if len(out) < 100:
            raise NseError("NSE's Nifty 500 list looks incomplete")
        return out

    def daily(self, day: date) -> dict[str, tuple[float, float]]:
        """{ticker: (close, market cap in crore)} from the day's market-cap file."""
        url = f"{FILES}/archives/equities/bhavcopy/pr/PR{day:%d%m%y}.zip"
        try:
            with zipfile.ZipFile(io.BytesIO(self._get(url).content)) as z:
                info = next(i for i in z.infolist() if i.filename.lower().startswith("mcap"))
                if info.file_size > MAX_MEMBER_BYTES:
                    raise NseError("NSE's market-cap file is unexpectedly large")
                text = z.read(info).decode("utf-8", "replace")
        except (zipfile.BadZipFile, StopIteration):
            raise NotPublished("NSE's market-cap file isn't available yet") from None
        out = {}
        for raw in csv.DictReader(io.StringIO(text)):
            row = {k.strip(): (v or "").strip() for k, v in raw.items() if isinstance(k, str)}
            if row.get("Series") not in ("EQ", "BE", "BZ", "RR", "IV"):  # incl. REITs, InvITs
                continue
            try:
                close = float(row["Close Price/Paid up value(Rs.)"])
                out[row["Symbol"]] = (close, float(row["Market Cap(Rs.)"]) / CRORE)
            except (KeyError, ValueError):
                continue
        if not out:
            raise NseError("NSE's market-cap file had no usable rows")
        return out

    def holidays(self) -> list[date]:
        data = self._json("/api/holiday-master", type="trading")
        try:
            return [datetime.strptime(h["tradingDate"], "%d-%b-%Y").date() for h in data["CM"]]
        except (KeyError, TypeError, ValueError):
            raise NseError("NSE's holiday list has an unexpected format") from None

    def announcements(self, start: date, end: date) -> list[dict]:
        data = self._json(
            "/api/corporate-announcements",
            index="equities",
            from_date=f"{start:%d-%m-%Y}",
            to_date=f"{end:%d-%m-%Y}",
        )
        if not isinstance(data, list):
            raise NseError("NSE's announcements have an unexpected format")
        return data
