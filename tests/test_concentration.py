"""以合成行情和两地独立开盘检验集中度约束，不读取账户或访问网络。"""
from bisect import bisect_left
from dataclasses import replace
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import START, Settings
from backtest.concentration import (
    PRIOR, ConcentratedBook, Limits, concentration, evaluate, exposures, market_values,
)
from backtest.entry_allocation import Grade


D1, D2, D3 = "2026-01-02", "2026-01-05", "2026-01-06"
NEW, SECOND, OLD, HK = "NEW.US", "NEXT.US", "OLD.US", "00123.HK"


def order(k=NEW):
    return dict(symbol=k, qty=100, side="BUY", price=100., fee=1., currency="USD")


def make_book(held=None, orders=None, **limits):
    """期初净资产 10,000 美元，四只个股每股折合 100 美元。"""
    held = held or {}
    symbols = (NEW, SECOND, OLD, HK)
    dates = [START, D1, D2, D3]
    prices = {k: 800. if k == HK else 100. for k in symbols}
    market = SimpleNamespace(
        dates=dates, fx={}, flows={}, ledger=orders or {}, carried=[],
        initial=dict(fx=8., holdings={k: {"qty": q} for k, q in held.items()},
                     cash=dict(USD=10000.-sum(held.values())*100., HKD=0.)),
        lots={k: 1 for k in symbols}, days={k: dates.copy() for k in symbols},
        bars={k: {d: dict(open=p, close=p, high=p, low=p, volume=1000)
                  for d in dates} for k, p in prices.items()},
        split={k: {} for k in symbols}, signal=lambda *args: (3, 90., 2.),
    )
    mapping = {k: dict(industry="甲" if k != HK else "乙", leverage=1.) for k in symbols}

    def quality(k, day):
        i = bisect_left(market.days[k], day)
        if not i:
            return Grade()
        rank = {NEW: 5, SECOND: 4, OLD: 1, HK: 0}[k]
        return Grade(rank, rank >= 4, market.days[k][i-1])

    return ConcentratedBook(market, quality, mapping, Limits(**limits), features=lambda *_: None,
                            spec=replace(PRIOR, profit="add"), config=Settings(apr=0.))


def omit_session(book, k, d):
    book.m.days[k].remove(d)
    del book.m.bars[k][d]


def test_exposures_are_gross_and_leverage_does_not_change_security_weights():
    values = {"LONG": 40., "INVERSE": -10., "OTHER": 10.}
    mapping = {k: dict(industry="甲" if k != "OTHER" else "乙", leverage=3 if k == "INVERSE" else 1)
               for k in values}
    assert exposures(values, mapping) == {"甲": 70., "乙": 10.}
    mapping["INVERSE"]["leverage"] = 0
    with pytest.raises(ValueError):
        exposures(values, mapping)
    assert concentration({}) == dict(count=0, effective=0., top5=0.)
    stats = concentration(dict(enumerate([5, 1, 1, 1, 1, 1, 0])))
    assert stats == pytest.approx(dict(count=6, effective=100/30, top5=90))


def test_daily_evaluation_uses_nav_for_sector_and_gross_value_for_effective_count():
    book = make_book({OLD: 20, HK: 10})
    book.mapping[OLD]["leverage"] = 2
    book.run()
    summary, rows = evaluate(book, book.mapping, book.grades, details=True)
    assert summary["effective"] == pytest.approx(1.8)
    assert summary["top5"] == 100 and summary["maximum"] == 40 and summary["over30"] == 3
    assert rows[0]["gross"] == 30 and rows[0]["groups"] == {"甲": 40., "乙": 10.}
    book.weights[0] += .01
    with pytest.raises(ValueError, match="估值不一致"):
        evaluate(book, book.mapping, book.grades)


def test_neutral_carry_becomes_same_currency_cash_and_later_trades_only_update_original():
    buy = dict(order(HK), qty=5, currency="HKD", price=800., fee=15.)
    book = make_book({OLD: 6, HK: 5}, {D1: [dict(buy, side="SELL")], D2: [buy]}, neutral=(HK,))
    assert book.cash == {"USD": 8900., "HKD": 4000.}
    assert book.initial == book.nav() == 10000. and book.opening_weight == .06
    assert book.pos == {OLD: 6} and book.original[HK] == 5
    assert HK not in book.inherited and HK not in book.opened_at and HK not in book.attribution
    book.session(D1, START)
    assert book.original[HK] == 0
    book.session(D2, D1)
    assert book.original[HK] == 5 and book.pos == {OLD: 6}
    assert book.cash == {"USD": 8900., "HKD": 4000.}
    assert not book.changes and not book.wait and not book.plans


