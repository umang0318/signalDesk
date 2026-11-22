from pathlib import Path

import pytest

from groww_claude.app import create_app
from groww_claude.broker import BrokerError, ReadOnlyGroww
from groww_claude.config import Credentials, parse_keys_file
from groww_claude.watchlist import Watchlist


class FakeClient:
    def __init__(self):
        self.calls = []

    def get_user_profile(self, timeout=None):
        return {"ucc": "X1", "nse_enabled": True}

    def get_available_margin_details(self, timeout=None):
        return {"clear_cash": 100.0, "equity_margin_details": {"cnc_balance_available": 50.0}}

    def get_holdings_for_user(self, timeout=None):
        return {"holdings": [{"trading_symbol": "INFY", "quantity": 2}]}

    def get_positions_for_user(self, timeout=None):
        return {"positions": []}

    def get_ltp(self, exchange_trading_symbols, segment, timeout=None):
        return {s: 123.4 for s in exchange_trading_symbols}


def make_broker(factory=None):
    return ReadOnlyGroww(lambda: Credentials("k", "s"), factory or (lambda c: FakeClient()))


@pytest.fixture
def client(tmp_path: Path):
    app = create_app(make_broker(), tmp_path / "wl.json")
    return app.test_client()


def test_parse_keys_file():
    parsed = parse_keys_file("API-key: abc\n\nAPI-secret: xyz \n")
    assert parsed == {"api_key": "abc", "api_secret": "xyz"}


def test_credentials_repr_hides_values():
    assert "secret-value" not in repr(Credentials("key-value", "secret-value"))


def test_broker_exposes_no_order_methods():
    broker = make_broker()
    for name in ("place_order", "modify_order", "cancel_order", "create_smart_order"):
        assert not hasattr(broker, name)


def test_dashboard_endpoints(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/profile").json["data"]["ucc"] == "X1"
    assert client.get("/api/funds").json["data"]["clear_cash"] == 100.0
    assert client.get("/api/holdings").json["data"]["holdings"][0]["trading_symbol"] == "INFY"
    assert client.get("/api/positions").json["data"] == {"positions": []}


def test_watchlist_roundtrip(client):
    assert client.post("/api/watchlist", json={"symbol": "reliance"}).json["data"] == "NSE_RELIANCE"
    rows = client.get("/api/watchlist").json["data"]
    assert rows == [{"symbol": "NSE_RELIANCE", "ltp": 123.4}]
    client.delete("/api/watchlist/NSE_RELIANCE")
    assert client.get("/api/watchlist").json["data"] == []


def test_watchlist_rejects_bad_symbol(client):
    assert client.post("/api/watchlist", json={"symbol": "<script>"}).status_code == 400


def test_auth_failure_is_reported_without_secrets(tmp_path):
    def boom(creds):
        raise RuntimeError("bad key")

    app = create_app(make_broker(boom), tmp_path / "wl.json")
    resp = app.test_client().get("/api/profile")
    assert resp.status_code == 502
    assert "authenticate" in resp.json["error"]
    assert resp.json["error"] != "k"


def test_reauth_on_expired_token():
    class AuthErr(Exception):
        pass

    made = []

    class Expiring(FakeClient):
        def get_user_profile(self, timeout=None):
            if len(made) == 1:
                raise AuthErr()
            return {"ok": True}

    def factory(creds):
        made.append(1)
        return Expiring()

    assert make_broker(factory).profile() == {"ok": True}
    assert len(made) == 2


def test_watchlist_normalise():
    assert Watchlist.normalise(" bse_tcs ") == "BSE_TCS"
    with pytest.raises(ValueError):
        Watchlist.normalise("NYSE_AAPL")


def test_broker_error_type():
    assert issubclass(BrokerError, RuntimeError)
