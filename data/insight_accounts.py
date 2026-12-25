"""券商账户快照。只读采集，不使用研究自选或历史余额替代失败的请求。"""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

import requests

from data.manager import DataManager


class SourceError(ValueError):
    """缺失、矛盾或过期的凭据和账目均不得发布为可信快照。"""


def _require(ok, message):
    if not ok:
        raise SourceError(message)


def _id(value):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= 128, "缺少可核对的标识")
    return value.strip()


def _num(value, *, signed=False):
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise SourceError("缺少有效的金额或股数") from None
    _require(d.is_finite() and d.copy_abs() < Decimal("1e14")
             and d.as_tuple().exponent >= -16 and (signed or d >= 0), "数值不在支持范围内")
    return d


def _money(d):
    return str(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _time(value):
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise SourceError("请提供带时区的 ISO 8601 时间") from None
    _require(t.tzinfo is not None, "时间缺少时区")
    return t.astimezone(timezone.utc)


def _unix(value):
    try:
        return datetime.fromtimestamp(int(value), timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        raise SourceError("无效的券商时间戳") from None


def _rows(data, key):
    rows = data.get(key) if isinstance(data, dict) else None
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows),
             f"缺少 {key} 清单，不能按空仓或无记录处理")
    return rows


def _symbol(value, *, cn=False):
    value = _id(value).upper()
    if cn:
        _require(re.fullmatch(r"(?:SH|SZ)\d{6}|\d{6}\.(?:SH|SZ)|[036]\d{5}", value),
                 "A 股代码应为沪深代码，其他品种请明确市场")
    else:
        _require(re.fullmatch(r"[A-Z][A-Z0-9.-]*\.US|\d{1,5}\.HK", value), "仅支持港美股票多头")
        if value.endswith(".HK"):
            value = value[:-3].zfill(5) + ".HK"
    return DataManager.normalize_symbol(value)


def _index(rows, key):
    result = {}
    for row in rows:
        code = _id(row.get(key))
        _require(code not in result or result[code] == row, "同一标识出现相互矛盾的记录")
        result[code] = row
    return result


def _totals(rows, field):
    return sum((_num(row[field]) for row in rows), Decimal(0))


def _source_time(evidence, account_ref, now):
    _require(evidence.get("account_ref") == _id(account_ref), "来源与指定账户不符")
    as_of = _time(evidence.get("as_of"))
    _require(as_of <= now, "资料时间晚于采集时间")
    return as_of


