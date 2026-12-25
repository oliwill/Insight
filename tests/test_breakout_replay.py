from types import SimpleNamespace

import pytest

from backtest.breakout_replay import (Evidence, RetestBook, Filtered, outcome, sample, stats,
                                      ledger_check, latest, fundamental, confirms, EntryBook)
from backtest.profit_replay import ProfitBook


def example():
    days = [f"2026-01-{i:02d}" for i in range(1, 26)]
    bars = {d: dict(date=d, open=10, close=10, high=11, low=9, volume=30) for d in days}
    m = SimpleNamespace(days={"A.US":days}, bars={"A.US":bars}, dates=days, split={"A.US":{}})
    s = SimpleNamespace(atr=1, recent_high=9, volume_ratio=1.5, state="突破", onset=True,
                        turn=True, short=9, long=8)
    reports = [dict(period_end="2025-09-30", published="2026-01-01",
                    profit=100, profit_prior=50, revenue_yoy=20)]
    sec = {"A.US":dict(proxy="I.US", benchmark="B.US")}
    refs = {"I.US":list(bars.values()), "B.US":list(bars.values())}
    ev = Evidence(m, {"A.US":dict.fromkeys(days, s)}, {"A.US":reports}, sec, refs, {})
    return ev, days


def test_disclosure_strictly_prior_and_quarter_order():
    earlier = dict(period_end="2025-09-30", published="2025-11-03")
    late = dict(period_end="2025-06-30", published="2025-12-19")
    current = dict(period_end="2025-12-31", published="2026-01-06")
    rows = [current, late, earlier]
    assert latest(rows, "2025-11-03") == {}
    assert latest(rows, "2026-01-06") == earlier
    assert latest(rows, "2026-01-07") == current
    assert fundamental({}) is None
    assert fundamental(dict(profit=-1)) is False
    assert fundamental(dict(profit=3, profit_prior=-4, revenue_yoy=20))


def test_comparable_proxy_dates_and_forward_split():
    ev, ds = example()
    ev.bars["I.US"][ds[20]] = dict(close=6, volume=10)
    ev.splits["I.US"] = {ds[5]:2, ds[-1]:10}
    assert ev.industry("A.US", ds[20])["sector"] == pytest.approx(20)
    assert ev.industry("A.US", ds[20])["industry"]
    ev.bars["I.US"][ds[0]] = dict(close=11, volume=0)
    assert ev.industry("A.US", ds[20])["industry"] is None


def test_asof_signal_ignores_future_report_prices_and_same_day_release():
    ev, ds = example()
    k = "A.US"
    ev.m.bars[k][ds[20]].update(close=10.8)
    ev.operating[k, "2025-09-30", ds[0]] = -5
    ev.bars["I.US"][ds[20]] = dict(close=11, volume=100)
    r = ev.at(k, ds[20])
    assert confirms(r) and not confirms(r, "operating")
    ev.statements[k].append(dict(published=ds[20], period_end="2025-12-31", profit=-1))
    ev.m.bars[k][ds[21]]["close"] = 4
    ev.at.cache_clear()
    assert ev.at(k, ds[20]) == r
    assert ev.at(k, ds[21])["fund"] is False
    assert not confirms(dict(r, volume=None))
    assert confirms(dict(r, volume=None), "two")


def test_delayed_returns_compare_same_exit_and_handle_split():
    ev, ds = example()
    m = ev.m
    m.split["A.US"][ds[2]] = 2
    for d in ds[2:]:
        m.bars["A.US"][d].update(close=5, open=5)
    m.bars["A.US"][ds[20]]["close"] = 6
    r = outcome(m, "A.US", ds[0], 10)
    assert r["hold"] and r["lost"] is None
    assert r["delayed"] == pytest.approx(20) == r["ret"]
    m.bars["A.US"][ds[1]]["close"] = 8
    assert outcome(m, "A.US", ds[0], 10)["lost"] == ds[1]
    assert outcome(m, "A.US", ds[-1], 10)["hold"] is None


def test_sample_cooldown_and_truncation():
    ev, ds = example()
    held = SimpleNamespace(marks={d:{"A.US":1} for d in ds[1:]})
    rows = list(sample(ev, held))
    assert [r["date"] for r in rows] == [ds[1], ds[21]]
    assert stats(rows)["n"] == 1 and stats(rows, "delayed")["n"] == 1
    assert stats(rows, "ret40")["median"] is None


def test_ledger_uses_snapshot_and_only_matching_trades():
    ev, ds = example()
    ledger = dict(ticker="A.US", quantity=100, snapshot=ds[1], conditional=150,
                  records=[dict(matched=False), dict(matched=True, date=ds[1], qty=100, price=10),
                           dict(matched=True, date=ds[2], qty=50, price=9)])
    assert ledger_check(ev, ledger)[1]["before"]["date"] == ds[1]
    ledger["conditional"] = 250
    with pytest.raises(ValueError):
        ledger_check(ev, ledger)


def test_entry_uses_only_prior_closes(monkeypatch):
    ev, ds = example()
    b = EntryBook.__new__(EntryBook)
    b.skip = ()
    b.m, b.day, b.ev, b.invalid_only, b.blocked = ev.m, ds[3], ev, True, []
    ev.signals["A.US"].pop(ds[2])
    monkeypatch.setattr(ProfitBook, "proposal", lambda *args:(1, 1, "entry"))
    ev.m.bars["A.US"][ds[3]]["close"] = 7
    assert b.proposal("A.US")[0] == 1
    ev.m.bars["A.US"][ds[2]]["close"] = 7
    assert b.proposal("A.US")[0] == 0
    b.skip = ("A.US",)
    assert b.proposal("A.US")[0] == 1


def test_d3_watch_requires_position_and_all_three_closes():
    ev, ds = example()
    b = RetestBook.__new__(RetestBook)
    b.ev, b.m, b.mode = ev, ev.m, None
    b.legacy = lambda *args:(10, 1, True, .3)
    b.marks = {d:{"A.US":1} for d in ds}
    assert not b._close("A.US", ds[2])[2]
    assert b._close("A.US", ds[3])[2]
    ev.m.bars["A.US"][ds[2]]["close"] = 7
    assert not b._close("A.US", ds[3])[2]
    assert not Filtered.allow_profit(SimpleNamespace(evidence=ev, mode="all", skip=(),
                                                     decisions=[], day=ds[4]), "A.US", ds[3])
