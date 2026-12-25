"""只用合成数据检查趋势识别、持仓状态与后验统计的时序。"""
from collections import Counter
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import START
from backtest.profit_replay import Watch
from backtest.trend_replay import (classify, CoreException, forward, leaders_at_close,
                                   Policy, Signal, TrendBook)


def prices(n=75):
    days = [(date(2025, 10, 1)+timedelta(days=i)).isoformat() for i in range(n)]
    return days, {d: bar(50+i) for i, d in enumerate(days)}


def bar(p):
    return dict(open=p, high=p+.4, low=p-.4, close=p, volume=500)


def test_signals_are_unchanged_when_future_is_edited():
    ds, rows = prices()
    expected = classify(rows, {})
    rows[ds[-1]] = bar(1)
    after = classify(rows, {ds[-1]: 100})
    assert expected[ds[-2]].state == "突破"
    assert all(after[d] == expected[d] for d in expected if d != ds[-1])
    assert ds[58] not in expected


def test_support_is_frozen_on_first_breach_and_a_wick_is_not_confirmation():
    ds, rows = prices()
    rows[ds[-3]]["low"] = 10
    assert classify(rows, {})[ds[-3]].state == "突破"
    rows[ds[-3]] = bar(122)
    rows[ds[-2]], rows[ds[-1]] = bar(75), bar(78)
    out = classify(rows, {})
    assert out[ds[-2]].state == "警戒"
    assert out[ds[-1]].price > out[ds[-1]].support
    assert out[ds[-1]].state == "结束"
    rows[ds[-1]] = bar(119)
    assert classify(rows, {})[ds[-1]].state == "回调"


def test_ordinary_pullback_and_reclaim():
    ds, rows = prices()
    for d, p in zip(ds[-4:], (109, 114, 116, 120)):
        rows[d] = bar(p)
    states = classify(rows, {})
    assert states[ds[-4]].state == "回调"
    assert states[ds[-2]].state == "回调"
    assert states[ds[-1]].state == "修复"


def test_split_does_not_generate_a_false_sell():
    ds, rows = prices()
    rows[ds[-1]] = bar(62)
    result = classify(rows, {ds[-1]: 2})
    assert result[ds[-1]].state == "突破"
    assert result[ds[-1]].short == pytest.approx(57.25)
    m = SimpleNamespace(days={"X": ds}, dates=ds, bars={"X": rows}, split={"X": {ds[-1]: 2}})
    assert forward(m, "X", ds[-3], 2) == pytest.approx(100*(124/123-1))
    assert forward(m, "X", ds[-2], 2) is None


def test_rank_is_computed_only_from_current_holdings():
    ds, bars = prices()
    keys = list("ABCDEFGHI")
    rows = {k: {**bars, ds[-1]: bar(100+i)} for i, k in enumerate(keys)}
    m = SimpleNamespace(days=dict.fromkeys(keys, ds), bars=rows, split=dict.fromkeys(keys, {}))
    actual = SimpleNamespace(m=m, marks={ds[-1]: Counter(keys[:-1])})
    assert leaders_at_close(actual)[ds[-1]] == {"H", "G"}


def stock(cls=TrendBook, **kw):
    k = "AAA.US"
    m = SimpleNamespace(initial={"fx": 8, "holdings": {k: {"qty": 10}},
                                 "cash": {"USD": 12000, "HKD": 0}}, carried=[],
                        lots={k: 1}, days={k: [START]}, dates=[START],
                        bars={k: {START: {"close": 80}}}, split={k: {}}, signal=lambda *_: (3, 77, 2))
    if cls == CoreException:
        b = cls(m, {k: {}}, legacy=lambda *_: None)
    else:
        b = cls(m, {k: {}}, Policy(**kw))
    b.day = "2026-01-05"
    b.px[k] = 100.
    b.watches[k] = Watch(stop=105, original=8, floor=90, extra=2, breached=True)
    return b, k


def test_exit_extra_then_full_exit_when_protection_would_be_breached():
    b, k = stock()
    b.after_open({k})
    assert b.pos[k] == 8 and not b.watches[k].breached
    assert b.watches[k].extra == 0
    b.px[k] = 82
    b.after_open({k})
    assert not b.pos[k] and b.closed[0]["shortfall"] > 0


def test_original_sell_overrides_trend_and_extension_is_opt_in():
    for extension, held in [(False, 0), (True, 1)]:
        b, k = stock(delay_exit=extension)
        b.last_signal[k] = Signal("回调", 100, 102, 92, 87, 2, 108, 1, False, True)
        b.active.add(k)
        b.fill(dict(symbol=k, side="SELL", price=100., qty=10, fee=1))
        assert b.pos[k] == held


def test_last_lot_exception_keeps_floor_and_never_repeats():
    b, k = stock(CoreException)
    b.observed[k] = Signal("回调", 100, 102, 92, 87, 2, 108, 1, False, True)
    b.after_open({k})
    assert b.pos[k] == 1 and b.watches[k].core_only
    b.watches[k].breached = True
    b.after_open({k})
    assert not b.pos[k] and len(b.saved) == 1
