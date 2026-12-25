"""保护线取昨日收盘信息。合成数据刻意让收盘、跳空和日内低点互不相同。"""
from bisect import bisect_left
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import START, Settings
from backtest.entry_allocation import Grade
from backtest.holding_cycle import (
    Hold, HoldingBook, age, cycles, fraction, lines, single, strength, summary,
)


K = "ABC.US"
D1, D2, D3, D4 = "2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"


def signal(price, short, long):
    return SimpleNamespace(price=price, short=short, long=long)


def book(rule=Hold(), *, qty=10, lot=1, ledger=None):
    dates = [START, D1, D2, D3, D4]
    days = ["2025-12-23", "2025-12-24", "2025-12-26", "2025-12-29", "2025-12-30", *dates]
    bars, signals = {}, {}
    for d in days:
        c = 60. if d <= START else 100.
        bars[d] = dict(open=c, high=c+1, low=c-1, close=c, volume=1000)
        signals[d] = signal(c, 55. if d <= START else 98., c-8.)
    market = SimpleNamespace(
        dates=dates, days={K: days}, bars={K: bars}, lots={K: lot}, split={K: {}},
        ledger=ledger or {}, flows={}, fx={}, carried=[], signal=lambda *_: (3, 55., 2.),
        initial=dict(fx=8., holdings={K: {"qty": qty}}, cash={"USD": 10000.-60*qty, "HKD": 0.}),
    )

    def grades(k, day):
        i = bisect_left(days, day)
        return Grade(5, True, days[i-1])

    def features(k, d):
        return bars[d]["close"], 2., True, 1.

    return HoldingBook(market, grades, {K: dict(industry="甲", leverage=1.)}, {K: signals},
                       rule, features=features, config=Settings(apr=0.))


def start(b):
    b.session(D1, START)
    b.session(D2, D1)
    return b


def sell(price=99., qty=10, early=False):
    return dict(symbol=K, side="SELL", currency="USD", price=price, qty=qty, fee=1., early=early)


@pytest.mark.parametrize("now,prior,expected", [
    (None, 95., "缺数据"), (signal(100, 98, 90), None, "缺数据"),
    (signal(100, 98, 90), 97., "强"), (signal(100, 98, 90), 98., "中"),
    (signal(98, 98, 90), 97., "中"), (signal(96, 98, 90), 97., "中"),
    (signal(96, 98, 90), 98., "弱"), (signal(89, 98, 90), 97., "弱"),
])
def test_strength_needs_alignment_and_rising_short_average(now, prior, expected):
    assert strength(now, prior) == expected


@pytest.mark.parametrize("level,atr,width,core_fraction", [
    ("强", 4.99, 3., .75), ("强", 5., 3.5, .75), ("中", 5., 3., .5),
    ("弱", 5., 2., .25), ("缺数据", 2., 2.5, .5),
])
def test_width_threshold_graded_fraction_and_volatility(level, atr, width, core_fraction):
    rule = Hold(graded=True)
    line = lines(rule, level, 100., atr, 60., 55., 0., 0., 0.)
    assert line["width"] == width and fraction(rule, level) == core_fraction
    assert line["partial"] == pytest.approx(100.-atr*(1.5 if level == "弱" else 2.))
    fixed = lines(single(3), level, 100., atr, 60., 55., 0., 0., 0.)
    assert fixed["width"] == 3. and not fixed["locked"] and not fixed["partial"]


def test_recovery_or_larger_atr_cannot_lower_locked_price_or_trailing_lines():
    state = (55., 0., 0., 0.)
    locks = []
    for level, close, atr in (("强", 100., 2.), ("弱", 95., 4.), ("强", 98., 6.)):
        line = lines(Hold(), level, close, atr, 60., *state)
        updated = tuple(line[k] for k in ("core", "partial", "peak", "locked"))
        assert all(new >= old for new, old in zip(updated, state))
        state = updated
        locks.append(line["locked"])
    assert locks == [80., 90., 90.]


def test_lock_threshold_is_inclusive_and_activation_survives_rising_volatility():
    rule = Hold(lock_at=4.)
    early = lines(rule, "强", 99., 10., 60., 55., 0., 0., 0.)
    assert early["locked"] == 0
    armed = lines(rule, "强", 100., 10., 60., early["core"], early["partial"], early["peak"], 0.)
    assert armed["locked"] == 80.
    weak = lines(rule, "弱", 96., 20., 60., armed["core"], armed["partial"], armed["peak"], armed["locked"])
    assert weak["locked"] == 90. and weak["core"] >= weak["locked"]


@pytest.mark.parametrize("close,armed", [(64., False), (64.01, True)])
def test_arm_requires_strictly_more_than_two_atr_and_a_completed_close(close, armed):
    b = book()
    b.m.bars[K][D1]["close"] = close
    b.session(D1, START)
    assert not b.active_line
    b.session(D2, D1)
    assert (K in b.active_line) == armed
    if armed:
        assert b.trace[K, D2]["signal"] == D1 and b.trace[K, D2]["close"] == close


