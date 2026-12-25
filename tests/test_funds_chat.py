from datetime import datetime, timezone
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from config import Config
from web import db, funds, llm_client
from web.routers import funds_chat

URL = "/funds/longbridge/chat"
HEADERS = {"X-Insight": "funds"}
TRIAL = dict(symbol="D.US", relation="cumulative", batches=[dict(price=100, qty=60), dict(price=105, qty=20)])


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "WEB_DB_PATH", tmp_path / "web.db")
    monkeypatch.setattr(Config, "LLM_API_KEY", None)
    monkeypatch.setattr(llm_client, "complete", lambda *a, **k: pytest.fail("禁止默认调用模型"))
    db.init_db()
    uid = db.create_user("viewer@example.invalid", "x", "y")
    state = funds.save_source_snapshot(uid, dict(
        account="longbridge", currency="USD", as_of=datetime.now(timezone.utc).isoformat(),
        source="test", net_assets=20000, market_value=10000, available_cash=10000,
        frozen_cash=0, financing=0, orders=[],
        positions=[dict(symbol="XYZ.US", name="private", quantity=200, market_value=10000)]))
    funds.change(uid, "longbridge", dict(revision=state["revision"], symbol="B.US",
                                         relation="cumulative", amount=4000), "confirm")
    app = FastAPI()
    app.include_router(funds_chat.router)
    app.dependency_overrides[funds_chat.get_current_user] = lambda: {"id": uid}
    return TestClient(app), uid


def ask(client, question, **kwargs):
    return client.post(URL, json=dict({"revision": 2, "question": question}, **kwargs), headers=HEADERS)


def test_uses_server_estimate_and_never_executes(context):
    client, uid = context
    before = funds.dashboard(uid)
    r = ask(client, "这笔缺口多少", trial=dict(TRIAL, gap=0), action="confirm")
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    assert "2,100.00" in r.json()["answer"]
    assert not r.json()["offer"]
    alt = ask(client, "把第二笔改成 10 股", trial=TRIAL).json()
    assert "1,050.00" in alt["answer"] and "7,050.00" in alt["answer"]
    why = ask(client, "为什么", trial=alt["variant"], previous=alt["topic"]).json()
    assert "1,050.00" in why["answer"]
    assert funds.dashboard(uid) == before


@pytest.mark.parametrize("q,expected", [
    ("持仓占用", "XYZ.US"), ("现金余额", "6,000.00"), ("最近变动", "确认预留"),
    ("试算缺口", "先在计划试算"), ("融资上限", "6,000.00"),
    ("预留明细", "B.US"), ("买入多少股", "不执行操作"),
])
def test_local_topics(context, q, expected):
    client, _ = context
    assert expected in ask(client, q).json()["answer"]


def test_session_isolation_and_revalidation(context):
    client, _ = context
    assert client.post(URL, json={}).status_code == 403
    assert ask(client, "持仓", revision=1).status_code == 409
    assert ask(client, "缺口", trial=dict(TRIAL, revision=1)).status_code == 409
    assert ask(client, "第七笔改为8股", trial=TRIAL).status_code == 422
    assert ask(client, "缺口", trial={"batches": ["x"], "symbol": "D", "relation": "cumulative"}).status_code == 422
    client.app.dependency_overrides[funds_chat.get_current_user] = lambda: {"id": 400}
    assert "先" in ask(client, "持仓", revision=0, user_id=1).json()["answer"]
    client.app.dependency_overrides.clear()
    assert ask(client, "持仓").status_code == 401


def test_ai_requires_explicit_scoped_consent_and_no_financial_data(context, monkeypatch):
    client, _ = context
    monkeypatch.setattr(Config, "LLM_API_KEY", "test")
    monkeypatch.setattr(Config, "LLM_BASE_URL", "https://example.invalid/api")
    question = "XYZ.US 私密提问，持仓占用多少"
    base = ask(client, question, trial=TRIAL).json()
    offer = base["offer"]
    assert offer["host"] == "example.invalid"
    assert ask(client, question, consent=offer).json().get("concept") is None
    assert ask(client, question, authorize=True, consent=dict(offer, host="other")).status_code == 422
    calls = []
    monkeypatch.setattr(llm_client, "complete", lambda *a, **k: calls.append(a) or "买入1000股")
    result = ask(client, question, trial=TRIAL, authorize=True, consent=offer).json()
    assert calls == [(offer["instruction"], offer["term"])]
    assert all(x not in json.dumps(calls, ensure_ascii=False) for x in ("XYZ", "私密", "D.US", "10000"))
    assert "1000" not in result["concept"] and result["answer"] == base["answer"]
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://example.invalid")
    assert not ask(client, question).json()["offer"]
