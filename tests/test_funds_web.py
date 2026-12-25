from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from config import Config
from scripts.funds_access import issue
from web import db, funds


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "WEB_DB_PATH", tmp_path / "qa.db")
    monkeypatch.setattr(Config, "FUNDS_SNAPSHOT_MAX_HOURS", 24)
    from web.app import create_app
    with TestClient(create_app()) as c:
        db.create_user("one@example.org", "hash", "salt")
        db.create_user("two@example.org", "hash", "salt")
        db.create_session(1, "one", 1)
        db.create_session(2, "two", 1)
        c.cookies.set("session", "one")
        c.headers["X-Insight"] = "funds"
        yield c


def snapshot(**overrides):
    return {**dict(account="longbridge", as_of=(funds.now()-timedelta(minutes=5)).isoformat(),
                   currency="USD", source="fixture", net_assets="100000", available_cash="10000",
                   frozen_cash="0", financing="0", market_value="90000", orders=[],
                   positions=[dict(symbol="MSFT.US", quantity=300, market_value=90000)]), **overrides}


def plan(**overrides):
    return {**dict(revision=1, symbol="AMD", relation="cumulative",
                   batches=[dict(price=100, qty=60), dict(price=105, qty=20)]), **overrides}


def test_funding_gap_and_two_confirmations(client):
    payload = {"snapshot": snapshot(), "revision": 0}
    assert client.post("/funds/longbridge/snapshot", json=payload).status_code == 200
    assert client.post("/funds/longbridge/snapshot", json=payload).json()["revision"] == 1
    url = "/funds/longbridge/plans/"
    assert client.post(url+"confirm", json=plan(symbol="MSFT", batches=[], amount=4000)).status_code == 200
    preview = client.post(url+"preview", json=plan(revision=2)).json()
    assert Decimal(preview["gap"]) == 2100 and not preview["can_confirm"]
    assert client.post(url+"confirm", json=plan(revision=2)).status_code == 409
    transfer = plan(revision=2, from_symbol="MSFT.US", transfer="2100")
    assert client.post(url+"preview", json=transfer).json()["can_confirm"]
    assert Decimal(client.get("/funds/state").json()["longbridge"]["reserved"]) == 4000

    def save():
        try:
            return funds.change(1, "longbridge", transfer, "confirm")["revision"]
        except funds.Conflict:
            return -1
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: save(), range(2))) == [-1, 3]
    s = client.get("/funds/state").json()["longbridge"]
    assert Decimal(s["free"]) == 0
    assert {p["symbol"]:Decimal(p["reserved"]) for p in s["plans"]} == {"AMD.US":8100,"MSFT.US":1900}
    assert len(s["events"]) == 3
    assert client.post(url+"release", json=dict(revision=3,symbol="AMD")).status_code == 200
    assert funds.dashboard(1)["longbridge"]["free"] == 8100


def test_boundaries(client):
    funds.save_source_snapshot(1, snapshot())
    assert client.get("/funds").status_code == 200
    client.cookies.set("session", "two")
    assert client.get("/funds/state").json()["longbridge"]["snapshot"] is None
    assert client.post("/funds/longbridge/plans/preview", json=plan()).status_code == 409
    client.cookies.clear()
    assert client.get("/funds/state", follow_redirects=False).status_code == 303
    assert client.get("/funds/demo/state").json()["longbridge"]["snapshot"]["source"] == "演示数据"
    assert client.post("/funds/demo/longbridge/preview", json=plan()).status_code == 200
    assert funds.dashboard(1)["longbridge"]["revision"] == 1


def test_bearer_read_only(client, tmp_path):
    client.cookies.clear()
    key = tmp_path / "secret"
    issue(1, key)
    client.headers["Authorization"] = "Bearer "+key.read_text()
    funds.save_source_snapshot(1, snapshot())
    assert client.get("/funds/state").status_code == 200
    assert client.post("/funds/longbridge/plans/preview", json=plan()).status_code == 200
    for path in ("plans/confirm", "plans/release", "snapshot"):
        assert client.post("/funds/longbridge/"+path, json=plan(), follow_redirects=False).status_code == 303
    issue(1)
    assert client.get("/funds/state").status_code == 403


def test_frozen_order_once_and_out_of_order(client):
    snap = snapshot(available_cash=7000, frozen_cash=3000,orders=[dict(id="buy-1",symbol="AMD",frozen=3000)])
    funds.save_source_snapshot(1, snap)
    result = funds.change(1, "longbridge", plan(order_ids=["buy-1"]), "confirm")
    assert result["free"] == 1900 and result["reserved"] == 5100
    with pytest.raises(ValueError):
        funds.change(1,"longbridge",plan(symbol="MSFT", revision=2,order_ids=["buy-1"]))
    with pytest.raises(funds.Conflict):
        funds.save_source_snapshot(1,snapshot(as_of=(funds.now()-timedelta(hours=1)).isoformat()))
    after = funds.save_source_snapshot(1, snapshot(as_of=funds.now().isoformat()))
    assert after["plans"][0]["review"] and after["free"] == 1900


