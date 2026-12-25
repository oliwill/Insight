"""独立的 Insight 资金 MCP 入口。仅连接启动时指定的服务，读取与试算。"""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx


ACCOUNTS = ("longbridge", "ashare")
CURRENCIES = ("CNY", "HKD", "USD")
RISK_KEYS = ("stop", "budget", "lot", "held_qty", "held_cost", "peak_profit", "protection")
LIMITS = "stock_limit debt_limit excess stock_value debt"
SYMBOL = r"(?:[A-Z][A-Z0-9.-]{0,13}\.US|[0-9]{5}\.HK|(?:SH|SZ)[0-9]{6})"


class FundsError(ValueError):
    """仅向客户端提供固定错误消息，不回显敏感请求或响应。"""


def _origin(value):
    try:
        parts = urlsplit(value)
        valid = bool(parts.hostname) and parts.port != 0 and parts.username is None
        valid &= not re.search(r"[\s\\%?#\x00-\x1f]", value) and parts.path in ("", "/")
        valid &= parts.scheme == "https" or (
            parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")
        )
        if valid:
            return str(httpx.URL(value)).rstrip("/")
    except (ValueError, httpx.InvalidURL):
        pass
    raise FundsError("请使用私有服务的 HTTPS 根地址，HTTP 仅允许本机回环地址")


def _token(path):
    try:
        file = Path(path).expanduser().resolve(strict=True)
        if not file.is_file() or file.name.lower().startswith(".env") or file.stat().st_size > 8192:
            raise FundsError("请指定独立的只读令牌文件")
        value = file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError, RuntimeError):
        raise FundsError("无法读取只读令牌文件") from None
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value):
        raise FundsError("只读令牌文件应仅包含一条令牌")
    return value


def _check(condition):
    if not condition:
        raise FundsError("资金服务返回的数据不完整，请在 Web 核对")


