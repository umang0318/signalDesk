"""Journal CSV upload: background job, row-level validation, no half-written rows."""

import io
import time
from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from test_app import make_broker

from groww_claude import journal_import as ji
from groww_claude.app import create_app
from groww_claude.db import JournalLeg
from groww_claude.jobs import CANCELLED, DONE, FAILED, Job, JobRunner

TODAY = date(2026, 11, 25)


@pytest.fixture
def app(tmp_path):
    return create_app(make_broker(), f"sqlite:///{tmp_path / 'test.db'}", tmp_path / "none.json")


@pytest.fixture
def client(app):
    return app.test_client()


GOOD = (
    "date,time,symbol,side,quantity,price,product,strategy,notes\n"
    "2026-11-20,09:40,INFY,BUY,10,1500,INTRADAY,discretionary,first\n"
    "2026-11-20,14:00,INFY,SELL,10,1510,INTRADAY,,\n"
)


def _svc(app):
    return app.extensions["services"]


def _count(app):
    with _svc(app).Session() as s:
        return s.scalar(select(func.count(JournalLeg.id)))


def _run(app, text, **kw):
    job = Job("journal-import")
    ji.run_import(_svc(app).Session, text.encode(), job, today=TODAY, **kw)
    return job


def test_valid_rows_are_imported(app):
    job = _run(app, GOOD)
    assert job.counts == {"imported": 2} and job.issues == []
    assert job.total == job.processed == 2
    with _svc(app).Session() as s:
        legs = list(s.scalars(select(JournalLeg).order_by(JournalLeg.id)))
    assert [(x.symbol, x.side, x.quantity, x.price) for x in legs] == [
        ("NSE_INFY", "BUY", 10, 1500.0),
        ("NSE_INFY", "SELL", 10, 1510.0),
    ]
    assert legs[0].strategy == "discretionary" and legs[0].notes == "first"


@pytest.mark.parametrize(
    "row, reason",
    [
        ("2026-11-20,09:40,INFY,BUY,10", "incomplete row"),  # cut off mid-row
        ("2026-11-20,09:40,INFY,BUY,10,1500,INTRADAY,,,extra", "stray comma"),
        (",09:40,INFY,BUY,10,1500,INTRADAY,,", "missing date"),
        ("2026-11-20,09:40,,BUY,10,1500,INTRADAY,,", "missing symbol"),
        ("2026-11-20,09:40,INFY,BUY,,,INTRADAY,,", "missing quantity, price"),
        ("2026-11-20,09:40,INFY,HOLD,10,1500,INTRADAY,,", "side"),
        ("2026-11-20,09:40,INFY,BUY,10.5,1500,INTRADAY,,", "whole number"),
        ("2026-11-20,09:40,INFY,BUY,-3,1500,INTRADAY,,", "positive"),
        ("2026-11-20,09:40,INFY,BUY,10,abc,INTRADAY,,", "isn't a number"),
        ("2026-11-20,09:40,INFY,BUY,10,inf,INTRADAY,,", "positive"),
        ("2026-11-20,09:40,INFY,BUY,10,0,INTRADAY,,", "positive"),
        ("2026-13-45,09:40,INFY,BUY,10,1500,INTRADAY,,", "isn't a date"),
        ("2027-01-01,09:40,INFY,BUY,10,1500,INTRADAY,,", "future"),
        ("2026-11-20,25:99,INFY,BUY,10,1500,INTRADAY,,", "time"),
        ("2026-11-20,09:40,INFY,BUY,10,1500,FUTURES,,", "product"),
        ("2026-11-20,09:40,IN$FY,BUY,10,1500,INTRADAY,,", "symbol"),
    ],
)
def test_invalid_rows_are_skipped_with_reason(app, row, reason):
    text = GOOD + row + "\n"
    job = _run(app, text)
    assert job.counts == {"imported": 2, "rejected": 1}
    (issue,) = job.issues
    assert reason in issue["reason"] and issue["line"] == 4
    assert _count(app) == 2  # the bad row never reached the database


def test_aliases_formats_and_blank_lines(app):
    text = (
        "Trade Date;Ticker;Buy/Sell;Qty;Avg Price;Product Type\n"
        "20/11/2026;NSE_TCS;B;1,000;₹3,400.50;CNC\n"
        "\n"
        "21-Nov-2026;TCS;S;1000;3410;\n"
    )
    job = _run(app, text)
    assert job.counts == {"imported": 2, "blank": 1}, job.issues
    with _svc(app).Session() as s:
        legs = list(s.scalars(select(JournalLeg).order_by(JournalLeg.id)))
    assert legs[0].product == "DELIVERY" and legs[0].price == 3400.5 and legs[0].quantity == 1000
    assert legs[1].product == "INTRADAY" and legs[1].trade_date == date(2026, 11, 21)


def test_reupload_skips_rows_already_in_journal(app):
    _run(app, GOOD)
    again = _run(app, GOOD)
    assert again.counts == {"duplicates": 2} and _count(app) == 2
    forced = _run(app, GOOD, skip_duplicates=False)
    assert forced.counts == {"imported": 2} and _count(app) == 4


def test_file_level_errors():
    with pytest.raises(ji.ImportFileError, match="Missing required"):
        ji.parse_file(b"date,symbol,side\n2026-11-20,INFY,BUY\n")
    with pytest.raises(ji.ImportFileError, match="empty"):
        ji.parse_file(b"  \n")
    with pytest.raises(ji.ImportFileError, match="UTF-8"):
        ji.parse_file(b"\xff\xfe\x00d\x00a")
    with pytest.raises(ji.ImportFileError, match="larger"):
        ji.parse_file(b"x" * (ji.MAX_BYTES + 1))


