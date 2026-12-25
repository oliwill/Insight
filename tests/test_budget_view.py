"""动态风险页只导出逐日比例，并保留原交易无法估算风险的空值。"""

import json
import re

import pytest

from web.budget_view import render


def sample():
    rows = []
    for i, key in enumerate(("actual", "gate", "force", "dynamic")):
        rows.append(dict(
            key=key, name="原交易" if not i else "情景 " + key,
            returns=[0, -i, 0, i], drawdowns=[0, -i, 0, 0],
            principal=[None, 2., 1., 1.5] if i else None,
            giveback=[0, 1., 4., 1.] if i else [None]*4,
            reserved=[0, 0., 1., 1.] if i else None,
            new=[None, 0., 0.5, 0.] if i else None,
            cuts=[None, 0, 0, 1] if i else None, holdings="PRIVATE-HOLDINGS",
        ))
    return dict(dates=["2025-12-31", "2026-01-02", "2026-01-05", "2026-01-06"],
                series=rows, orders=["PRIVATE-ORDERS"])


def test_only_numeric_series_and_escaped_labels():
    data = sample()
    data["series"][-1]["name"] = "</script><script>bad()</script>"
    page = render(data)
    report = json.loads(re.search(r'id="budget-data" type="application/json">(.*?)</script>', page).group(1))
    assert set(report) == {"series", "dates"}
    assert report["series"][-1]["name"] == data["series"][-1]["name"]
    assert report["series"][0]["principal"] == [None]*4
    assert report["series"][-1]["new"] == [None, 0, .5, 0]
    assert "PRIVATE-" not in page and "<script>bad()" not in page
    assert "connect-src 'none'" in page and "innerHTML" not in page
    assert 'id="scenario"' in page and 'id="stack"' in page


@pytest.mark.parametrize("key,value", [
    ("principal", [0, 1, {}, 0]), ("returns", [0, None, 0, 0]),
    ("drawdowns", [0, 0, float("inf"), 0]), ("giveback", [0, 1, 2]),
    ("new", [0, True, 1, 0]), ("cuts", [0, 0, 0, .5]),
    ("name", "C:/hidden/path"), ("key", "gate"), ("key", "other"),
])
def test_invalid_budget_series(key, value):
    data = sample()
    data["series"][-1][key] = value
    with pytest.raises(ValueError):
        render(data)


def test_duplicate_dates():
    data = sample()
    data["dates"][-1] = data["dates"][0]
    with pytest.raises(ValueError):
        render(data)