class LongbridgeReader:
    """只访问固定的账户查询和行情查询接口。token 由外部只读授权服务提供。"""

    _HOST = "https://openapi.longbridge.com"
    _GET = frozenset({
        "/v1/asset/account", "/v1/asset/stock", "/v1/asset/exchange_rates", "/v1/asset/cashflow",
        "/v1/trade/order/today", "/v1/trade/execution/today",
    })
    _QUOTE = "/v1/quote/quotes"

    def __init__(self, grant, account_ref):
        _require(grant.get("account_ref") == _id(account_ref), "授权与指定账户不符")
        _require(str(grant.get("token_type")).lower() == "bearer", "只接受 OAuth Bearer 授权")
        scopes = str(grant.get("scope", "")).split()
        _require(set(scopes) == {"account.read", "trade.read"}, "须仅授权 account.read 和 trade.read")
        token = grant.get("access_token")
        _require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token),
                 "OAuth 凭据缺失或格式错误")
        self._token = token
        self.account_ref = account_ref

    def _query(self, path, *, params=None, symbols=None):
        quote = symbols is not None
        _require(path == self._QUOTE if quote else path in self._GET, "仅允许查询账户和行情")
        try:
            with requests.Session() as session:
                session.trust_env = False  # 避免 .netrc 覆盖 OAuth 请求头
                response = session.request(
                    "POST" if quote else "GET", self._HOST + path,
                    headers={"Authorization": "Bearer " + self._token, "Accept": "application/json"},
                    params=params, json={"symbol": symbols} if quote else None,
                    timeout=(5, 15), allow_redirects=False,
                )
                _require(response.status_code == 200, f"长桥只读查询失败 HTTP {response.status_code}")
                obj = response.json(parse_float=Decimal)
        except (requests.RequestException, ValueError) as exc:
            if isinstance(exc, SourceError):
                raise
            raise SourceError("长桥只读接口无法访问或响应异常") from None
        _require(isinstance(obj, dict) and type(obj.get("code")) is int and obj["code"] == 0
                 and isinstance(obj.get("data"), dict),
                 "长桥未返回成功数据，请核对授权与可用范围")
        return obj["data"]

    def fetch(self, evidence, *, now=None):
        """净资产、分币种现金、持仓、行情和当日委托成交。补证时间不能被轮询刷新。"""
        start = now or datetime.now(timezone.utc)
        as_of = _source_time(evidence, self.account_ref, start)
        _require((start - as_of).total_seconds() <= 300, "融资及委托凭据已超过五分钟，请重新核实")
        base = evidence.get("currency")
        _require(base in ("HKD", "USD"), "长桥本位币请指定 HKD 或 USD")
        first = self._query("/v1/trade/order/today")
        accounts = _rows(self._query("/v1/asset/account", params={"currency": base}), "list")
        _require(len(accounts) == 1 and accounts[0].get("currency") == base, "账户或币种不唯一")
        channels = _rows(self._query("/v1/asset/stock"), "list")
        stocks = [s for channel in channels for s in _rows(channel, "stock_info")]
        rates = _rows(self._query("/v1/asset/exchange_rates", params={"base": base}), "exchanges")
        fx = {base: Decimal(1)}
        for row in rates:
            if row.get("base_currency") != base or row.get("other_currency") not in {"HKD", "USD", "CNY"}:
                continue
            code = _id(row.get("other_currency"))
            average = _num(row.get("average_rate")).quantize(Decimal("0.0000000001"))
            _require(average > 0 and fx.get(code, average) == average, "汇率缺失或冲突")
            fx[code] = average

        def rate(code):
            _require(code in fx, "缺少折算本位币所需的汇率")
            return fx[code]

        cash, deficit = {}, Decimal(0)
        for c in _rows(accounts[0], "cash_infos"):
            code = _id(c.get("currency"))
            _require(code not in cash, "现金明细存在重复币种")
            available = _num(c.get("available_cash"), signed=True)
            frozen = _num(c.get("frozen_cash"))
            if code not in fx and not available and not frozen:
                continue
            deficit += max(Decimal(0), -available) * rate(code)
            cash[code] = {
                "available_cash": _money(max(Decimal(0), available) * rate(code)),
                "frozen_cash": _money(frozen * rate(code)),
            }
        _require(cash, "缺少分币种现金明细")
        financing = _num(evidence.get("financing"))
        _require(Decimal(_money(deficit)) <= financing,
                 "币种现金缺口大于核实的融资，当前口径无法确认")

        quotes = {}
        if stocks:
            symbols = [_id(s.get("symbol")) for s in stocks]
            _require(len(symbols) <= 500, "持仓超出单次行情查询范围")
            for q in _rows(self._query(self._QUOTE, symbols=symbols), "secu_quote"):
                code = _symbol(q.get("symbol"))
                _require(code not in quotes, "存在重复行情")
                quotes[code] = q
        positions = []
        for s in stocks:
            code = _symbol(s.get("symbol"))
            _require(code in quotes, "缺少持仓行情，不能用成本价替代")
            q = quotes.pop(code)
            quantity, price = _num(s.get("quantity")), _num(q.get("last_done"))
            _require(price > 0 and quantity > 0, "缺少有效持仓数量或行情")
            market_time = _unix(q.get("timestamp"))
            _require(market_time.timestamp() > 0, "持仓报价缺少有效时间")
            currency = _id(s.get("currency"))
            position = {
                "symbol": code, "name": _id(s.get("symbol_name")), "quantity": str(quantity),
                "currency": currency, "market_value": _money(quantity * price * rate(currency)),
                "quote_as_of": market_time.isoformat(),
            }
            if s.get("available_quantity") is not None:
                sellable = _num(s["available_quantity"])
                _require(sellable <= quantity, "可卖数量超过持仓")
                position["available_quantity"] = str(sellable)
            positions.append(position)
        executions = _rows(self._query("/v1/trade/execution/today"), "trades")
        cash_flows = self._flows(as_of, rate)
        orders = _index(_rows(self._query("/v1/trade/order/today"), "orders"), "order_id")
        _require(orders == _index(_rows(first, "orders"), "order_id"), "采集期间委托发生变化，请重新核实")
        latest = now or datetime.now(timezone.utc)
        _require((latest - as_of).total_seconds() <= 300, "采集超时，补充凭据需更新")
        _require(all(_time(p["quote_as_of"]) <= latest for p in positions), "行情时间晚于采集时间")
        open_orders, fills = _longbridge_orders(orders, executions, rate, evidence, as_of)
        frozen = _totals(cash.values(), "frozen_cash")
        _require(_totals(open_orders, "frozen") <= frozen, "逐单冻结超过账户冻结金额")
        return {
            "account": "longbridge", "source": "longbridge", "currency": base,
            "as_of": as_of.isoformat(), "net_assets": _money(_num(accounts[0].get("net_assets"))),
            "available_cash": _money(_totals(cash.values(), "available_cash")),
            "frozen_cash": _money(frozen), "financing": _money(financing),
            "market_value": _money(_totals(positions, "market_value")),
            "positions": positions, "orders": open_orders, "fills": fills, "cash_flows": cash_flows,
            "fx": {code: str(value) for code, value in fx.items()},
            "cash_by_currency": cash,
        }

    def _flows(self, as_of, rate):
        # 仅供核对，不从余额再次扣减。流水接口没有逐笔唯一 ID，不能据相同金额合并。
        end = int(as_of.timestamp())
        params = {"start_time": end - 86400, "end_time": end, "size": 10000, "page": 1}
        items = _rows(self._query("/v1/asset/cashflow", params=params), "list")
        _require(len(items) < params["size"], "资金流水可能截断，须核对完整性")
        flows = []
        for item in items:
            stamp = _unix(item.get("business_time"))
            direction = str(item.get("direction"))
            _require(direction in {"1", "2"} and end - 86400 <= stamp.timestamp() <= end,
                     "资金流水方向或时间异常")
            value = _num(item.get("balance"), signed=True) * rate(item.get("currency"))
            flows.append({
                "name": _id(item.get("transaction_flow_name")), "as_of": stamp.isoformat(),
                "balance": _money(value), "direction": "out" if direction == "1" else "in",
            })
        return flows


