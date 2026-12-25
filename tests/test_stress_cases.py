"""跨时区、分拆、缺失观察日及同跌检验。"""
from datetime import date, timedelta

import pytest

from scripts.stress_cases import CN, _align, _returns, _snapshot, _stats


def test_ratios_use_split_day_and_exclude_outside_window():
    bars = [dict(date=d,close=x,volume=100) for d,x in [
        ("2025-12-31",100.),("2026-01-02",51.),("2026-01-05",52.),("2026-12-28",90.)]]
    changes = [dict(date="2026-01-02",before=1,after=2)]
    values = _returns(bars,changes)
    assert values==pytest.approx({"2026-01-02":.02,"2026-01-05":52./51.-1})


def test_no_price_filling_or_suspended_observations():
    bars = [dict(date=f"2026-01-0{i}",close=10+i,volume=int(i!=2)) for i in range(1,7)]
    bars[4]["suspended"] = True
    assert list(_returns(bars,[]))==["2026-01-04"]
    with pytest.raises(ValueError):
        _returns(bars[::-1],[])


def test_asian_dates_cannot_use_us_same_close_or_reuse_on_holidays():
    a = {"2026-01-02":0.,"2026-01-05":1.,"2026-01-06":2.,"2026-01-12":3.}
    b = {"2026-01-02":3.,"2026-01-06":4.}
    assert _align(a,b,True)==[("2026-01-05","2026-01-02",1.,3.)]
    assert _align(a,b)==[("2026-01-02","2026-01-02",0.,3.),("2026-01-06","2026-01-06",2.,4.)]


def test_rolling_uses_only_common_dates_and_counts_severe_moves():
    days = [(date(2026,1,1)+timedelta(days=i)).isoformat() for i in range(62)]
    x = {d:(-.035 if i%3==0 else .01) for i,d in enumerate(days)}
    y = {d:p*2 for d,p in x.items() if d!=days[0]}
    out = _stats({"a":x,"b":y},"a","b")
    assert out["n"]==61 and out["first"]==days[1]
    assert out["both"]==out["right_falls"]==out["left_falls"]==20
    for field in ("rho","last20","last60"):
        assert out[field]==pytest.approx(1.)
    with pytest.raises(ValueError):
        _stats({"a":x,"b":dict(list(y.items())[:59])},"a","b")


def test_snapshot_counts_unknown_symbols_by_label_without_imputing_nav():
    stock = dict(symbol=CN,qty=100,price=2.,value=200.,industry="a",name="甲")
    snap = dict(date="2026-02-02",holdings=[
        stock,dict(symbol=None,value=400.,industry="a",name="乙"),
        dict(symbol=None,value=800.,industry="b",name="丙")])
    result = _snapshot(snap)
    assert result["sector"]==600 and result["loss"]==60 and result["sector_weight"] is None
    assert _snapshot(dict(snap,nav=2000.))["sector_weight"]==.3
    stock["qty"]=300
    with pytest.raises(ValueError):
        _snapshot(snap)
