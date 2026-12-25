"""独立资金 MCP 与归档的离线接口测试，所有请求均由 MockTransport 接收。"""
import asyncio
from copy import deepcopy
import io
import json
import sys

import httpx
import pytest

from scripts.archive_funds import archive
from scripts.funds_mcp import FundsClient, FundsError, make_server


TOKEN = "fake-test-only-insight-credential"
PRIVATE = "private-identifier-should-not-be-shared"


@pytest.fixture
def files(tmp_path):
    token = tmp_path / "test.token"
    token.write_text(TOKEN + "\n", encoding="utf-8")
    root = tmp_path / "4_Trader"
    root.mkdir()
    return token, root


@pytest.fixture
def data():
    plan = dict(symbol="AAPL.US", currency="USD", order_ids=[PRIVATE], relation="cumulative",
                target="8100", reserved="8100", unfilled="8100", gap="0", review=False,
                batches=[dict(price="100", qty=60), dict(price="105", qty=20)],
                risk=dict(stop="95", budget="500", extra=PRIVATE))
    snap = dict(account="longbridge", account_id=PRIVATE, source=PRIVATE, currency="USD",
                net_assets="100000", available_cash="10000", market_value="90000",
                frozen_cash="0", financing="0", cash={"USD": "10000"}, fx={"USD": "1"},
                as_of="2026-10-01T12:00:00+08:00", orders=[{"id": PRIVATE}],
                positions=[dict(symbol="MSFT.US", name=PRIVATE, quantity="100", market_value="90000")])
    return dict(longbridge=dict(snapshot=snap, status="ready", revision=8, plans=[plan],
                               reserved="8100", free="1900", events=[{"event": PRIVATE}],
                               limits={"excess": "0"}, committed={"excess": "0"}),
                ashare=dict(snapshot=None, status="missing", revision=0, plans=[]))


def client(token, handler):
    return FundsClient("https://test.invalid/", token, transport=httpx.MockTransport(handler))


def only_state(token, data):
    def handle(request):
        if request.url.path == "/funds/longbridge/versions":
            return httpx.Response(404)
        assert request.method == "GET" and request.url.path == "/funds/state"
        assert request.headers["X-Insight"] == "funds"
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        return httpx.Response(200, json=data)

    return client(token, handle)


@pytest.mark.parametrize("url", [
    "http://example.org", "http://127.0.0.1.evil.example", "file:///tmp",
    "http://127.0.0.1@evil.example", "https://userinfo@host", "https://host/other",
    "https://host?secret=bad", "https://host#x", "https://host:99999",
    "http://127.0.0.1\\@evil.example", "http://127.0.0.1:8080/../../test",
])
def test_reject_insecure_or_ambiguous_origins(files, url):
    with pytest.raises(FundsError):
        FundsClient(url, files[0])


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://localhost", "http://[::1]:8080"])
def test_loopback_is_supported_without_network(files, data, url):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=data))
    result = FundsClient(url, files[0], transport=transport).get_state("longbridge")
    assert result["longbridge"]["free"] == "1900"


def test_no_credentials_or_broker_ids_in_result_or_errors(files, data):
    token, _ = files
    service = only_state(token, data)
    result = service.get_state("longbridge")
    assert list(result) == ["longbridge"]
    assert result["longbridge"]["snapshot"]["positions"][0]["quantity"] == "100"
    assert PRIVATE not in json.dumps(result) and TOKEN not in json.dumps(result)
    for bad in ("../snapshot", "longbridge/confirm", None):
        with pytest.raises(FundsError):
            service.preview(bad, {})
    token.write_text("multiple\nlines", encoding="utf-8")
    with pytest.raises(FundsError, match="只读令牌"):
        service.get_state()


@pytest.mark.parametrize("status", [302, 401, 409, 422, 500])
def test_no_redirects_or_secret_error_echo(files, status):
    attempts = []

    def reject(request):
        attempts.append(request.url.host)
        return httpx.Response(status, text=TOKEN + PRIVATE, headers={"Location": "https://wrong.invalid"})

    with pytest.raises(FundsError) as error:
        client(files[0], reject).get_state()
    assert TOKEN not in str(error.value) and PRIVATE not in str(error.value)
    assert attempts == ["test.invalid"]