def test_database_failure_on_a_row_leaves_nothing_half_written(app):
    """The write for line 3 fails after the row is added: that row is rolled back
    completely, and the rows around it are saved."""
    text = GOOD + "2026-11-21,10:00,TCS,BUY,5,3400,DELIVERY,,\n"
    calls = {"n": 0}

    def flaky(s, leg):
        calls["n"] += 1
        s.add(leg)
        s.flush()  # the row is in the transaction...
        if calls["n"] == 2:
            raise OperationalError("INSERT", {}, Exception("disk I/O error"))  # ...then it fails

    job = _run(app, text, write=flaky)
    assert job.counts == {"imported": 2, "rejected": 1}
    assert job.issues[0]["line"] == 3 and "not saved" in job.issues[0]["reason"]
    with _svc(app).Session() as s:
        sides = [(x.symbol, x.side) for x in s.scalars(select(JournalLeg).order_by(JournalLeg.id))]
    assert sides == [("NSE_INFY", "BUY"), ("NSE_TCS", "BUY")]


def test_database_down_stops_the_job(app):
    rows = "".join(f"2026-11-20,09:{m:02d},INFY,BUY,1,100,,,\n" for m in range(10))
    text = GOOD.splitlines()[0] + "\n" + rows

    def down(s, leg):
        raise OperationalError("INSERT", {}, Exception("connection refused"))

    runner = JobRunner(synchronous=True)
    job = runner.submit(
        "journal-import",
        lambda j: ji.run_import(_svc(app).Session, text.encode(), j, today=TODAY, write=down),
    )
    assert job.status == FAILED and "database keeps failing" in job.message
    assert job.processed == ji.MAX_DB_ERRORS_IN_A_ROW and _count(app) == 0


def test_cancel_keeps_only_complete_rows(app):
    rows = "".join(f"2026-11-20,09:{m:02d},INFY,BUY,1,100,,,\n" for m in range(20))
    text = GOOD.splitlines()[0] + "\n" + rows

    class CancelAfter5(Job):
        def progress(self, processed=None, **counts):
            super().progress(processed, **counts)
            if self.processed == 5:
                self.cancel()

    job = CancelAfter5("journal-import")
    ji.run_import(_svc(app).Session, text.encode(), job, today=TODAY)
    assert job.counts == {"imported": 5} and _count(app) == 5
    assert "Cancelled after 5 of 20" in job.message


def test_rejected_rows_download(app):
    job = _run(app, GOOD + "2026-11-20,09:40,INFY,HOLD,10,1500,INTRADAY,,\n")
    lines = ji.rejected_csv(job).splitlines()
    assert lines[0].startswith("line,reason,date,time,symbol")
    assert lines[1].startswith("4,") and "HOLD" in lines[1]


# ----------------------------------------------------------------- HTTP + background thread
def _wait(client, job_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        j = client.get(f"/api/journal/imports/{job_id}").json["data"]
        if j["finished"]:
            return j
        time.sleep(0.05)
    raise AssertionError("upload didn't finish")


def _upload(client, text, **form):
    data = {"file": (io.BytesIO(text.encode()), "trades.csv"), **form}
    return client.post("/api/journal/imports", data=data, content_type="multipart/form-data")


def test_upload_runs_in_background_and_reports(client):
    text = GOOD + "2026-11-20,09:40,INFY,BUY,10\n"
    r = _upload(client, text)
    assert r.status_code == 202 and r.json["data"]["status"] in ("queued", "running", "done")
    j = _wait(client, r.json["data"]["id"])
    assert j["status"] == DONE and j["percent"] == 100.0
    assert j["counts"] == {"imported": 2, "rejected": 1}
    assert j["issues"][0]["line"] == 4 and "incomplete" in j["issues"][0]["reason"]
    assert len(client.get("/api/journal").json["data"]["legs"]) == 2
    listed = client.get("/api/journal/imports").json["data"]
    assert listed[0]["id"] == j["id"] and "issues" not in listed[0]
    csv_text = client.get(f"/api/journal/imports/{j['id']}/rejected.csv").get_data(as_text=True)
    assert "incomplete row" in csv_text


def test_upload_rejects_bad_file_at_once(client):
    r = _upload(client, "symbol,side\nINFY,BUY\n")
    assert r.status_code == 400 and "Missing required" in r.json["error"]
    r = client.post("/api/journal/imports", data={}, content_type="multipart/form-data")
    assert r.status_code == 400
    assert client.get("/api/journal/imports/nope").status_code == 404


def test_upload_template_imports_cleanly(client):
    tpl = client.get("/api/journal/imports/template.csv").get_data(as_text=True)
    j = _wait(client, _upload(client, tpl).json["data"]["id"])
    assert j["counts"] == {"imported": 2}


def test_journal_page_has_upload(client):
    html = client.get("/journal").get_data(as_text=True)
    assert 'id="upload"' in html and "/api/journal/imports" in html


def test_job_runner_reports_crash():
    def boom(job):
        raise RuntimeError("kaboom")

    job = JobRunner(synchronous=True).submit("x", boom)
    assert job.status == FAILED and "kaboom" in job.message
    job = JobRunner(synchronous=True).submit("x", lambda j: j.cancel())
    assert job.status == CANCELLED
