"""压力图的白名单、曲线长度和市场环境必须在导出前核对。"""

import json
import re

import pytest

from web.stress_view import render


def sample():
    rows = [
        dict(key=key, name="情景 "+key, account="PRIVATE", nav=[1, 2, 3, 4],
             returns=[0, 1, -i, i], drawdowns=[0, 0, -i, 0],
             shock=[None, 9, 7, 5], group=[None, 45, 38, 32],
             stock=[None, 119, 80, 70], debt=[None, 19, 0, 0],
             cash=[None, -19, 20, 30], cuts=[None, 1, 0, 0],
             regime=[None, "防守", "谨慎", "常态"])
        for i, key in enumerate(("actual", "gate", "base", "dynamic"))
    ]
    return dict(dates=["2025-12-31", "2026-01-02", "2026-01-05", "2026-01-06"],
                series=rows, orders="PRIVATE")


def test_embedded_risk_ratios_and_policy():
    data = sample()
    data["series"][0]["name"] = "</script><script>alert(1)</script>"
    page = render(data)
    row = json.loads(re.search(r'id="stress-data" type="application/json">(.*?)</script>', page).group(1))
    assert set(row) == {"dates", "series"}
    assert set(row["series"][0]) == {
        "key", "name", "returns", "drawdowns", "shock", "group",
        "stock", "debt", "cash", "cuts", "regime",
    }
    assert row["series"][0]["cash"] == [None, -19, 20, 30]
    assert row["series"][0]["name"] == data["series"][0]["name"]
    assert "PRIVATE" not in page and "<script>alert" not in page
    assert "connect-src 'none'" in page and "innerHTML" not in page
    assert 'id="scenario"' in page and 'id="states"' in page
    assert page != render(data)


@pytest.mark.parametrize("key,values", [
    ("regime", [None, "防守", "谨慎", "未知"]),
    ("cuts", [0, 1, 0, .5]), ("stock", [0, 1, 1, False]),
    ("cash", [0, None, 0, 1]), ("returns", [None, 1, 5, 9]),
    ("shock", [0, -1, 0, 0]), ("debt", [None, 2, 0, -5]),
    ("group", [0, 1, 2, float("nan")]), ("drawdowns", [0]),
    ("key", "base"), ("key", "unknown"), ("key", "private/key"),
    ("name", "C:/Users/private"), ("name", "/Users/private/path"),
])
def test_reject_wrong_or_sensitive_payload(key, values):
    data = sample()
    data["series"][-1][key] = values
    with pytest.raises(ValueError):
        render(data)


def test_reject_unordered_dates():
    data = sample()
    data["dates"].reverse()
    with pytest.raises(ValueError):
        render(data)
