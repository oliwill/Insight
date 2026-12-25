"""资金、止损和预留案例只使用离线假设数据。"""
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from analyzer.plan_risk import account_limits, allocate_reserves, assess_plan, compare_plans


def test_limits_require_both_checks_and_avoid_double_counting():
    limits = account_limits("longbridge", nav=87000, market_value=117000, financing=30000)
    assert limits["breached"]
    assert limits["stock_excess"] == limits["financing_excess"] == limits["min_reduction"] == 3900
    assert not account_limits("longbridge", nav=87000, market_value=113100, financing=26100)["breached"]
    cash_short = account_limits("longbridge", nav=100, market_value=90, financing=31)
    assert cash_short["stock_room"] == 40 and cash_short["min_reduction"] == 1
    assert account_limits("longbridge", nav=100, market_value=131, financing=25)["min_reduction"] == 1
    domestic = account_limits("ashare", nav=200, market_value=100, financing=5)
    assert domestic["financing_cap"] == 0 and domestic["min_reduction"] == 5
    assert account_limits("ashare", nav=200, market_value=0, financing=5)["uncovered_after_sale"] == 5


@pytest.mark.parametrize("bad", [0, True, -1, None, "NaN", "Infinity", "0.00000000000001", "1e999"])
def test_reject_invalid_nav(bad):
    with pytest.raises(ValueError):
        account_limits("ashare", nav=bad, market_value=100, financing=0)


def test_initial_plan_and_adverse_fill_only_lower_the_remaining_quantity():
    plan = [{"qty": 60, "price": 100}, {"qty": 20, "price": 105}]
    before = assess_plan(plan, stop=95, budget=500, relation="cumulative")
    assert before["required_cash"] == 8100 and before["planned_loss"] == 500
    assert before["within_budget"] and before["risk_left"] == 0
    after = assess_plan(plan[1:], stop=95, budget=500, held_qty=60, held_cost=101)
    assert after["planned_loss"] == 560 and after["risk_shortfall"] == 60
    assert not after["within_budget"]
    assert after["batches"][0]["allowed_qty"] == 14 and after["adjusted_cash"] == 1470
    assert 8100 - (101 * 60 + after["adjusted_cash"]) == 570
    lower = assess_plan(plan[1:], stop=95, budget=500, held_qty=60, held_cost=99)
    assert lower["batches"][0]["allowed_qty"] == 20
    assert plan[1]["qty"] == 20


def test_outstanding_orders_are_not_released_by_lowering_a_plan():
    result = assess_plan([{"qty": 20, "price": 105, "pending_qty": 20}],
                         stop=95, budget=500, held_qty=60, held_cost=101)
    assert result["batches"][0]["pending_excess"] == 6
    assert result["pending_conflict"] and result["adjusted_cash"] == 2100


def test_relations_require_confirmation_and_pending_exclusive_orders_count_together():
    plan = [{"qty": 60, "price": 100}, {"qty": 40, "price": 98}]
    with pytest.raises(ValueError, match="多买点"):
        assess_plan(plan, stop=95, budget=300)
    either = assess_plan(plan, stop=95, budget=300, relation="exclusive")
    assert either["required_cash"] == 6000 and either["planned_loss"] == 300
    both = assess_plan(plan, stop=95, budget=300, relation="cumulative")
    assert both["required_cash"] == 9920 and both["planned_loss"] == 420
    assert both["batches"][1]["allowed_qty"] == 0
    orders = [{**row, "pending_qty": row["qty"]} for row in plan]
    both_live = assess_plan(orders, stop=95, budget=300, relation="exclusive")
    assert both_live["pending_conflict"] and not both_live["within_budget"]
    assert both_live["adjusted_cash"] == 9920 and both_live["planned_loss"] == 420


def test_mutually_exclusive_paths_can_have_different_worst_cases():
    plan = [{"qty": 100, "price": 100}, {"qty": 40, "price": 120}]
    case = assess_plan(plan, stop=95, budget=600, relation="exclusive")
    assert case["required_cash"] == 10000
    assert case["planned_loss"] == 1000
    assert [row["allowed_qty"] for row in case["batches"]] == [100, 24]


def test_lot_sizing_and_decimal_precision():
    with localcontext() as ctx:
        ctx.prec = 4
        row = [{"price": "1234.56", "qty": 200}]
        plan = assess_plan(row, stop="1234.53", budget="5.99999", lot=100)
        assert plan["batches"][0]["allowed_qty"] == 100
        assert plan["adjusted_cash"] == 123456
        assert plan["risk_shortfall"] == Decimal("0.00001")
        assert ctx.prec == 4


