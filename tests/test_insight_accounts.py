"""只使用合成的券商返回和 Notion 导出，不访问网络或用户数据库。"""

from datetime import datetime, timedelta, timezone
import json
from decimal import Decimal

import pytest
import requests

from data.insight_accounts import LongbridgeReader, SourceError, ashare_snapshot
from scripts import sync_insight_accounts as cli
from web import db, funds


NOW = datetime(2024, 3, 1, 8, 0, tzinfo=timezone.utc)
STAMP = int(NOW.timestamp())


@pytest.fixture
def broker(monkeypatch):
    order = dict(order_id="o1", status="PartialFilledStatus", currency="USD", symbol="AAPL.US",
                 side="Buy", quantity="3", executed_quantity="1", updated_at=str(STAMP))
    fill = dict(trade_id="t1", order_id="o1", quantity="1", price="100", symbol="AAPL.US",
                trade_done_at=str(STAMP))
    payloads = {
        "/v1/asset/account": {"list": [dict(
            currency="HKD", net_assets="10480", max_finance_amount="9999", remaining_finance_amount="300",
            cash_infos=[dict(currency="HKD", available_cash="2000", frozen_cash="0"),
                        dict(currency="USD", available_cash="100", frozen_cash="200"),
                        dict(currency="CNH", available_cash="0", frozen_cash="0")],
        )]},
        "/v1/asset/exchange_rates": {"exchanges": [
            dict(base_currency="HKD", other_currency="USD", average_rate="7.8"),
            dict(base_currency="HKD", other_currency="CNH", average_rate="1.1"),
        ]},
        "/v1/asset/stock": {"list": [{"stock_info": [
            dict(symbol="700.HK", symbol_name="腾讯", quantity="10", currency="HKD", cost_price="100"),
            dict(symbol="AAPL.US", symbol_name="苹果", quantity="5", currency="USD"),
        ]}]},
        "/v1/quote/quotes": {"secu_quote": [
            dict(symbol="00700.HK", last_done="300", timestamp=str(STAMP)),
            dict(symbol="AAPL.US", last_done="100", timestamp=str(STAMP)),
        ]},
        "/v1/trade/order/today": {"orders": [order]},
        "/v1/trade/execution/today": {"trades": [fill, dict(fill)]},
        "/v1/asset/cashflow": {"list": [
            dict(transaction_flow_name="买入成交", business_time=STAMP, direction=1,
                 balance="-100", currency="USD"),
        ]},
    }
    calls = []

    def request(session, method, url, **kwargs):
        assert url.startswith("https://openapi.longbridge.com/")
        path = url.removeprefix("https://openapi.longbridge.com")
        assert method == ("POST" if path == "/v1/quote/quotes" else "GET")
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["Authorization"] == "Bearer dummy"
        calls.append(path)
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"code": 0, "data": payloads[path]}).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    grant = dict(account_ref="lb", token_type="Bearer", scope="trade.read account.read", access_token="dummy")
    evidence = dict(as_of=NOW.isoformat(), account_ref="lb", currency="HKD",
                    financing="760", frozen_by_order={"o1": "200"})
    return payloads, grant, evidence, calls


def test_lb_reconciliation(broker):
    payloads, grant, evidence, calls = broker
    result = LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)
    assert set(calls) == set(payloads)
    assert result["market_value"] == "6900.00"
    assert result["positions"][0]["symbol"] == "00700.HK"
    assert result["available_cash"] == "2780.00"  # 冻结款已由券商扣除
    assert result["frozen_cash"] == result["orders"][0]["frozen"] == "1560.00"
    assert result["financing"] == "760.00"
    assert len(result["fills"]) == 1
    assert Decimal(result["fills"][0]["price"]) == 780
    assert result["cash_flows"][0]["balance"] == "-780.00"
    assert "dummy" not in json.dumps(result)
    assert funds.normalize_snapshot(result)["cash"]["USD"] == "780.00"


@pytest.mark.parametrize("scope", [
    None, "", "account.read", "6 10", "trade.read account.read trade.write", "trade.read account.read other",
])
def test_no_unknown_or_trade_authorization(scope, broker):
    _, grant, _, calls = broker
    with pytest.raises(SourceError):
        LongbridgeReader(dict(grant, scope=scope), "lb")
    assert not calls


def test_read_allowlist(broker):
    _, grant, _, calls = broker
    reader = LongbridgeReader(grant, "lb")
    with pytest.raises(SourceError):
        reader._query("/v1/trade/order")
    with pytest.raises(SourceError):
        reader._query("/v1/asset/account", symbols=[])
    assert not calls


@pytest.mark.parametrize("missing", ["net_assets", "exchange_rates", "quote", "financing",
                                    "frozen_by_order", "as_of", "future", "account_ref", "quantity"])