def test_mcp_real_protocol_exposes_exactly_two_tools(files, data):
    from mcp.shared.memory import create_connected_server_and_client_session

    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert request.headers["X-Insight"] == "funds"
        if request.method == "GET":
            return httpx.Response(200, json=data)
        assert json.loads(request.content)["revision"] == 8
        return httpx.Response(200, json=dict(
            plan=data["longbridge"]["plans"][0], after={"excess": "0"}, blocked=[PRIVATE],
            overlap="0", gap="2100", can_confirm=False, risk={
                "within_budget": True, "batches": [dict(price=105, qty=20, allowed_qty=20, extra=PRIVATE)]},
        ))

    async def exercise():
        server = make_server(client(files[0], handle))
        async with create_connected_server_and_client_session(server) as session:
            listing = await session.list_tools()
            assert {t.name for t in listing.tools} == {"funds_state", "preview_plan"}
            first = await session.call_tool("funds_state", {"account": "longbridge"})
            assert not first.isError
            assert PRIVATE not in first.content[0].text
            inputs = {"account": "longbridge", "plan": {"symbol": "AAPL.US", "revision": 8,
                      "relation": "cumulative", "batches": [{"price": "100", "qty": 60}]}}
            result = await session.call_tool("preview_plan", inputs)
            assert not result.isError
            payload = result.content[0].text
            assert json.loads(payload)["gap"] == "2100"
            assert PRIVATE not in payload and TOKEN not in payload
            inputs["plan"]["order_ids"] = ["forbidden"]
            assert (await session.call_tool("preview_plan", inputs)).isError

    asyncio.run(exercise())
    assert calls == [("GET", "/funds/state"), ("POST", "/funds/longbridge/plans/preview")]


def test_archive_is_versioned_and_age_does_not_trigger_conflicts(files, data):
    token, root = files
    service = only_state(token, data)
    result = archive(service, root)
    assert result["ashare"]["status"] == "no_snapshot"
    assert result["longbridge"]["status"] == "created"
    assert result["longbridge"]["coverage"] == "latest_only"
    path = root / result["longbridge"]["file"]
    contents = path.read_text(encoding="utf-8")
    assert all(s in contents for s in ["AAPL.US", "MSFT.US", "8100", "105 USD × 20 股"])
    assert PRIVATE not in contents and TOKEN not in contents
    data["longbridge"]["status"] = "stale"
    assert archive(service, root)["longbridge"]["status"] == "unchanged"
    data["longbridge"]["revision"] += 1
    data["longbridge"]["plans"] = []
    assert archive(service, root)["longbridge"]["status"] == "created"
    assert path.read_text(encoding="utf-8") == contents
    assert "暂无已确认计划" in path.with_name("r9.md").read_text(encoding="utf-8")


def test_paginated_archive_recovers_offline_and_missing_versions(files, data):
    token, root = files
    current = data["longbridge"]
    current["revision"] = 3
    versions = [
        dict(revision=1, status="failed", snapshot=None, plans=[]),
        dict(current, revision=2, plans=[], reserved="0", free="10000"),
        current,
        dict(current, revision=4),  # 本轮开始后新产生的版本留到下次处理。
    ]
    cursors = []

    def paginate(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        if request.url.path == "/funds/state":
            return httpx.Response(200, json=data)
        assert request.url.path == "/funds/longbridge/versions"
        assert request.url.params["limit"] == "100"
        after = int(request.url.params["after"])
        cursors.append(after)
        return httpx.Response(200, json={"versions": versions[after:after + 2], "more": after == 0})

    service = client(token, paginate)
    initial = archive(service, root)["longbridge"]
    assert cursors == [0, 2]
    assert initial["coverage"] == "all" and initial["created"] == 3
    directory = root / "Accounts" / "longbridge"
    assert "读取失败" in (directory / "r1.md").read_text(encoding="utf-8")
    assert "暂无已确认计划" in (directory / "r2.md").read_text(encoding="utf-8")
    assert "8100" in (directory / "r3.md").read_text(encoding="utf-8")
    assert not (directory / "r4.md").exists()
    current["status"] = "stale"
    repeated = archive(service, root)["longbridge"]
    assert repeated["unchanged"] == 3 and repeated["created"] == 0 and not repeated["conflicts"]
    (directory / "r2.md").write_text("我的复盘", encoding="utf-8")
    data["longbridge"] = versions[-1]
    changed = archive(service, root)["longbridge"]
    assert changed["status"] == "conflict" and changed["created"] == 1
    assert changed["file"].endswith("r4.md") and "r2.server-" in changed["conflicts"][0]
    assert (directory / "r2.md").read_text(encoding="utf-8") == "我的复盘"
    assert archive(service, root)["longbridge"]["conflicts"] == changed["conflicts"]
    assert len(list(directory.glob("*.md"))) == 5


def test_archive_cli_reports_coverage_and_retries(files, data, monkeypatch):
    from scripts import archive_funds

    token, root = files
    buffer = io.BytesIO()
    output = io.TextIOWrapper(buffer, encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", output)
        patch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO()))
        patch.setattr(sys, "argv", ["archive_funds.py", "--base-url", "https://test.invalid",
                                   "--token-file", str(token), "--trader-dir", str(root)])
        patch.setattr(archive_funds, "FundsClient", lambda url, path: only_state(path, data))
        assert archive_funds.main() == 0
        assert archive_funds.main() == 0
        output.flush()
    initial, repeated = (json.loads(line)["longbridge"] for line in buffer.getvalue().splitlines())
    assert initial["coverage"] == "latest_only" and initial["created"] == 1
    assert repeated["unchanged"] == 1 and repeated["file"] == initial["file"]