@pytest.mark.parametrize("qty", [-1, 0, 1.9, 11, False, "", "nan"])
def test_invalid_lots_are_not_silently_rounded(qty):
    with pytest.raises(ValueError):
        assess_plan([{"qty": qty, "price": 100}], stop=95, budget=500, lot=10)


def test_add_type_depends_on_exit_pnl_not_the_current_price():
    common = dict(batches=[{"qty": 50, "price": 105}], stop=95, budget=1500, held_qty=200, held_cost=100)
    planned = assess_plan(**common)
    assert planned["within_budget"] and planned["planned_loss"] == 1500
    profit = assess_plan(**common, mode="profit", peak_profit=0, protection="0.5")
    assert not profit["within_budget"] and profit["batches"][0]["allowed_qty"] == 0
    # 已有盈利不能自动扩大计划内加仓的原预算。
    another = assess_plan([{"qty": 100, "price": 100}], stop=95, budget=100,
                          held_qty=200, held_cost=90)
    assert another["batches"][0]["allowed_qty"] == 20


def test_profit_peak_and_dynamic_protection_are_not_reset_by_split_orders():
    def assess(qty, avg, stop, previous, ratio):
        return assess_plan([{"qty": 200, "price": 100}], stop=stop, budget=0,
                           held_qty=qty, held_cost=avg, mode="profit",
                           peak_profit=previous, protection=ratio)

    first = assess(200, 90, 95, 0, "0.75")
    assert first["peak_profit"] == 1000 and first["protected_profit"] == 750
    assert first["batches"][0]["allowed_qty"] == 50
    second = assess(250, 92, 95, first["peak_profit"], "0.75")
    assert second["additional_risk"] == 0
    released = assess(250, 92, 95, first["peak_profit"], "0.50")
    assert released["peak_profit"] == 1000 and released["additional_risk"] == 250
    assert released["batches"][0]["allowed_qty"] == 50
    raised = assess(250, 92, 97, 1000, "0.5")
    assert raised["peak_profit"] == 1250 and raised["protected_profit"] == 625
    lowered = assess(250, 92, 95, 1250, "0.75")
    assert lowered["peak_profit"] == 1250 and lowered["additional_risk"] == 0
    assert not lowered["within_budget"]


def test_held_basis_avoids_rounded_average_and_prevents_double_use():
    case = dict(batches=[{"qty": 100, "price": 100}], stop=95, budget=1000,
                held_qty=260, held_total_cost=24000, mode="profit",
                peak_profit=1000, protection="0.5")
    result = assess_plan(**case)
    assert result["held_exit_profit"] == 700
    assert result["batches"][0]["allowed_qty"] == 40
    raised = assess_plan(**{**case, "stop": 97})
    assert raised["peak_profit"] == 1220 and raised["protected_profit"] == 610
    with pytest.raises(ValueError):
        assess_plan(**case, held_cost=92.3)


def test_fee_is_counted_once_for_both_types_of_add():
    batch = [{"qty": 20, "price": 105}]
    planned = assess_plan(batch, stop=95, budget=500, held_qty=60, held_cost=100, fees=1)
    assert planned["planned_loss"] == 500 and planned["planned_loss_with_fees"] == 501
    assert not planned["within_budget"] and planned["batches"][0]["allowed_qty"] == 19
    profit = assess_plan([{"qty": 100, "price": 100}], stop=95, budget=0, held_qty=200,
                         held_cost=90, mode="profit", peak_profit=1000, protection="0.5", fees=1)
    assert profit["exit_profit"] == 500 and profit["planned_loss_with_fees"] == 0
    assert not profit["within_budget"] and profit["batches"][0]["allowed_qty"] == 99


@pytest.mark.parametrize("ratio", [None, 0.49, 0.76, "50", True])
def test_no_default_or_out_of_range_protection(ratio):
    with pytest.raises(ValueError):
        assess_plan([{"qty": 200, "price": 100}], stop=95, budget=100, held_qty=200,
                    held_cost=90, mode="profit", peak_profit=1000, protection=ratio)