def test_halted_value_uses_only_last_close_adjusted_for_split_and_current_fx():
    book = make_book({HK: 5})
    omit_session(book, HK, D2)
    book.m.split[HK][D2] = 2
    book.m.bars[HK][D3]["close"] = 100000.
    assert market_values(book.m, {HK: 10}, D2, 10.) == {HK: 400.}
    with pytest.raises(ValueError, match="缺少估值行情"):
        market_values(book.m, {HK: 1}, "2024-01-01", 8.)


def test_entry_checks_both_batches_at_ceiling_and_other_plans_in_same_industry():
    # 26 股现货加首仓 3 股未超限，但把完整 4 股按 101 计入会超过 30%。
    book = make_book({OLD: 26}, {D1: [order()]}, sector=.30)
    book.session(D1, START)
    assert book.events["行业不足"] == 1 and not book.entries and not book.reserve
    # 第二只标的必须扣掉第一只尚待执行的一股。
    book = make_book({OLD: 22}, {D1: [order(), order(SECOND)]}, sector=.30)
    book.session(D1, START)
    assert book.pos[NEW] == 3 and book.targets[NEW] == 4
    assert book.events["行业不足"] == 1 and not book.pos[SECOND]


def test_ordinary_minimum_filters_small_targets_without_raising_premium_budget():
    book = make_book(orders={D1: [order(OLD), order()]}, minimum=.05, premium_first=.8)
    book.session(D1, START)
    assert not book.pos[OLD] and book.events["目标过小"] == 1
    assert book.pos[NEW] == 3 and book.plans[NEW].budget == 50.
    assert book.spec == PRIOR


def test_preferred_first_fraction_is_local_to_premium_entry():
    book = make_book(orders={D1: [order(), order(OLD)]}, premium_first=.25)
    book.session(D1, START)
    assert [row["first"] for row in book.entries] == [1, 2]
    assert [row["premium"] for row in book.entries] == [True, False]
    assert book.spec.first is None


def test_plan_rechecks_sector_and_can_retry_without_losing_reserve():
    book = make_book({OLD: 25}, {D1: [order()], D2: [order()], D3: [order()]},
                     sector=.30, drift=False)
    book.m.bars[OLD][D2].update(open=110., close=110.)
    book.session(D1, START)
    reserved = book.reserve[NEW]
    book.session(D2, D1)
    assert book.events["计划行业限制"] == 1 and book.reserve[NEW] == reserved
    assert not book.additions and book.pos[NEW] == 3
    book.session(D3, D2)
    assert book.pos[NEW] == 4 and not book.reserve and book.additions[0]["day"] == D3


@pytest.mark.parametrize("sector,blocked", [(.11, True), (.30, False)])
def test_profitable_add_obeys_sector_limit(sector, blocked):
    book = make_book({OLD: 10}, sector=sector)
    book.day = D1
    book.cost[OLD] = 80.
    book.pending[OLD] = (START, 95., 2., 1.)
    book.after_open({OLD})
    assert book.attempts[0]["qty"] > 0
    assert book.events["盈利行业限制"] == int(blocked)
    assert bool(book.actions) != blocked and (book.pos[OLD] == 10) == blocked
    if blocked:
        assert book.events["guard"] == 1 and book.watches[OLD].count == 1


def test_count_replacement_defers_to_same_market_open_and_releases_one_slot():
    book = make_book({OLD: 6, HK: 2}, {D1: [order()]}, count=2, switch=True)
    book.session(D1, START)
    assert book.wait == {NEW: D1} and not book.entries and not book.changes_by_rule
    book.session(D2, D1)
    change, = book.changes_by_rule
    assert (change["k"], change["reason"], change["incoming"]) == (OLD, "替换", NEW)
    assert change["asof"] == D1 and change["day"] == D2
    assert set(book.pos) == {HK, NEW} and book.entries[0]["deferred"]
    assert not any(day == D2 and k == NEW for day, k, _ in book.rejected)


