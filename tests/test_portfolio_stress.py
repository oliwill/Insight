"""仅合成数据。检查同一仓位不会在多个风险组内重复计入、触发或卖出。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from backtest.portfolio_stress import Factors, PROXIES, Stress, pearson, proxy_vote, shock
from scripts.replay_stress import scenarios


def test_regime_is_adjusted_and_has_no_same_day_close():
    d = [f"{i:03d}" for i in range(55)]
    rows = [dict(date=k,close=300. if i<50 else 101.) for i,k in enumerate(d)]
    rows[-1]["close"] = .01
    assert proxy_vote(rows,d[51],{d[50]:3})==0
    assert proxy_vote(rows,d[51])==2
    assert proxy_vote(rows,d[-1],{d[50]:3})==0
    assert proxy_vote(rows,d[1])==1


def test_volume_and_splits_do_not_create_false_edges():
    names = ("a","b","c")
    days = [f"{i:03d}" for i in range(60)]
    bars = {k:{d:dict(close=30+i%5,volume=1) for i,d in enumerate(days)} for k in names}
    for day in days[3:]:
        bars["a"][day]["close"] /= 2
    bars["b"][days[9]]["volume"]=0
    m = SimpleNamespace(bars=bars,dates=days,split=dict(a={days[3]:2},b={},c={}))
    labels = {k:dict(industry="test") for k in names}
    f = Factors(m,labels,{k:[] for k in PROXIES},{k:[] for k in PROXIES})
    assert days[9] not in f.returns["b"] and days[10] not in f.returns["b"]
    assert f.corr(days[37],"a","b",40)==pytest.approx(1)
    assert f.corr(days[24],"a","b",40) is None
    # 只采集目标日前数据。
    f.returns["b"][days[37]] = -30
    assert f._corr(days[37],"a","b",40)==pytest.approx(1)


def test_direct_clusters_do_not_chain_through_indirect_links():
    f = object.__new__(Factors)
    f.corr = lambda d,a,b,w: .9 if (a,b) in [("a","b"),("b","c"),("c","d")] else .1
    groups = f.groups("d","abcd",Stress(theme=False))
    assert ("a","b","c") in groups and ("b","c","d") in groups
    assert ("a","b","c","d") not in groups


def test_correlations_require_information():
    assert pearson([1,2],[1,2],3) is None
    assert pearson([1,1],[1,2],2) is None
    assert pearson([1,2],[2,1],2)==pytest.approx(-1)


def test_inverse_product_and_overlapping_buckets():
    mapping = dict(a=dict(leverage=1,direction=1,industry="X"),
                   b=dict(leverage=3,direction=-1,industry="Y"),
                   c=dict(leverage=1,direction=1,industry="X"))
    result = shock(dict(a=.1,b=.1,c=.1),mapping,{("a","b"):"AB",("b","c"):"BC"})
    assert result["shock"]==pytest.approx(.025)
    assert result["down"]==pytest.approx(-.005)
    assert result["group"]==pytest.approx(.4)
    assert result["combined"]==pytest.approx(.043)
    assert shock({},mapping,{})["group"]==0.


@pytest.mark.parametrize("change",[dict(window=1),dict(threshold=1.1),dict(stocks=(1.5,.7,.6)),
                                   dict(buckets=(.30,.20,.25)),dict(cap=(.2,.1))])
def test_invalid_inputs(change):
    with pytest.raises(ValueError):
        replace(Stress(),**change)


def test_paired_experiments_are_identifiable():
    specs = list(scenarios())
    assert len({k for k,*_ in specs})==len(specs)
    assert len({n for _,n,*_ in specs})==len(specs)
    assert {s[-1] for s in specs}>={"actual","gate","capital","slowEx","slowCost"}