def test_compare_sizes_independently_and_never_combines_alternative_cash():
    entries = [{"price": 100, "weight": ".6"}, {"price": 105, "weight": ".4"}]
    user = {"entries": entries, "stop": 95, "score": 7, "relation": "cumulative"}
    independent = {**user, "stop": 92, "score": 8}
    result = compare_plans(user, independent, budget=500, lot=1, cash=8100, stock_room=8100)
    assert [batch["qty"] for batch in result["user"]["batches"]] == [60, 20]
    assert [batch["qty"] for batch in result["independent"]["batches"]] == [37, 15]
    assert result["user"]["status"] == result["independent"]["status"] == "fits"
    assert result["preferred"] == "independent"
    result = compare_plans(user, independent, budget=500, lot=1, cash=1000, stock_room=8100)
    assert result["preferred"] is None and result["user"]["cash_gap"] == 7100
    result = compare_plans(user, independent, budget=500, lot=100, cash=8100, stock_room=8100)
    assert result["user"]["status"] == "below_lot"
    assert result["preferred"] is None
    entries[0]["weight"] = ".7"
    with pytest.raises(ValueError):
        compare_plans(user, independent, budget=500, lot=1, cash=8100, stock_room=8100)


def test_stop_disagreement_with_fixed_batch_budgets():
    entries = [{"price": 100, "risk_amount": 1000}, {"price": 105, "risk_amount": 500}]
    user = {"entries": entries, "stop": 95, "score": 7, "relation": "cumulative"}
    independent = {**user, "stop": 92, "score": 6}
    out = compare_plans(user, independent, budget=1500, lot=1, cash=20000, stock_room=30000)
    assert out["user"]["required_cash"] == 25250
    assert out["independent"]["required_cash"] == 16490
    assert out["independent"]["planned_loss"] == 1494
    assert out["preferred"] == "independent" and out["reason"] == "only_complete_plan"
    with pytest.raises(ValueError):
        compare_plans(user, independent, budget=1000, lot=1, cash=20000, stock_room=30000)


def _plan(key, score, *, required=5000, reserved=0, frozen=0, risk=100, days=10):
    return {"id": key, "account": "ashare", "confirmed": True, "score": score, "days": days,
            "required_cash": required, "reserved": reserved, "frozen": frozen, "risk": risk}


def _allocate(plans, cash=5000, risk=200, stock=10000, margin=1, tie=0):
    return allocate_reserves("ashare", plans, cash=cash, risk_room=risk, stock_room=stock,
                             near_tie=tie, move_threshold=margin)


def test_reallocation_funds_a_complete_plan_and_is_idempotent():
    plans = [_plan("A", 5, reserved=5000), _plan("B", 8)]
    original = deepcopy(plans)
    out = _allocate(plans)
    assert plans == original
    assert out["funded_count"] == 1 and out["free_cash"] == 0
    assert out["transfers"] == [{"from": "A", "to": "B", "amount": 5000}]
    assert [p["cash_gap"] for p in out["plans"]] == [0, 5000]
    next_snapshot = [_plan("A", 5), _plan("B", 8, reserved=5000)]
    assert not _allocate(next_snapshot)["transfers"]


def test_insufficient_cash_and_frozen_funds_do_not_create_partial_transfer():
    plans = [_plan("A", 5, reserved=3000, frozen=2000), _plan("B", 8)]
    out = _allocate(plans, cash=3000)
    assert not out["transfers"] and out["plans"][0]["status"] == "cash_shortfall"
    assert out["plans"][1]["reserved"] == 3000 and out["plans"][1]["frozen"] == 2000
    assert out["plans"][1]["status"] == "funded"


def test_only_the_gap_is_reallocated_subject_to_limits_and_switch_threshold():
    plans = [_plan("B", 5, required=4000, reserved=4000), _plan("D", 8, required=8100)]
    out = _allocate(plans, cash=10000)
    assert out["transfers"] == [{"from": "B", "to": "D", "amount": 2100}]
    assert [p["reserved"] for p in out["plans"]] == [8100, 1900]
    assert not _allocate(plans, cash=10000, margin=4)["transfers"]
    assert _allocate(plans, cash=10000, risk=99)["plans"][0]["status"] == "risk_limit"
    assert _allocate(plans, cash=10000, stock=8000)["plans"][0]["status"] == "stock_limit"


def test_horizon_only_decides_within_explicit_score_band():
    plans = [_plan("A", 10, days=90), _plan("B", 9, days=14), _plan("C", 8, days=1)]
    assert [p["id"] for p in _allocate(plans)["plans"]] == ["A", "B", "C"]
    assert [p["id"] for p in _allocate(plans, tie=1)["plans"]] == ["B", "A", "C"]


@pytest.mark.parametrize("invalid", [{"account": "longbridge"}, {"confirmed": False},
                                    {"reserved": 5001}, {"id": "A"}, {"risk": None}])
def test_no_drafts_no_cross_account_no_overcommitment(invalid):
    with pytest.raises(ValueError):
        _allocate([_plan("A", 5), {**_plan("B", 9), **invalid}])
