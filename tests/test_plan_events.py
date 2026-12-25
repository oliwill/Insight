import json
from copy import deepcopy

import pytest

from analyzer.plan_events import evaluate_events


def _plan():
    return {
        "id": "trade-1", "account": "longbridge", "version": 2, "symbol": "ABCD.US",
        "status": "active", "risk": {"stop": 95, "budget": 500},
        "checks": {"funds": True, "risk": True, "orders": True},
        "batches": [{"id": "second", "action": "planned_add", "price": 105, "qty": 20,
                     "pending_qty": 20, "condition": {"compare": ">", "confirm": "close"}}],
    }


def _quote(price=106, **kwargs):
    row = dict(plan_id="trade-1", account="longbridge", version=2, batch_id="second",
               price=price, verified=True, period_end=1000, is_close=False)
    return dict(row, **kwargs)


def _fill(**kwargs):
    row = dict(plan_id="trade-1", account="longbridge", version=2, id="execution-2",
               verified=True, held_qty=60, held_cost=101)
    return dict(row, **kwargs)


def _run(seq=1, state=None, plan=None, quotes=(), fills=(), **overrides):
    snapshot = dict(verified=True, nav=100000, market_value=90000, financing=0)
    kwargs = dict(owner="person-8", account="longbridge", sequence=seq, snapshot=snapshot,
                  plans=[plan or _plan()], quotes=quotes, fills=fills, state=state)
    result = evaluate_events(**dict(kwargs, **overrides))
    return json.loads(json.dumps(result))


def _kinds(result):
    return [r["kind"] for r in result["events"]]


def test_one_touch_and_one_confirm_per_period():
    first = _run(quotes=[_quote(), _quote(100), _quote(108)])
    assert _kinds(first) == ["touch"]
    assert first["events"][0]["web"]["condition_confirmed"] is False
    state = first["state"]
    assert not _run(1, state, quotes=[_quote(is_close=True)])["events"]
    retry = _run(2, state, quotes=[_quote(), _quote(is_close=True), _quote(is_close=True)])
    assert _kinds(retry) == ["confirmed"]
    assert retry["events"][0]["web"]["condition_confirmed"]
    assert _kinds(_run(3, retry["state"], quotes=[_quote(), _quote(period_end=2000)])) == ["touch"]
    assert _kinds(_run(2, state, quotes=[_quote()])) == []


def test_unconfirmed_close_is_terminal_for_period():
    result = _run(quotes=[_quote(), _quote(105, is_close=True), _quote(106, is_close=True)])
    assert _kinds(result) == ["touch"]
    newer = _run(2, result["state"], quotes=[_quote(period_end=2000), _quote(is_close=True)])
    assert _kinds(newer) == ["touch"]


def test_touch_only_rule_does_not_duplicate_confirmation():
    plan = _plan()
    plan["batches"][0]["condition"] = {"compare": "<=", "confirm": "touch"}
    assert _kinds(_run(plan=plan, quotes=[_quote(105), _quote(104, is_close=True)])) == ["confirmed"]


@pytest.mark.parametrize("status", ["watch", "filled", "expired", "cancelled", "draft"])
def test_only_active_plans(status):
    result = _run(plan=dict(_plan(), status=status), quotes=[_quote()], fills=[_fill()])
    assert not result["events"] and not result["updates"]


def test_version_and_account_filtering():
    result = _run(quotes=[_quote(version=1), _quote(account="ashare"), _quote(verified=False)],
                  fills=[_fill(version=1), _fill(verified=False)])
    assert result["events"] == [] and result["updates"] == []
    for field, val in [("owner", "person-2"), ("account", "ashare")]:
        with pytest.raises(ValueError, match="禁止"):
            _run(2, result["state"], **{field: val})


def test_breach_prioritized_new_breach_and_recovery():
    problem = dict(nav=87000, market_value=117000, financing=30000, verified=True)
    first = _run(snapshot=problem, quotes=[_quote(is_close=True)])
    assert _kinds(first) == ["limit", "confirmed"]
    assert first["events"][0]["web"]["min_reduction"] == "3900.00"
    assert first["events"][1]["web"]["blockers"] == ["总仓位超限", "融资余额超限"]
    repeat = _run(2, first["state"], snapshot=problem)
    assert repeat["events"] == []
    cleared = _run(3, repeat["state"])
    assert _kinds(_run(4, cleared["state"], snapshot=problem)) == ["limit"]


@pytest.mark.parametrize("account,nav,mv,debt", [
    ("ashare", 100, 101, 0), ("ashare", 100, 99, 1), ("longbridge", 100, 100, 31),
    ("longbridge", 0, 0, 0),
])
def test_limits_do_not_require_an_active_plan(account, nav, mv, debt):
    result = _run(account=account, plans=[], snapshot=dict(nav=nav, market_value=mv,
                                                        financing=debt, verified=True))
    assert _kinds(result) == ["limit"]


def test_unverified_account_allows_price_info_but_no_adjustment():
    result = _run(snapshot={"verified": False}, fills=[_fill()], quotes=[_quote(is_close=True)])
    assert _kinds(result) == ["confirmed"]
    assert result["events"][0]["web"]["blockers"] == ["账户状态待核对"]
    assert not result["updates"] and not result["state"]["fills"]


def test_fill_only_reduces_open_plan_and_retains_broker_obligation():
    plan, fill = _plan(), _fill()
    saved = deepcopy(plan)
    result = _run(plan=plan, fills=[fill, fill], quotes=[_quote()])
    assert plan == saved
    assert _kinds(result) == ["adjusted"]
    assert result["updates"] == [{
        "plan_id": "trade-1", "expected_version": 2, "fill_id": "execution-2",
        "reductions": [{"batch_id": "second", "before": 20, "after": 14}],
    }]
    detail = result["events"][0]["web"]
    assert detail["pending_excess"] == [{"batch_id": "second", "excess_qty": 6}]
    assert detail["risk_available"] == "140"
    assert "券商" in detail["broker_note"]
    retry = _run(2, result["state"], fills=[fill], quotes=[_quote(is_close=True)])
    assert not retry["events"] and not retry["updates"]
    newer = _run(3, retry["state"], plan=dict(plan, version=3), fills=[_fill(version=3)],
                 quotes=[_quote(version=3)])
    assert _kinds(newer) == ["touch"] and not newer["updates"]


def test_never_increase_and_only_lower_to_zero_if_needed():
    assert not _run(fills=[_fill(held_cost=96)])["updates"]
    result = _run(fills=[_fill(held_cost=104)])
    assert result["updates"][0]["reductions"][0]["after"] == 0


def test_missing_order_count_goes_to_review():
    plan = _plan()
    del plan["batches"][0]["pending_qty"]
    result = _run(plan=plan, fills=[_fill()])
    assert _kinds(result) == ["review"]
    assert not result["updates"]


def test_real_multiple_fills_need_individual_post_fill_snapshots():
    with pytest.raises(ValueError, match="逐轮"):
        _run(fills=[_fill(), _fill(id="other")])


def test_private_message_excludes_all_account_data():
    sample = _run(snapshot=dict(nav=987, market_value=30000, financing=100, verified=True),
                  fills=[_fill()])
    assert _kinds(sample) == ["limit", "adjusted"]
    for event in sample["events"]:
        private = event["feishu"]
        assert private["audience"] == "private"
        assert set(private) == {"audience", "text"}
        assert not any(ch.isdigit() for ch in private["text"])
        assert all(term not in private["text"] for term in ("ABCD", "longbridge", "person", "trade-"))
