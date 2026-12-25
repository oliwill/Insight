"""合成行情，不调用券商或读取个人数据。"""
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import START
from backtest.profit_replay import ProfitBook, Rule, Watch, closing_features


def make_book(**options):
    k = "AAA.US"
    m = SimpleNamespace(initial={"fx": 8, "holdings": {k: {"qty": 20}},
                                  "cash": {"USD": 20000, "HKD": 0}},
                        lots={k: 1}, days={k: [START]}, dates=[START],
                        bars={k: {START: {"close": 90}}}, carried=[],
                        signal=lambda *_: (3, 85, 2))
    b = ProfitBook(m, Rule(**options))
    b.day = "2026-01-05"
    b.px[k] = 100
    return b, k


def test_core_never_survives_true_full_exit():
    b, k = make_book()
    assert b.partial_sale(k, 20) == 19
    b.fill(dict(symbol=k, price=100., qty=20, fee=1, side="SELL"))
    assert b.pos[k] == 0
    c, _ = make_book(keep_last=False)
    assert c.partial_sale(k, 20) == 20


def test_fee_and_gap_reduce_safe_size_and_dont_spend_twice():
    b, k = make_book()
    q, reason, floor, projected = b.size_add(k, 95, .75, 2.)
    assert not reason and q == 4 and projected >= floor
    c, _ = make_book(buffer=.5)
    assert c.size_add(k, 95, .75, 2.)[0] < q
    b.pending[k] = (START, 95, 2., 3.)
    b.after_open({k})
    assert b.watches[k].floor == floor
    assert b.size_add(k, 95, .75)[0] == 0
    assert b.size_add(k, 95, .5)[0] > 0
    assert b.actions[0]["signal"] < b.actions[0]["day"]
    assert b.proposal(k)[0] == 0


def test_guard_matched_entry_does_not_actually_add_shares():
    b, k = make_book(mode="guard")
    b.pending[k] = (START, 95, 2., 3.)
    b.after_open({k})
    assert b.watches[k].stop == 95 and b.pos[k] == 20 and not b.actions


def test_close_breach_next_open_records_shortfall_and_clears_cycle():
    b, k = make_book()
    b.pending[k] = (START, 95, 2., 3.)
    b.after_open({k})
    b.watches[k].breached = True
    b.px[k] = 86
    b.after_open({k})
    assert b.closed[0]["shortfall"] > b.closed[0]["floor"]
    assert k not in b.watches and k not in b.pending and not b.pos[k]


def test_open_gap_does_not_get_the_trigger_price():
    b, k = make_book(intraday=True)
    b.watches[k] = Watch(stop=97, original=20, floor=100)
    b.px[k] = 86
    b.after_open({k})
    assert b.changes[-1][-1] == 86
    assert b.closed[0]["realized"] < 0


def test_intraday_touch_can_follow_profitable_partial_sale():
    b, k = make_book(intraday=True)
    b.watches[k] = Watch(stop=97, original=20, floor=100)
    b.trade(k, -5, 1.)
    assert b.watches[k].realized == 49
    b.m.bars[k][b.day] = {"low": 87}
    b.before_close("USD")
    assert b.changes[-1][-1] == 97 and not b.pos[k]
    assert b.closed[0]["shortfall"] == 0


def test_reserved_cash_blocks_add_even_if_profitable():
    b, k = make_book()
    b.reserve["OTHER.US"] = b.room()
    assert b.size_add(k, 95, .5)[1] == "cash"
    assert not b.watches
    with pytest.raises(ValueError):
        Rule(fraction=.25)


def test_split_exit_never_keeps_base_if_current_price_below_floor():
    b, k = make_book(split_exit=True)
    b.watches[k] = Watch(stop=97, original=16, extra=4, floor=90, breached=True)
    b.px[k] = 96
    b.after_open({k})
    assert b.pos[k] == 16 and b.watches[k].core_only
    assert b.watches[k].realized+b.at_stop(k, b.watches[k].stop) == pytest.approx(90.)
    b.watches[k].breached = True
    b.px[k] = 90
    b.after_open({k})
    assert b.pos[k] == 0


def test_breakout_uses_no_bars_after_the_close():
    days = [f"2026-01-{i:02}" for i in range(1, 24)]
    rows = {d: {"close": i, "high": i+.2} for i, d in enumerate(days)}
    m = SimpleNamespace(days={"X": days}, signal=lambda *_: (3, 10, 2), bars={"X": rows}, split={"X": {}})
    expected = closing_features(m, "X", days[20])
    rows[days[21]]["high"] = 1e9
    assert expected[2] and expected == closing_features(m, "X", days[20])