def test_opening_gap_executes_at_open_not_protection_and_records_net_shortfall():
    b = book()
    b.m.bars[K][D2]["open"] = 75.
    start(b)
    execution, = b.executions
    event, = b.events_hold
    assert (execution["day"], execution["price"], execution["reason"]) == (D2, 75., "gap_exit")
    assert event["core"] == 94. and event["signal"] == D1 and event["trigger_day"] == D2
    assert b.lock_exits[0]["shortfall"] == pytest.approx((80.-75.)*10+execution["fee"])
    assert summary(b)["missed"] == 1 and not b.daily_lines[D2]


def test_default_policy_ignores_intraday_low():
    b = book()
    b.m.bars[K][D2]["low"] = 40.
    b.run()
    assert b.pos[K] == 10 and not b.executions and not b.events_hold
    assert b.daily_lines[D2][K] == (94., 96.)


@pytest.mark.parametrize("low,prices", [(97., []), (96., [96.]), (93., [96., 94.])])
def test_intraday_variant_executes_crossed_levels_in_order_without_double_sale(low, prices):
    b = book(Hold(intraday=True))
    b.m.bars[K][D2]["low"] = low
    start(b)
    assert [e["price"] for e in b.executions] == prices
    assert all(e["trigger_day"] == D2 and e["line_day"] == D1 for e in b.events_hold)
    assert b.pos[K] == 10-5*len(prices)
    if len(prices) == 2:
        assert [e["reason"] for e in b.executions] == ["trim_core", "touch_exit"]
        completed, = b.completed
        net = sum((e["price"]-e["cost"])*(-e["qty"])-e["fee"] for e in b.executions)
        assert completed["realized"] == pytest.approx(net)
        assert summary(b)["closed"] == 1


def test_intraday_variant_cannot_trade_back_at_a_better_price_after_gap_down():
    b = book(Hold(intraday=True))
    b.m.bars[K][D2].update(open=87., high=91., low=82., close=90.)
    start(b)
    assert [(e["reason"], e["price"]) for e in b.executions] == [("gap_exit", 87.)]
    assert not b.pos


def test_intraday_variant_honors_actual_sell_before_touch_when_order_unknown():
    b = book(Hold(intraday=True), ledger={D2: [sell(98.)]})
    b.m.bars[K][D2]["low"] = 80.
    start(b)
    assert [e["price"] for e in b.executions] == [98.]
    assert not b.events_hold and not b.pos


@pytest.mark.parametrize("opening,shares_left", [(93., 0), (93.01, 10), (94., 10)])
def test_buffer_allows_only_half_an_atr_below_core_for_opening_gaps(opening, shares_left):
    b = book(Hold(buffer=.5, core=None))
    b.m.bars[K][D2].update(open=opening, low=opening)
    start(b)
    assert b.pos[K] == shares_left
    if not shares_left:
        assert b.executions[0]["price"] == opening


def test_gap_buffer_cannot_waive_previous_closing_breach_or_cross_locked_profit():
    b = book(Hold(buffer=.5, core=None))
    b.m.bars[K][D2].update(open=93.5, close=93.5)
    b.m.bars[K][D3]["open"] = 97.
    b.run()
    assert b.events_hold[0]["signal"] == D2 and b.executions[0]["price"] == 97.
    locked = book(Hold(buffer=10., core=None))
    locked.m.bars[K][D2]["open"] = 79.
    start(locked)
    assert not locked.pos and locked.events_hold[0]["core"] == 94.


def test_pooled_floor_prices_net_liquidation_and_deducts_previous_realized_profit():
    b = book(Hold(pooled=True))
    b.m.bars[K][D2].update(open=95., low=95.)
    start(b)
    cycle = b.campaigns[K]
    peak = (100.-60.)*10 - 1 - 1000*.0015
    assert cycle["peak"] == pytest.approx(peak)
    assert cycle["realized"] == pytest.approx((95.-60.)*5 - 1 - 475*.0015)
    protected = b.active_line[K]["locked"]
    assert (protected-60.)*10 - 1 - protected*10*.0015 == pytest.approx(peak*.5)
    b.session(D3, D2)
    assert b.active_line[K]["locked"] == protected
    assert cycle["realized"] + b.at_stop(K, protected) >= cycle["peak"]*.5


def test_close_only_ignores_opening_gap_but_exits_on_next_open_after_confirmed_close():
    b = book(Hold(close_only=True))
    b.m.bars[K][D2].update(open=80., close=94.)
    b.m.bars[K][D3]["open"] = 105.
    start(b)
    assert not b.executions and K in b.stopping
    b.session(D3, D2)
    assert b.executions[0]["price"] == 105. and not b.pos
    assert b.events_hold[0]["reason"] == "收盘失守"
    assert b.events_hold[0]["signal"] == D2 and b.events_hold[0]["line_day"] == D1


