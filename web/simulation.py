"""本地回放视图，独立 HTML 导出和登录页共用一份模板。"""

from datetime import date
from decimal import Decimal
from math import isfinite
from pathlib import Path
from secrets import token_urlsafe

from jinja2 import Environment, FileSystemLoader


FRONTEND = Path(__file__).resolve().parent / "frontend"
_VIEW = Environment(loader=FileSystemLoader(FRONTEND / "templates"), autoescape=True)
_VIEW.policies["json.dumps_kwargs"] = {"sort_keys": True, "allow_nan": False}
_CASE_SYMBOLS = ("06869.HK", "MU.US")
_CASE_STATES = ("观察", "突破", "延续", "回调", "修复", "警戒", "结束")
_PRICES = ("close", "ma20", "ma50", "support")
_STOPS = ("core_stop", "partial_stop")
_OPTIONAL_PRICES = _STOPS + ("weekly",)
_CASE_FIELDS = {
    "trend": _PRICES + ("state",),
    "holding": ("open", "low", "close") + _STOPS,
    "reentry": ("open", "close", "ma20", "ma50"),
    "sleeves": ("open", "close", "ma50", "weekly"),
}
_SHARES = ("actual", "prior", "current")
_COMPARISON_FIELDS = ("symbol", "date", "fund", "sector", "volume", "hold", "after")
_COMPARISON_LABELS = {
    "breakout": "突破案例", "allocation": "首仓案例",
    "concentration": "集中度比较", "utilization": "资金使用对照", "holding": "底仓管理对照",
    "reentry": "主动买回对照", "sleeves": "分仓管理对照",
}


def simulation_policy(nonce):
    return (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'none'; form-action 'none'; base-uri 'none'")


def _validate_cases(cases, start, end, fields):
    """仅接纳指定标的逐日价格、状态和三组股数，市场之间无需共用交易日。"""
    seen = set()
    for item in cases:
        symbol = item["symbol"]
        if symbol not in _CASE_SYMBOLS or symbol in seen:
            raise ValueError("个股案例标的无效或重复")
        seen.add(symbol)
        days = item["dates"]
        if not isinstance(days, list) or not 2 <= len(days) <= 10000 or any(
            not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
            or not start <= day <= end or (i and days[i - 1] >= day)
            for i, day in enumerate(days)
        ):
            raise ValueError("个股日期须在回放区间内严格递增")
        for key in fields:
            values = item[key]
            if not isinstance(values, list) or len(values) != len(days):
                raise ValueError("个股序列与交易日长度不一致")
            if key == "state":
                if any(value not in _CASE_STATES for value in values):
                    raise ValueError("个股趋势状态无效")
            elif any(type(x) not in (float, int) or not 0 <= x <= 1e8 or not isfinite(x)
                     or (key not in _SHARES and x == 0)
                     for x in values if x is not None or key not in _OPTIONAL_PRICES):
                raise ValueError("个股价格或股数无效")


def _report_fields(report):
    """白名单限制离线页的底层 JSON，禁止将其他持仓、金额等附带字段打包进页面。"""
    def clean(value):
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if value is None or isinstance(value, (bool, str, int, float)):
            return value
        raise ValueError("仅支持脱敏回放字段")

    def subset(obj, keys):
        return {key: clean(obj.get(key)) for key in keys}

    result = subset(report, ("title", "start", "end", "currency", "dates", "coverage", "assumptions", "findings"))
    if report.get("kind") in ("profit", "trend", *_COMPARISON_LABELS):
        result["kind"] = report["kind"]
    if result.get("kind") in _COMPARISON_LABELS:
        rows = report.get("comparisons", [])
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not all(
                isinstance(row.get(k), str) and row[k].strip() and len(row[k]) < 4000
                for k in _COMPARISON_FIELDS
            ) for row in rows
        ):
            label = _COMPARISON_LABELS[result["kind"]]
            raise ValueError(f"{label}的七个字段均须为非空文本")
        result["comparisons"] = [subset(row, _COMPARISON_FIELDS) for row in rows]
    if result.get("kind") in _CASE_FIELDS:
        cases = report.get("cases", [])
        if not isinstance(cases, list) or not all(isinstance(c, dict) for c in cases):
            raise ValueError("个股案例须为列表")
        fields = _CASE_FIELDS[result["kind"]] + _SHARES
        keys = ("symbol", "dates") + fields
        result["cases"] = [subset(c, keys) for c in cases]
        _validate_cases(result["cases"], result["start"], result["end"], fields)
    fields = ("name", "total_return", "max_drawdown")
    result["series"] = [subset(s, fields + ("id", "returns", "drawdowns", "peak", "trough",
                                             "description", "turnover")) for s in report["series"]]
    result["sensitivity"] = [subset(s, fields + ("returns", "drawdowns", "peak", "trough",
                                                  "turnover", "avg_count", "avg_weight"))
                             for s in report["sensitivity"]]
    return result


def render_simulation(report=None, *, nonce=None):
    """默认不包含用户数据，传入汇总报告时生成无需联网的自包含 HTML 字符串。"""
    nonce = nonce or token_urlsafe(24)
    return _VIEW.get_template("simulation.html").render(
        nonce=nonce, policy=simulation_policy(nonce),
        css=(FRONTEND / "static/simulation.css").read_text(encoding="utf-8"),
        js=(FRONTEND / "static/simulation.js").read_text(encoding="utf-8"),
        report=_report_fields(report) if report is not None else None,
    )