_CLOSED = {"FilledStatus", "CanceledStatus", "PartialWithdrawal", "ExpiredStatus", "RejectedStatus"}
_PENDING = {
    "NotReported", "ReplacedNotReported", "ProtectedNotReported", "VarietiesNotReported",
    "DelayedNotReported", "WaitToNew", "NewStatus", "WaitToReplace", "PendingReplaceStatus",
    "ReplacedStatus", "PartialFilledStatus", "WaitToCancel", "PendingCancelStatus",
}


def _longbridge_orders(orders, executions, rate, evidence, as_of):
    frozen = evidence.get("frozen_by_order")
    _require(isinstance(frozen, dict), "缺少未完成买单的逐单冻结确认")
    opened, fills, unverified = [], [], set(frozen)
    for ref, r in orders.items():
        status, side = r.get("status"), r.get("side")
        _require(side in ("Buy", "Sell") and status in _CLOSED | _PENDING, "委托方向或状态不明")
        _require(not r.get("attached_orders"), "存在附加委托，须先核对全部委托")
        updated_at = _unix(r.get("updated_at"))
        _require(0 < updated_at.timestamp() and updated_at <= as_of, "委托时间无效或晚于补充凭据，须更新补证")
        if status in _CLOSED:
            continue
        quantity, executed = _num(r.get("quantity")), _num(r.get("executed_quantity"))
        _require(quantity > executed, "委托未成交余量异常")
        amount = Decimal(0)
        if side == "Buy":
            amount = _num(frozen.get(ref)) * rate(r.get("currency"))
            _require(amount > 0, "买单未明确冻结，请核对可能成交的资金需求")
            unverified.discard(ref)
        opened.append({
            "id": ref, "symbol": _symbol(r.get("symbol")), "side": side, "status": status,
            "quantity": str(quantity), "executed_quantity": str(executed), "frozen": _money(amount),
        })
    _require(not unverified, "补证存在未匹配买单，请检查跨日委托")
    cumulative = {}
    for ref, r in _index(executions, "trade_id").items():
        order_id = _id(r.get("order_id"))
        symbol = _symbol(r.get("symbol"))
        order = orders.get(order_id)
        _require(order and symbol == _symbol(order.get("symbol")), "成交与当日委托不匹配")
        trade_time = _unix(r.get("trade_done_at"))
        _require(0 < trade_time.timestamp() and trade_time <= as_of, "成交时间无效或晚于融资余额凭据，请重新核实")
        quantity, price = _num(r.get("quantity")), _num(r.get("price"))
        _require(quantity > 0 and price > 0, "成交数量和成交价应为正数")
        cumulative[order_id] = cumulative.get(order_id, Decimal(0)) + quantity
        _require(cumulative[order_id] <= _num(order.get("executed_quantity")), "逐笔成交超过累计成交")
        fills.append({
            "id": ref, "order_id": order_id, "symbol": symbol, "side": order["side"],
            "as_of": trade_time.isoformat(), "quantity": str(quantity),
            "price": str(price * rate(order.get("currency"))),
        })
    return opened, fills