@pytest.mark.parametrize("cause", ["other_market", "halted", "missing_grade", "expensive"])
def test_no_eligible_replacement_means_no_sale(cause):
    held = {HK: 5} if cause == "other_market" else {OLD: 1}
    book = make_book(held, {D1: [order()]}, count=1, switch=True)
    if cause == "halted":
        omit_session(book, OLD, D2)
    if cause in ("missing_grade", "expensive"):
        base = book.grades
        # 一股的卖出费率超过 1%，仅领先两分还不够。
        donor = Grade() if cause == "missing_grade" else Grade(3, False, START)
        book.grades = lambda k, d: donor if k == OLD else base(k, d)
    book.session(D1, START)
    book.session(D2, D1)
    assert book.pos == held and not book.changes and not book.entries


def test_sector_replacement_must_really_free_the_constrained_sector():
    book = make_book({OLD: 26, SECOND: 1}, {D1: [order()]}, sector=.30, switch=True)
    book.mapping[SECOND]["industry"] = "乙"
    base = book.grades
    book.grades = lambda k, d: Grade(0, False, START) if k == SECOND else base(k, d)
    book.run()
    assert set(book.pos) == {SECOND, NEW}
    assert book.changes_by_rule[0]["k"] == OLD


def test_leveraged_industry_drift_trims_by_lot_and_leaves_other_sector_alone():
    book = make_book({OLD: 20, HK: 10}, sector=.31)
    book.lots[OLD] = 2
    book.mapping[OLD]["leverage"] = 2.
    book.session(D1, START)
    change, = book.changes_by_rule
    assert change["reason"] == "行业超限" and change["k"] == OLD
    assert change["qty"] == 6 and book.pos[HK] == 10
    assert book.pos[OLD]*200 <= .31*book.nav()


def test_constrained_risk_rejects_full_target_before_spending_any_cash():
    book = make_book(orders={D1: [order()]}, risk=.004)
    book.session(D1, START)
    assert book.events["风险不足"] == 1 and book.nav() == 10000.
    assert not book.entries and not book.reserve


def test_queued_stock_waits_for_its_own_next_open_without_tapping_other_markets():
    book = make_book({OLD: 5}, {D1: [order()]}, count=1, switch=True)
    omit_session(book, NEW, D2)
    book.session(D1, START)
    book.session(D2, D1)
    assert book.wait == {NEW: D1} and not book.changes_by_rule
    book.session(D3, D2)
    assert book.entries[0]["day"] == D3 and book.entries[0]["asof"] == D1
    assert book.changes_by_rule[0]["day"] == D3


@pytest.mark.parametrize("quote", [{"suspended": True}, {"open": 0.}, {"open": -1.}])
@pytest.mark.parametrize("unavailable", [NEW, OLD])
def test_non_tradable_open_cannot_pay_for_or_receive_a_replacement(quote, unavailable):
    book = make_book({OLD: 5}, {D1: [order()]}, count=1, switch=True)
    book.m.bars[unavailable][D2].update(quote)
    book.session(D1, START)
    book.session(D2, D1)
    assert book.pos == {OLD: 5} and not book.entries and not book.changes_by_rule
    assert not book.changes and book.nav() == 10000.


@pytest.mark.parametrize("phase_in", [False, True])
def test_count_excess_at_start_can_shrink_immediately_or_phase_in(phase_in):
    book = make_book({HK: 3, OLD: 2, NEW: 10}, count=2, phase_in=phase_in)
    book.session(D1, START)
    assert len(book.pos) == (3 if phase_in else 2)
    if not phase_in:
        assert not book.pos[HK] and book.changes_by_rule[0]["reason"] == "数量超限"
    else:
        assert not book.changes_by_rule


def test_small_weak_position_requires_full_age_and_cannot_reenter_immediately():
    book = make_book({OLD: 1}, {D3: [order(OLD)]}, tiny=.02, age=2)
    book.m.bars[OLD][D3]["close"] = 140.
    book.run()
    assert book.counts == [1, 1, 0]
    assert book.changes_by_rule[0]["reason"] == "复查退出"
    assert book.cooled == {OLD: D3} and book.events["冷静期"] == 1


@pytest.mark.parametrize("reason", ["rising", "unknown", "premium", "young", "large"])
def test_no_tiny_exit_without_all_required_evidence(reason):
    symbol = NEW if reason == "premium" else OLD
    book = make_book({symbol: 3 if reason == "large" else 1}, tiny=.02, age=2)
    if reason == "rising":
        book.m.bars[OLD][D2]["close"] = 102.
    elif reason == "unknown":
        book.grades = lambda *_: Grade()
    elif reason == "young":
        omit_session(book, OLD, D2)
    book.run()
    assert book.pos[symbol] and not book.changes_by_rule