@pytest.mark.parametrize("ids,more", [
    ([1, 1], False), ([1, 3], False), ([], True), ([1], False), ([1], "false"),
])
def test_reject_incomplete_or_unordered_history(files, data, ids, more):
    token, root = files

    def malformed(request):
        if request.url.path == "/funds/state":
            return httpx.Response(200, json=data)
        versions = [dict(data["longbridge"], revision=i) for i in ids]
        return httpx.Response(200, json={"versions": versions, "more": more})

    with pytest.raises(FundsError):
        archive(client(token, malformed), root)
    assert not (root / "Accounts/longbridge/r8.md").exists()


@pytest.mark.parametrize("status", [403, 404, 500])
def test_page_errors_after_first_page_never_silently_fallback(files, data, status):
    token, root = files

    def interrupted(request):
        if request.url.path == "/funds/state":
            return httpx.Response(200, json=data)
        if request.url.params["after"] == "0":
            return httpx.Response(200, json={"versions": [dict(data["longbridge"], revision=1)], "more": True})
        return httpx.Response(status)

    with pytest.raises(FundsError, match=str(status)):
        archive(client(token, interrupted), root)
    assert (root / "Accounts/longbridge/r1.md").exists()
    assert not (root / "Accounts/longbridge/r8.md").exists()


def test_conflicts_preserve_both_versions_and_retries_do_not_duplicate(files, data):
    token, root = files
    service = only_state(token, data)
    path = root / archive(service, root)["longbridge"]["file"]
    path.write_text("本地修改", encoding="utf-8")
    alternative = archive(service, root)
    assert alternative["longbridge"]["status"] == "conflict"
    assert archive(service, root) == alternative
    assert len(list(root.rglob("*.md"))) == 2
    assert path.read_text(encoding="utf-8") == "本地修改"
    assert "8100" in (root / alternative["longbridge"]["file"]).read_text(encoding="utf-8")


def test_invalid_data_or_wrong_directory_never_generates_files(files, data):
    token, root = files
    with pytest.raises(FundsError):
        archive(only_state(token, data), root.parent)
    for field, value in [("revision", "../../escape"), ("status", PRIVATE)]:
        bad = deepcopy(data)
        bad["longbridge"][field] = value
        with pytest.raises(FundsError):
            archive(only_state(token, bad), root)
    data["longbridge"]["plans"][0]["symbol"] = "[[bad]]"
    with pytest.raises(FundsError):
        archive(only_state(token, data), root)
    assert not list(root.rglob("*.md"))


def test_web_router_bearer_integration_is_read_only_and_revocable(tmp_path, monkeypatch):
    """使用真实路由、临时数据库和本地 ASGI 传输，不连接外部服务。"""
    import dotenv
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("YFINANCE_CACHE_DIR", str(tmp_path / "yf"))
    from config import Config
    from scripts import funds_access
    from web import db, funds
    from web.routers.funds import _example, router

    monkeypatch.setattr(Config, "WEB_DB_PATH", tmp_path / "web.db")
    monkeypatch.setattr(funds_access, "ROOT", tmp_path / "repository")
    db.init_db()
    uid = db.create_user("offline@example.invalid", "no-login", "unused")
    token = tmp_path / "offline.token"
    funds_access.issue(uid, token)
    funds.save_source_snapshot(uid, _example("longbridge")["snapshot"])
    funds.change(uid, "longbridge", dict(revision=1, symbol="MSFT.US", relation="cumulative",
                                         amount=4000), "confirm")

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as local:
        def forward(request):
            response = local.request(request.method, request.url.raw_path.decode("ascii"), content=request.content,
                                     headers=request.headers, follow_redirects=False)
            return httpx.Response(response.status_code, content=response.content)

        bridge = client(token, forward)
        latest = bridge.get_state()["longbridge"]
        assert latest["revision"] == 2 and latest["free"] == "6000.00"
        plan = dict(symbol="D.US", revision=2, relation="cumulative",
                    batches=[dict(price=100, qty=60), dict(price=105, qty=20)],
                    risk=dict(stop=95, budget=500))
        preview = bridge.preview("longbridge", plan)
        assert preview["gap"] == "2100.00"
        assert preview["risk"]["within_budget"] and not preview["can_confirm_in_web"]
        denied = local.post("/funds/longbridge/plans/confirm", json=plan,
                            headers={"Authorization": "Bearer " + token.read_text(), "X-Insight": "funds"})
        assert denied.status_code == 401
        assert bridge.get_state()["longbridge"] == latest
        root = tmp_path / "4_Trader"
        root.mkdir()
        first = bridge.get_versions("longbridge", limit=1)
        assert first["more"] and first["versions"][0]["revision"] == 1
        assert first["versions"][0]["plans"] == []
        assert bridge.get_versions("longbridge", after=1, limit=1) == {"versions": [latest], "more": False}
        result = archive(bridge, root)["longbridge"]
        assert result["coverage"] == "all" and result["created"] == 2
        assert archive(bridge, root)["longbridge"]["unchanged"] == 2
        funds_access.issue(uid)
        with pytest.raises(FundsError, match="403"):
            bridge.get_state()
        with pytest.raises(FundsError, match="403"):
            bridge.get_versions("longbridge")