_CN_STATUS = {
    "已报": "pending", "已委托": "pending", "未成交": "pending", "待成交": "pending",
    "部成": "partial", "部分成交": "partial", "待撤": "cancel_pending", "撤单中": "cancel_pending",
    "已成": "filled", "已成交": "filled", "全部成交": "filled", "已撤": "cancelled",
    "已撤单": "cancelled", "部撤": "cancelled", "部分成交后撤单": "cancelled",
    "废单": "rejected", "已拒绝": "rejected", "已过期": "expired",
}


def _cn_order(row, notion=False):
    def field(key, title):
        return row.get(title if notion else key)

    ref = _id(field("id", "记录键"))
    side = {"买入": "Buy", "卖出": "Sell", "Buy": "Buy", "Sell": "Sell"}.get(field("side", "方向"))
    status = _CN_STATUS.get(field("status", "状态"))
    _require(side and status, "A 股委托方向或状态不明")
    qty = _num(field("quantity", "委托数量"))
    done = _num(field("executed_quantity", "成交数量"))
    _require(qty >= done and qty > 0 and int(qty) == qty and int(done) == done,
             "A 股委托或成交数量无效")
    _require((status == "filled") == (qty == done)
             and (status != "partial" or done > 0)
             and (status not in {"pending", "rejected"} or done == 0),
             "A 股委托状态与成交数量矛盾")
    return {
        "id": ref, "symbol": _symbol(field("symbol", "证券代码"), cn=True), "side": side,
        "status": status, "quantity": str(int(qty)), "executed_quantity": str(int(done)),
    }