def _numbers(record, names):
    """仅选取已知数值字段，保留服务端十进制字符串精度。"""
    result = {}
    for key in names.split():
        value = record.get(key)
        if value is not None:
            _check(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?", str(value)))
            result[key] = value
    return result


def _symbol(record):
    symbol = record["symbol"]
    _check(re.fullmatch(SYMBOL, symbol))
    return symbol


def _plan(record):
    _check(record["currency"] in CURRENCIES and record["relation"] in ("cumulative", "exclusive"))
    result = {
        "symbol": _symbol(record), "currency": record["currency"], "relation": record["relation"],
        "review": bool(record["review"]),
        "batches": [_numbers(b, "price qty") for b in record["batches"]],
        **_numbers(record, "target reserved unfilled gap amount fees"),
    }
    _check("target" in result and "reserved" in result)
    if record.get("risk") is not None:
        params = record["risk"]
        mode = params.get("mode", "planned")
        _check(mode in ("planned", "profit"))
        result["risk"] = {"mode": mode, **_numbers(params, " ".join(RISK_KEYS))}
    return result


def _state(account, data):
    _check(data["status"] in ("ready", "stale", "failed", "missing"))
    _check(type(data["revision"]) is int and data["revision"] >= 0)
    result = {
        "status": data["status"], "revision": data["revision"],
        "plans": [_plan(plan) for plan in data["plans"]], "snapshot": None,
    }
    snap = data["snapshot"]
    if snap is None:
        _check(data["status"] in ("missing", "failed") and not result["plans"])
        return result
    _check(snap["account"] == account and snap["currency"] in CURRENCIES)
    timestamp = datetime.fromisoformat(snap["as_of"])
    _check(timestamp.tzinfo is not None)
    result["snapshot"] = {
        "currency": snap["currency"], "as_of": timestamp.isoformat(),
        **_numbers(snap, "net_assets available_cash frozen_cash market_value financing"),
        "cash": _numbers(snap["cash"], " ".join(CURRENCIES)),
        "fx": _numbers(snap["fx"], " ".join(CURRENCIES)),
        "positions": [
            {"symbol": _symbol(pos), **_numbers(pos, "quantity market_value")}
            for pos in snap["positions"]
        ],
    }
    result.update(_numbers(data, "reserved free"), limits=_numbers(data["limits"], LIMITS),
                  committed=_numbers(data["committed"], LIMITS))
    return result


def _preview(data):
    # 服务端的自由文本、订单/成交编号、历史事件、账户标识均不外传。
    _check(isinstance(data["blocked"], list) and type(data["can_confirm"]) is bool)
    # 仅转述已知阻断类型，避免将服务端自由文本传入对话。
    reasons = {
        "来源过期": "账户数据待核对", "请先处理净资产": "账户已超限或净资产无效",
        "超过你输入": "风险预算或利润保护不足", "多笔委托": "互斥买点可能同时成交",
        "其他预留": "预留待复核", "预计回款": "预计回款或融资尚未落实",
        "仍有未落实": "资金来源不足", "所有预留": "计划同时执行会超限",
    }
    result = {
        "plan": _plan(data["plan"]), "after": _numbers(data["after"], LIMITS),
        "can_confirm_in_web": data["can_confirm"], "blocked_count": len(data["blocked"]),
        "blocked": [next((v for k, v in reasons.items() if message.startswith(k)), "请在 Web 核对")
                    for message in data["blocked"]],
        **_numbers(data, "available overlap before_gap gap transfer remaining"),
    }
    if data.get("risk") is not None:
        risk = data["risk"]
        result["risk"] = {
            **_numbers(risk, "held_exit_profit peak_profit protected_profit additional_risk "
                      "required_cash adjusted_cash planned_loss planned_loss_with_fees "
                      "exit_profit risk_left risk_shortfall"),
            "within_budget": bool(risk["within_budget"]),
            "batches": [_numbers(b, "price qty allowed_qty cash risk") for b in risk["batches"]],
        }
    return result


class FundsClient:
    def __init__(self, base_url, token_file, *, transport=None):
        self._base = _origin(base_url)
        self._token_file = token_file
        self._transport = transport

    def _request(self, path, project, body=None, *, allow_missing=False):
        token = _token(self._token_file)
        headers = {"X-Insight": "funds", "Authorization": f"Bearer {token}"}
        try:
            with httpx.Client(transport=self._transport, trust_env=False, timeout=15,
                              follow_redirects=False, headers=headers) as client:
                url = self._base + path
                response = client.get(url) if body is None else client.post(url, json=body)
                if allow_missing and response.status_code == 404:
                    return None
                if response.status_code == 409:
                    raise FundsError("计划或账户版本已变化，请重新读取后试算")
                if response.status_code != 200:
                    raise FundsError(f"资金服务请求未成功，HTTP {response.status_code}，请在 Web 核对")
                result = project(response.json())
                _check(token not in json.dumps(result, ensure_ascii=False, allow_nan=False))
                return result
        except FundsError:
            raise
        except httpx.HTTPError:
            raise FundsError("资金服务连接失败，请检查服务地址和网络") from None
        except (TypeError, KeyError, AttributeError, ValueError, OverflowError, RecursionError):
            raise FundsError("资金数据格式异常，请在 Web 核对") from None

    def get_state(self, account=None):
        if account is not None and account not in ACCOUNTS:
            raise FundsError("请选择长桥或 A 股")
        keys = (account,) if account else ACCOUNTS
        return self._request("/funds/state", lambda data: {k: _state(k, data[k]) for k in keys})

    def get_versions(self, account, *, after=0, limit=100):
        """仅供归档使用。旧服务首次请求 404 返回 None，不掩盖其他失败。"""
        if account not in ACCOUNTS or type(after) is not int or after < 0:
            raise FundsError("请核对账户和版本游标")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise FundsError("单页应读取 1 至 100 个版本")

        def project(data):
            _check(type(data["more"]) is bool and isinstance(data["versions"], list))
            versions = data["versions"]
            _check(len(versions) <= limit and (versions or not data["more"]))
            rows = [_state(account, v) for v in versions]
            if any(row["revision"] != i for i, row in enumerate(rows, start=after + 1)):
                raise FundsError("账户版本重复或不连续，请在 Web 核对后重试")
            return {"versions": rows, "more": data["more"]}

        return self._request(f"/funds/{account}/versions?after={after}&limit={limit}",
                             project, allow_missing=after == 0)

    def preview(self, account, plan):
        if account not in ACCOUNTS:
            raise FundsError("请选择长桥或 A 股")
        return self._request(f"/funds/{account}/plans/preview", _preview, plan)


def _schema(properties, *required):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def make_server(client):
    from mcp.server import Server
    from mcp.types import TextContent, Tool

    account = {"type": "string", "enum": list(ACCOUNTS)}
    number = {"type": ["string", "number"]}
    risk = _schema({
        **dict.fromkeys(RISK_KEYS, number),
        "mode": {"type": "string", "enum": ["planned", "profit"]},
    }, "stop", "budget")
    plan = _schema({
        "symbol": {"type": "string", "pattern": "^" + SYMBOL + "$"},
        "revision": {"type": "integer", "minimum": 0},
        "relation": {"type": "string", "enum": ["cumulative", "exclusive"]},
        "batches": {"type": "array", "maxItems": 20, "items": _schema(
            {"price": number, "qty": {"type": "integer", "minimum": 1}}, "price", "qty")},
        "risk": risk, "amount": number, "fees": number, "transfer": number, "borrow": number,
        "sale": number, "from_symbol": {"type": "string"}, "sale_symbol": {"type": "string"},
    }, "symbol", "relation", "revision")
    server = Server("insight-funds")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(name="funds_state", description="查看一个账户的已确认资金和计划。关注状态和数据时点。",
                 inputSchema=_schema({"account": account}, "account")),
            Tool(name="preview_plan", description=(
                "仅按用户给定的金额 amount 或批次 batches 试算。先读取当前 revision。"
                "价格、费用和风险使用交易币种，调入、融资和卖出回款使用账户本位币。"
                "未关联挂单，若有在途委托请在 Web 核对。仅供假设比较，无法保存或交易。"),
                inputSchema=_schema({"account": account, "plan": plan}, "account", "plan")),
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name == "funds_state":
            result = await asyncio.to_thread(client.get_state, arguments["account"])
        elif name == "preview_plan":
            result = await asyncio.to_thread(client.preview, arguments["account"], arguments["plan"])
        else:
            raise FundsError("仅支持查看资金和试算")
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))]

    return server


def add_connection_args(parser):
    parser.add_argument("--base-url", required=True, help="Insight 私有 HTTPS 根地址或本机回环地址")
    parser.add_argument("--token-file", required=True, type=Path, help="资金只读令牌文件路径")


async def _run(client):
    from mcp.server.stdio import stdio_server
    server = make_server(client)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    add_connection_args(parser)
    args = parser.parse_args()
    try:
        asyncio.run(_run(FundsClient(args.base_url, args.token_file)))
    except FundsError as exc:
        parser.error(str(exc))
