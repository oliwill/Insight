"""离线合成账单和行情。"""
from collections import Counter
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import (Book, Market, Settings, START, END, indicator, match_orders,
                                        performance, symbol)


def order(qty=5, gross=100, day="2026-03-03"):
    return dict(symbol="ABC.US", side="BUY", qty=qty, gross=gross, date=day,
                currency="USD", start=1772549940, end=1772550000, count=2)


def test_exact_duplicate_and_cross_day_match():
    a = order(gross=100.005)
    same = dict(a, gross=100.01, fee=1.)
    tomorrow = dict(same, date="2026-03-04")
    ledger, audit = match_orders([a, a], [dict(trades=[tomorrow, same])])
    assert audit == dict(next_date=1, same_date=1, fills=4, duplicates=2, early=0)
    assert len(ledger["2026-03-03"]) == 2
    assert ledger["2026-03-03"][0]["price"] == pytest.approx(20.002)


def test_mismatch_is_a_hard_stop():
    a = order()
    with pytest.raises(ValueError):
        match_orders([a], [{"trades": [dict(a, gross=100.01, fee=1.)]}])
    with pytest.raises(ValueError):
        match_orders([a], [{"trades": [dict(a, fee=1.), dict(a, fee=2.)]}])
    with pytest.raises(ValueError):
        match_orders([], [{"trades": [dict(a, fee=1.)]}])


def test_peak_is_before_trough_including_opening():
    r = performance(list("ABCD"), [100, 75, 130, 105])
    assert (r["peak"], r["trough"], r["max_drawdown"], r["total_return"]) == ("A", "B", -25, 5)
    assert performance(list("ab"), [100, 120])["max_drawdown"] == 0
    assert symbol("700.HK") == "00700.HK"
    assert symbol("BRK.B.US") == "BRK.B.US"


def fake_market():
    return SimpleNamespace(initial={"fx": 8, "holdings": {}, "cash": {"USD": 10000, "HKD": 0}},
                           lots={"ABC.US": 1, "XYZ.US": 1, "00700.HK": 100},
                           signal=lambda k, d: (3 if k == "ABC.US" else 0, 90, 2),
                           carried=[], dates=[START, END])


def test_complete_target_first_and_planned_share_budget():
    b = Book(fake_market(), Settings())
    k = "ABC.US"
    b.px[k] = 100
    t = dict(order(), fee=1.)
    b.buy(k, t)
    assert (b.pos[k], b.targets[k], b.reserve[k]) == (4, 7, 300)
    b.buy(k, t)
    b.buy(k, t)
    assert b.pos[k] == 7 and not b.reserve
    assert b.events["planned"] == 1 and b.events["profit"] == 0
    assert (b.cost[k]-90)*b.pos[k] <= b.budgets[k]


def test_peak_does_not_reset_when_price_falls():
    m = fake_market()
    b = Book(m, Settings())
    k = "ABC.US"
    b.px[k] = 70
    b.trade(k, 4, 0)
    b.px[k] = 100
    b.proposal(k)
    assert b.peaks[k] == 80
    m.signal = lambda *_: (3, 75, 2)
    assert b.proposal(k)[0] == 0 and b.peaks[k] == 80
    b.trade(k, -4, 0)
    assert k not in b.peaks


def test_no_reserve_loss_on_failed_rotation():
    b = Book(fake_market(), Settings())
    b.reserve["XYZ.US"] = 500
    b.fund("ABC.US", 15000, None)
    assert b.reserve["XYZ.US"] == 500
    b.fund("ABC.US", 12700, None)
    assert b.reserve["XYZ.US"] == pytest.approx(300)


def test_portfolio_limit_requires_full_plan_even_when_cash_available():
    b = Book(fake_market(), Settings(portfolio_budget=.005))
    b.px["ABC.US"] = 100
    b.buy("ABC.US", dict(order(), fee=1))
    assert not b.pos and not b.reserve
    assert b.events["risk_blocked"] == 1


def test_premarket_is_separate_from_the_open():
    a = dict(order(), end=1772542800)
    ledger, audit = match_orders([a], [{"trades": [dict(a, fee=1.)]}])
    assert audit["early"] == 1
    assert ledger["2026-03-03"][0]["early"]


def test_cross_currency_and_sale_rounding():
    b = Book(fake_market(), Settings(mode="caps"))
    k = "00700.HK"
    b.px[k] = 80
    b.trade(k, 300, 0)
    assert b.debt() < .01 and b.nav() < 10000
    b.original[k] = 400
    for i in range(4):
        b.fill(dict(symbol=k, qty=100, side="SELL", price=80, fee=15))
        assert b.pos[k] == [200, 100, 100, 0][i]
    assert not b.residual


def test_no_future_signal_or_split_peek():
    m = Market.__new__(Market)
    days = [f"2026-01-{i:02}" for i in range(1, 28)]
    m.days = {"X": days}
    m.bars = {"X": {day: dict(open=i, high=i+1, low=i-.5, close=i) for i, day in enumerate(days, 1)}}
    m.split = {"X": {days[26]: 2}}
    original = m._signal("X", days[25])
    assert original[0] == 3
    m.bars["X"][days[25]]["close"] = 1000000
    assert m._signal("X", days[25]) == original
    assert indicator([]) is None


def test_replay_ledger_split_fee_and_valuation():
    m = fake_market()
    m.initial["holdings"]["ABC.US"] = {"qty": 5}
    m.days = {"ABC.US": [START, END]}
    m.bars = {"ABC.US": {START: {"close": 20}, END: {"close": 11}}}
    m.ledger = {END: [dict(order(), side="SELL", fee=1, price=11)]}
    m.split = {"ABC.US": {END: 2}}
    m.fx, m.flows, m.final = {}, {END: [{"currency": "USD", "biz_code": "LINTDR", "amount": -2}]}, {"ABC.US": 5}
    b = Book(m, Settings(mode="actual")).run()
    assert b.wealth == [10100, 10107]
    assert b.attribution == Counter({"ABC.US": 9})
    m.final.clear()
    with pytest.raises(ValueError):
        Book(m, Settings(mode="actual")).run()