def test_halt_cannot_move_breach_date_or_invent_an_execution():
    b = book()
    b.m.bars[K][D2]["close"] = 93.
    del b.m.bars[K][D3]
    b.m.days[K].remove(D3)
    b.m.bars[K][D4]["open"] = 87.
    b.run()
    event, = b.events_hold
    assert (event["line_day"], event["signal"], event["day"]) == (D1, D2, D4)
    assert b.executions[0]["price"] == 87. and not b.breach_day


@pytest.mark.parametrize("qty,lot,core,sale,reason", [
    (12, 4, .5, 4, "分批减仓"), (4, 4, .5, 0, "不足一手保留"),
    (8, 4, 1., 0, "主动全保留"), (8, 4, 0., 8, "分批减仓"),
])
def test_partial_protection_decides_once_and_uses_whole_lots(qty, lot, core, sale, reason):
    b = book(Hold(core=core), qty=qty, lot=lot)
    b.m.bars[K][D2]["open"] = 96.
    b.m.bars[K][D3]["open"] = 95.
    b.run()
    decision, = b.events_hold
    assert (decision["reason"], decision["sale"], decision["left"]) == (reason, sale, qty-sale)
    assert b.pos[K] == qty-sale and len(b.executions) == int(sale > 0)
    assert summary(b)["lot_kept"] == int(reason == "不足一手保留")
    if b.pos[K]:
        assert b.daily_lines[D2][K] == (94., None)


@pytest.mark.parametrize("second,trimmed", [(95., True), (99., False)])
def test_two_closes_required_when_confirmation_is_enabled(second, trimmed):
    b = book(Hold(confirm=True))
    b.m.bars[K][D2]["close"] = 95.
    b.m.bars[K][D3]["close"] = second
    start(b)
    b.session(D3, D2)
    assert not b.events_hold and K in b.pending_soft
    b.session(D4, D3)
    assert bool(b.events_hold) == trimmed and b.pos[K] == (5 if trimmed else 10)


def test_split_scales_live_stop_peak_and_quantity_without_rewriting_earlier_trace():
    b = start(book())
    b.m.split[K][D3] = 2.
    b.m.bars[K][D3].update(open=50., close=50.)
    b.session(D3, D2)
    assert b.pos[K] == 20 and b.cost[K] == 30. and not b.executions
    assert b.trace[K, D2]["peak"] == 100. and b.active_line[K]["peak"] == 50.
    assert b.active_line[K]["locked"] == 40.
    assert b.daily_lines[D2][K] == (94., 96.) and b.daily_lines[D3][K] == (47., 48.)


@pytest.mark.parametrize("protect,price,remaining", [(False, 99., 0), (True, 99., 5), (True, 94., 0)])
def test_original_full_sale_has_priority_except_explicit_protected_variant(protect, price, remaining):
    b = start(book(Hold(protect_sale=protect), ledger={D2: [sell(price)]}))
    assert not b.original[K] and b.pos[K] == remaining
    assert summary(b)["full"] == int(remaining > 0)
    assert b.executions[0]["price"] == price


def test_early_original_sale_cancels_pending_protection_without_duplicate_sale():
    b = book(Hold(protect_sale=True), ledger={D3: [sell(101., early=True)]})
    b.m.bars[K][D2]["close"] = 93.
    b.run()
    execution, = b.executions
    assert execution["price"] == 101. and execution["qty"] == -10
    assert not b.active_line and not b.stopping and not b.events_hold and not b.breach_day


def test_local_calendar_carry_in_same_day_reentry_and_open_cycles_have_separate_medians():
    b = book()
    b.m.days[K].remove(D2)
    del b.m.bars[K][D2]
    b.executions = [dict(k=K, day=day, before=before, after=after, reason="样例")
                    for day, before, after in ((D1, 10, 4), (D3, 4, 0), (D3, 0, 5),
                                               (D3, 5, 0), (D3, 0, 2))]
    closed, live = cycles(b)
    assert [(r["start"], r["end"], r["days"]) for r in closed] == [(START, D3, 2), (D3, D3, 1)]
    assert age(b.m, K, D3, D4) == live[0]["days"] == 2
    assert summary(b)["median"] == 1.5 and summary(b)["current_median"] == 2
    assert summary(book())["median"] is None


@pytest.mark.parametrize("bad", [
    {"arm": None}, {"soft": None}, {"fixed": 0}, {"arm": float("nan")},
    {"vol": -1}, {"floor": "other"}, {"core": 1.1},
    {"intraday": True, "close_only": True}, {"buffer": -.1}, {"lock_at": float("inf")},
    {"intraday": True, "buffer": .5}, {"intraday": True, "confirm": True},
    {"pooled": True, "lock_at": 4.},
])
def test_invalid_holding_parameters_are_rejected_at_construction(bad):
    with pytest.raises(ValueError):
        Hold(**bad)