def test_partial_import_is_never_treated_as_success(broker, missing):
    data, grant, evidence, calls = broker
    if missing == "net_assets":
        del data["/v1/asset/account"]["list"][0]["net_assets"]
    elif missing == "exchange_rates":
        data["/v1/asset/exchange_rates"]["exchanges"] = []
    elif missing == "quote":
        data["/v1/quote/quotes"]["secu_quote"].pop()
    elif missing == "as_of":
        evidence["as_of"] = (NOW - timedelta(minutes=6)).isoformat()
    elif missing == "future":
        evidence["as_of"] = (NOW + timedelta(minutes=1)).isoformat()
    elif missing == "quantity":
        data["/v1/asset/stock"]["list"][0]["stock_info"][0]["quantity"] = "NaN"
    else:
        del evidence[missing]
    with pytest.raises(SourceError):
        LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)


def test_empty_positions_versus_missing_response(broker):
    data, grant, evidence, calls = broker
    reader = LongbridgeReader(grant, "lb")
    data["/v1/asset/stock"] = {}
    with pytest.raises(SourceError):
        reader.fetch(evidence, now=NOW)
    data["/v1/asset/stock"]["list"] = []
    result = reader.fetch(evidence, now=NOW)
    assert result["positions"] == [] and result["market_value"] == "0.00"
    assert "/v1/quote/quotes" not in calls


def test_network_failure_does_not_disclose_original_error(broker, monkeypatch):
    _, grant, evidence, _ = broker

    def failed(*args, **kwargs):
        raise requests.Timeout("sensitive message")

    monkeypatch.setattr(requests.Session, "request", failed)
    with pytest.raises(SourceError) as exc:
        LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)
    assert "sensitive" not in str(exc.value)


def test_order_changed_during_sync(broker, monkeypatch):
    data, grant, evidence, _ = broker
    reader = LongbridgeReader(grant, "lb")
    request = reader._query

    def query(path, **kwargs):
        if path == "/v1/asset/stock":
            data["/v1/trade/order/today"]["orders"][0]["status"] = "PendingCancelStatus"
        return request(path, **kwargs)

    monkeypatch.setattr(reader, "_query", query)
    with pytest.raises(SourceError, match="采集期间"):
        reader.fetch(evidence, now=NOW)


def test_wait_to_cancel_is_still_frozen(broker):
    data, grant, evidence, _ = broker
    data["/v1/trade/order/today"]["orders"][0]["status"] = "WaitToCancel"
    result = LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)
    assert result["orders"][0]["frozen"] == "1560.00"


def test_inconsistent_fill_id(broker):
    data, grant, evidence, _ = broker
    data["/v1/trade/execution/today"]["trades"][1]["quantity"] = "2"
    with pytest.raises(SourceError, match="同一标识"):
        LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)


def test_unmatched_active_orders(broker):
    _, grant, evidence, _ = broker
    evidence["frozen_by_order"]["prior-day"] = "100"
    with pytest.raises(SourceError, match="未匹配"):
        LongbridgeReader(grant, "lb").fetch(evidence, now=NOW)


@pytest.fixture
def mainland():
    partial = dict(id="key1", symbol="000001.SZ", side="买入", quantity=300, executed_quantity=100,
                   status="部分成交", frozen=2000, as_of=(NOW - timedelta(minutes=5)).isoformat())
    done = dict(partial, executed_quantity=200, status="部撤", frozen=0, as_of=NOW.isoformat())
    holding = dict(symbol="SZ000001", name="样例", quantity=700, available_quantity=500, market_value=7000)
    evidence = dict(account_ref="a", screenshot_ref="s1", currency="CNY", as_of=NOW.isoformat(),
                    net_assets=10000, available_cash=3000, market_value=7000, frozen_cash=0, financing=0,
                    orders=[done, partial, dict(partial)], positions=[holding])
    positions = [{"代码": "000001", "数量": "700", "币种": "CNY"}]
    orders = [{"证券代码": "000001", "记录键": "key1", "委托数量": "300",
               "成交数量": "200", "状态": "已撤单", "方向": "买入"}]
    return evidence, positions, orders


def test_screenshot_orders_cumulative_and_out_of_order(mainland):
    evidence, positions, orders = mainland
    result = ashare_snapshot(evidence, "a", positions, orders + orders)
    assert result["orders"] == []
    assert result["order_reports"][0]["executed_quantity"] == "200"
    assert result["positions"][0]["quantity"] == "700"
    assert result["positions"][0]["available_quantity"] == "500"
    assert funds.normalize_snapshot(result)["net_assets"] == "10000.00"


@pytest.mark.parametrize("issue", ["conflicting_snapshot", "commission", "funds", "short", "future",
                                   "missing_timestamp", "margin", "status", "wrong_account"])
def test_ashare_stops_on_conflicts(mainland, issue):
    evidence, positions, orders = mainland
    if issue == "conflicting_snapshot":
        evidence["orders"][1]["as_of"] = NOW.isoformat()
    elif issue == "commission":
        orders[0]["成交数量"] = "100"
    elif issue == "funds":
        evidence["available_cash"] = 100
    elif issue == "short":
        positions[0]["数量"] = "500"
    elif issue == "future":
        evidence["orders"][0]["as_of"] = (NOW + timedelta(minutes=1)).isoformat()
    elif issue == "missing_timestamp":
        evidence["as_of"] = "2024-03-01"
    elif issue == "margin":
        evidence["financing"] = 1
    elif issue == "status":
        orders[0]["状态"] = "不明"
    elif issue == "wrong_account":
        evidence["account_ref"] = "other"
    with pytest.raises(SourceError):
        ashare_snapshot(evidence, "a", positions, orders)