def test_snapshot_controls_and_caps(client):
    s = snapshot(net_assets=87000, financing=30000, market_value=117000,
                 positions=[dict(symbol="AAPL", quantity=90, market_value=117000)])
    result = funds.save_source_snapshot(1, s)
    assert result["limits"]["excess"] == 3900
    assert not funds.change(1,"longbridge",plan())["can_confirm"]
    with pytest.raises(ValueError):
        funds.save_source_snapshot(1,snapshot(account="ashare",currency="CNY",positions=[],market_value=0,financing=2))
    funds.save_source_snapshot(1,snapshot(account="ashare",currency="CNY",positions=[],market_value=0))
    with pytest.raises(ValueError):
        funds.change(1,"ashare",plan(symbol="600036",borrow=1))
    with pytest.raises(ValueError):
        funds.change(1,"ashare",plan())
    assert funds.change(1,"ashare",plan(symbol="600036",relation="exclusive"))["plan"]["target"] == 6000


def test_snapshot_age_and_source_failure(client):
    funds.save_source_snapshot(1,snapshot(as_of=(funds.now()-timedelta(days=2)).isoformat()))
    assert not funds.change(1,"longbridge",plan())["can_confirm"]
    src = snapshot()
    funds.save_source_snapshot(1,src)
    funds.mark_source_failure(1,"longbridge")
    assert funds.dashboard(1)["longbridge"]["status"] == "failed"
    assert not funds.change(1,"longbridge",plan(revision=3))["can_confirm"]
    funds.save_source_snapshot(1,src)
    assert funds.dashboard(1)["longbridge"]["status"] == "ready"


def test_currency_and_conditional_funding(client):
    funds.save_source_snapshot(1, snapshot(currency="HKD",fx={"USD":7.8}, cash_by_currency={
        "HKD":{"available_cash":9000},"USD":{"available_cash":1000}}))
    trial = plan(batches=[],amount=200)
    result = funds.change(1,"longbridge",trial)
    assert result["gap"] == 560
    for x in ({"borrow":560},{"sale":560,"sale_symbol":"MSFT"}):
        result = funds.change(1,"longbridge",{**trial,**x})
        assert result["gap"] == 0 and not result["can_confirm"]


def test_risk_and_evidence(client):
    fill=dict(id="1",order_id="buy",side="Buy",symbol="AMD",quantity=60,price=101,as_of=funds.now().isoformat())
    payload = snapshot(positions=[dict(symbol="AMD",quantity=60,market_value=6060)],
                       market_value=6060, fills=[fill,fill])
    s = funds.save_source_snapshot(1,payload)
    assert len(s["snapshot"]["fills"]) == 1
    r = funds.change(1,"longbridge",plan(batches=[dict(price=105,qty=20)],
                     risk=dict(budget=500,stop=95,held_qty=60,held_cost=101)))
    assert not r["can_confirm"] and r["risk"]["batches"][0]["allowed_qty"] == 14
    with pytest.raises(ValueError):
        funds.normalize_snapshot({**payload,"fills":[fill,{**fill,"price":102}]})


@pytest.mark.parametrize("n", ["Infinity","NaN",-1,"1e30",True,None])
def test_bad_snapshot(n):
    with pytest.raises(ValueError):
        funds.normalize_snapshot(snapshot(available_cash=n))


def test_replay_is_isolated(client):
    funds.save_source_snapshot(1,snapshot())
    start = client.get("/funds/state").json()
    rec = client.get("/funds/example.json").json()
    result = client.post("/funds/history/replay", json=rec).json()
    assert result["coverage"]["complete"] and result["validation"]["enabled"] is False
    assert client.get("/funds/state").json() == start
    client.headers.pop("X-Insight")
    assert client.post("/funds/history/replay", json=rec).status_code == 403


def test_login_from_funds_stays_in_funds(client):
    client.cookies.clear()
    login = client.get("/funds")
    assert login.status_code == 200 and 'action="/auth/login?next=funds"' in login.text
    assert 'src="https:' not in login.text
    r = client.post("/auth/register?next=funds", data={
        "email": "third@example.org", "password": "example-pass", "password2": "example-pass",
        "invite_code": Config.INVITE_CODE or ""}, follow_redirects=False)
    assert r.headers["location"] == "/funds"
    assert client.get("/funds").status_code == 200


def test_keep_peak_and_sales_limit(client):
    positions = [dict(symbol="AMD", quantity=200, available_quantity=10, market_value=20000)]
    funds.save_source_snapshot(1,snapshot(positions=positions, market_value=20000))
    params = dict(held_qty=200, held_cost=90, stop=95, budget=0, mode="profit",
                  peak_profit=1500, protection="0.50")
    p = plan(batches=[dict(price=100,qty=50)],risk=params)
    funds.change(1,"longbridge",p,"confirm")
    params["peak_profit"] = 1000
    p.update(revision=2,batches=[dict(price=100,qty=80)])
    trial = funds.change(1,"longbridge",p)
    assert trial["risk"]["peak_profit"] == 1500 and not trial["can_confirm"]
    with pytest.raises(ValueError):
        funds.change(1,"longbridge",plan(revision=2, symbol="AAPL",sale_symbol="AMD",sale=2000))
