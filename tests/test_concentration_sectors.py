import json

import pytest

from scripts import concentration_sectors as cs


def classify(items):
    return cs.classify({k: dict(industry=v, proxy=None) for k, v in items.items()}, items)


def test_communications_chips_and_hardware():
    result = classify({
        "6869.HK": "光纤光缆与光通信（行业主题）",
        "AAOI.US": "光通信器件与光缆",
        "AAOZ.US": "反向ETF",
        "MU.US": "半导体存储器",
        "TSM.US": "晶圆制造与封装测试",
        "WDC.US": "服务器及数据存储",
        "LPTH.US": "红外光学与成像",
        "BRK.B.US": "保险与多元化控股",
    })
    assert result["06869.HK"]["industry"] == result["AAOI.US"]["industry"] == "光通信"
    assert result["AAOZ.US"]["underlying"] == "AAOI.US"
    assert result["TSM.US"]["industry"] == result["MU.US"]["industry"] == "半导体"
    assert result["WDC.US"]["industry"] != result["MU.US"]["industry"]
    assert result["LPTH.US"]["industry"] != "光通信"
    assert result["BRK.B.US"]["underlying"] == "BRK.B.US"


def test_opposing_sides_and_short_positions_never_net():
    mapping = classify({"NVDA.US": "芯片设计与制造", "NVD.US": "反向ETF", "NVDL.US": "杠杆ETF",
                        "SOXL.US": "杠杆ETF", "SOXS.US": "反向ETF"})
    assert mapping["NVD.US"]["direction"] == -1
    assert mapping["NVDL.US"]["direction"] == 1
    totals = cs.gross_exposure({"NVDA.US": -30, "NVD.US": 15, "NVDL.US": 15,
                                "SOXL.US": 5, "SOXS.US": 5}, mapping)
    assert totals["underlying"] == {"NVDA.US": 90, "INDEX:ICESEMIT": 30}
    assert totals["industry"] == {"半导体": 120}


def test_cross_market_issuer_and_flexible_leverage():
    mapping = classify({"7709.HK": "单股杠杆产品", "7747.HK": "单股杠杆产品",
                        "SKDD.US": "反向ETF", "AVS.US": "反向ETF"})
    assert mapping["07709.HK"]["underlying"] == mapping["SKDD.US"]["underlying"] == "000660.KR"
    assert mapping["07747.HK"]["underlying"] == "005930.KR"
    assert mapping["07709.HK"]["basis"] == "daily_target_ceiling"
    assert mapping["AVS.US"]["leverage"] == 1 and mapping["AVS.US"]["direction"] == -1
    assert cs.gross_exposure({"7709.HK": 1, "SKDD.US": 1}, mapping)["underlying"] == {"000660.KR": 4}


def test_index_do_not_assume_constituent_weights():
    mapping = classify({"3121.HK": "市场指数ETF", "TQQQ.US": "杠杆ETF", "SQQQ.US": "反向ETF"})
    assert all(item["kind"] == "index_etf" and not item["look_through"] for item in mapping.values())
    assert mapping["03121.HK"]["underlying"] == "INDEX:KOSPI200"
    assert cs.gross_exposure({"TQQQ.US": 2, "SQQQ.US": 2}, mapping)["underlying"] == {"INDEX:NDX": 12}


def test_product_sources_and_no_business_collision():
    assert sum(map(len, cs.GROUPS.values())) == len(cs.EQUITIES)
    assert all(base and abs(factor) in {1, 2, 3} and group in {*cs.GROUPS, "宽基指数"} and
               source.startswith("https://") for base, factor, group, source in cs.FUNDS.values())


@pytest.mark.parametrize("items", [
    {"FAKE.US": "未核实行业"},
    {"FAKE.US": "反向ETF"},
    {"6869.HK": "光纤光缆与光通信", "06869.HK": "光纤光缆与光通信"},
    {"AAOI.US": "半导体存储器", "AAOZ.US": "反向ETF"},
    {"UNK.US": ""},
])
def test_unknown_and_inconsistent_sources_stop(items):
    with pytest.raises(ValueError):
        classify(items)


def test_universe_must_match_and_cash_is_not_a_stock():
    with pytest.raises(ValueError):
        cs.classify({"ABC.US": {"industry": "制药"}}, {"XYZ.US": []})
    with pytest.raises(ValueError):
        cs.canonical("FUND.MMF")


def test_write_once_and_reject_duplicate_json_keys(tmp_path):
    path = tmp_path / "sector_map.json"
    path.write_text('{"MU.US":{},"MU.US":{}}', encoding="utf-8")
    (tmp_path / "bars.json").write_text('{"MU.US":[]}', encoding="utf-8")
    with pytest.raises(ValueError):
        cs.write_snapshot(tmp_path)
    path.write_text(json.dumps({"MU.US": {"industry": "半导体存储器"}}), encoding="utf-8")
    assert cs.write_snapshot(tmp_path)["symbols"] == 1
    with pytest.raises(FileExistsError):
        cs.write_snapshot(tmp_path)