def _cn_latest(evidence, as_of):
    # 同一委托的多次截图为累计回报，不能直接相加。以最后一张完整快照为准。
    grouped = {}
    for raw in _rows(evidence, "orders"):
        order = _cn_order(raw)
        stamp = _time(raw.get("as_of", evidence["as_of"]))
        _require(stamp <= as_of, "存在晚于持仓页的委托，须更新完整快照")
        frozen = _num(raw.get("frozen"))
        needs_cash = order["side"] == "Buy" and order["status"] in {"pending", "partial", "cancel_pending"}
        _require(needs_cash == (frozen > 0), "买单冻结状态不符，须核对撤单及解冻")
        order["frozen"] = _money(frozen)
        history = grouped.setdefault(order["id"], {})
        _require(stamp not in history or history[stamp] == order, "同一时刻委托记录冲突")
        history[stamp] = order
    last = {}
    for ref, history in grouped.items():
        prior = None
        for stamp in sorted(history):
            current = history[stamp]
            if prior is not None:
                _require(all(prior[k] == current[k] for k in ("symbol", "side", "quantity"))
                         and int(prior["executed_quantity"]) <= int(current["executed_quantity"]),
                         "同一委托的标的、数量或累计成交冲突")
                _require(prior["status"] in {"pending", "partial", "cancel_pending"} or prior == current,
                         "已结束的委托再次变化")
            prior = current
        last[ref] = prior
    return last


def ashare_snapshot(evidence, account_ref, notion_positions, notion_orders, *, now=None):
    """核对同一时点的截图转录和 Notion 导出。只保存实持和未结束委托，不重放已入账成交。"""
    as_of = _source_time(evidence, account_ref, now or datetime.now(timezone.utc))
    _require(evidence.get("currency") == "CNY" and _num(evidence.get("financing")) == 0,
             "A 股账户只支持人民币自有资金")
    _id(evidence.get("screenshot_ref"))
    positions = {}
    for row in _rows(evidence, "positions"):
        code = _symbol(row.get("symbol"), cn=True)
        qty, sellable = _num(row.get("quantity")), _num(row.get("available_quantity"))
        _require(qty > 0 and sellable <= qty and qty == int(qty) and sellable == int(sellable),
                 "截图持仓或可卖数量有误")
        pos = {
            "symbol": code, "name": _id(row.get("name")), "quantity": str(int(qty)),
            "available_quantity": str(int(sellable)), "currency": "CNY",
            "market_value": _money(_num(row.get("market_value"))),
        }
        _require(code not in positions or positions[code] == pos, "截图持仓冲突")
        positions[code] = pos

    ledger = {}
    for item in notion_positions:
        _require(item.get("币种") in {"CNY", "人民币", "RMB"}, "请仅提供 A 股持仓表")
        code, qty = _symbol(item.get("代码"), cn=True), _num(item.get("数量"))
        _require(code not in ledger or ledger[code] == qty, "Notion 存在重复且矛盾的持仓")
        ledger[code] = qty
    _require({k: v for k, v in ledger.items() if v} == {k: _num(p["quantity"]) for k, p in positions.items()},
             "截图与 Notion 持仓数量不一致")

    latest = _cn_latest(evidence, as_of)
    by_key = _index([_cn_order(r, notion=True) for r in notion_orders], "id")
    _require(by_key == {k: {field: v for field, v in r.items() if field != "frozen"}
                        for k, r in latest.items()}, "截图与 Notion 委托或累计成交不一致")
    opened = [r for r in latest.values() if r["status"] in {"pending", "partial", "cancel_pending"}]
    frozen = _num(evidence.get("frozen_cash"))
    _require(_totals(opened, "frozen") <= frozen, "逐单冻结超过账户冻结金额")
    market_value = _num(evidence.get("market_value"))
    _require(_totals(positions.values(), "market_value") == market_value, "持仓合计与截图市值不一致")
    available = _num(evidence.get("available_cash"))
    nav = _num(evidence.get("net_assets"))
    adjustments = _num(evidence.get("other_net_assets", 0), signed=True)
    _require(market_value + available + frozen + adjustments == nav, "资产页无法对账，请核实其他净资产")
    return {
        "account": "ashare", "source": "screenshot_notion", "currency": "CNY",
        "as_of": as_of.isoformat(), "net_assets": _money(nav), "available_cash": _money(available),
        "frozen_cash": _money(frozen), "financing": "0.00", "market_value": _money(market_value),
        "positions": list(positions.values()), "orders": opened, "order_reports": list(latest.values()),
        "fx": {"CNY": "1"}, "other_net_assets": _money(adjustments),
    }