def test_cli_import_target_and_failure(mainland, tmp_path, monkeypatch, capsys):
    for name, data in {
        "s.json": json.dumps(mainland[0]),
        "p.csv": "代码,数量,币种\n000001,700,CNY\n",
        "o.csv": "证券代码,记录键,委托数量,成交数量,状态,方向\n000001,key1,300,200,已撤单,买入\n",
    }.items():
        (tmp_path / name).write_text(data, encoding="utf-8-sig")
    args = ["ashare", "--account-ref", "a", "--evidence", str(tmp_path / "s.json"),
            "--positions", str(tmp_path / "p.csv"), "--orders", str(tmp_path / "o.csv")]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["market_value"] == "7000.00"
    monkeypatch.setattr(db.Config, "WEB_DB_PATH", tmp_path / "web.db")
    db.init_db()
    uid = db.create_user("example@example.invalid", "hash", "salt")
    args += ["--user-email", "example@example.invalid"]
    assert cli.main(args) == 0
    assert "market_value" not in capsys.readouterr().out
    assert cli.main(args) == 0
    with db.get_conn() as conn:
        state = funds._read(conn, uid, "ashare")
        assert state["revision"] == 1 and not state["failed"]
    (tmp_path / "p.csv").write_text("代码,数量,币种\n000001,400,CNY\n", encoding="utf-8")
    assert cli.main(args) == 1
    with db.get_conn() as conn:
        state = funds._read(conn, uid, "ashare")
        assert state["revision"] == 1 and not state["failed"]
    assert cli.main(args + ["--scheduled"]) == 1
    with db.get_conn() as conn:
        state = funds._read(conn, uid, "ashare")
        assert state["failed"] and state["snapshot"]["market_value"] == "7000.00"
        assert funds._read(conn, uid, "longbridge")["revision"] == 0
    # 同一份快照再次核对后应解除失败状态，不能重复记录资产。
    (tmp_path / "p.csv").write_text("代码,数量,币种\n000001,700,CNY\n", encoding="utf-8")
    assert cli.main(args + ["--scheduled"]) == 0
    with db.get_conn() as conn:
        state = funds._read(conn, uid, "ashare")
        assert not state["failed"]
        assert conn.execute("SELECT count(*) FROM fund_snapshots").fetchone()[0] == 1


def test_watch_keeps_polling_after_failure(broker, tmp_path, monkeypatch, capsys):
    _, grant, evidence, calls = broker
    monkeypatch.setattr(db.Config, "WEB_DB_PATH", tmp_path / "web.db")
    db.init_db()
    uid = db.create_user("owner@example.invalid", "hash", "salt")
    grant_path, proof = tmp_path / "grant.json", tmp_path / "proof.json"
    args = ["longbridge", "--grant", str(grant_path), "--evidence", str(proof), "--watch", "60",
            "--account-ref", "lb", "--user-email", "owner@example.invalid"]
    steps = []

    def wait(seconds):
        with db.get_conn() as conn:
            state = funds._read(conn, uid, "longbridge")
        assert seconds == 60
        steps.append(state["failed"])
        if len(steps) == 1:
            assert not calls
            grant_path.write_text(json.dumps(grant), encoding="utf-8")
        elif len(steps) == 2:
            assert state["snapshot"]["net_assets"] == "10480.00"
            grant_path.write_text(json.dumps(dict(grant, scope="trade.write")), encoding="utf-8")
        else:
            assert state["snapshot"]["net_assets"] == "10480.00"
            raise KeyboardInterrupt

    # 模拟授权文件缺失、更新、又授予不合规权限的三个轮询周期。
    import data.insight_accounts as source

    class SimTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(source, "datetime", SimTime)
    proof.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr(cli.time, "sleep", wait)
    with pytest.raises(KeyboardInterrupt):
        cli.main(args)
    assert steps == [True, False, True]
    assert "dummy" not in capsys.readouterr().out


@pytest.mark.parametrize("flags", [["--watch", "0"], ["--scheduled"], ["--watch", "60"]])
def test_recurring_runs_require_explicit_target(flags):
    with pytest.raises(SystemExit) as exc:
        cli.main(["longbridge", "--account-ref", "lb", "--evidence", "absent", "--grant", "absent"] + flags)
    assert exc.value.code == 2


def test_cli_rejects_repo_or_duplicate_keys(tmp_path):
    with pytest.raises(SourceError):
        cli._external(cli.ROOT / "nonexistent.json")
    outside = tmp_path / "bad.json"
    outside.write_text('{"net_assets": 0, "net_assets": 100}', encoding="utf-8")
    with pytest.raises(SourceError, match="重复字段"):
        cli._load(outside)
