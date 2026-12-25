"""离线单账户回放。只收标准化流水，不连接券商、行情或知识库。"""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, DecimalException, localcontext


ZERO = Decimal(0)
HUNDRED = Decimal(100)
FLOW_TYPES = {"deposit", "withdrawal", "borrow", "repay", "interest", "fee", "dividend"}
METHODS = {"recorded", "structure", "atr", "fixed"}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _number(value, name, *, positive=False):
    _check(type(value) in (int, float, str, Decimal), f"{name} 应为数值")
    result = Decimal(str(value))
    _check(result.is_finite() and 0 <= result < 10**18, f"{name} 超出范围")
    _check(result.as_tuple().exponent >= -16, f"{name} 精度超限")
    _check(not positive or result > 0, f"{name} 应大于零")
    return result


def _qty(q):
    _check(type(q) is int and 0 < q < 10**15, "股数或交易单位应为正整数")
    return q


def _label(value):
    _check(isinstance(value, str) and value and value.strip() == value, "标识缺失或有空格")
    return value


def _timestamp(value):
    result = datetime.fromisoformat(value)
    _check(result.tzinfo is not None, "时间须带时区")
    return result


def _price_map(values):
    return {_label(s): _number(p, "price", positive=True) for s, p in values.items()}


def _clean(obj):
    if isinstance(obj, Decimal):
        return float(round(obj, 10))
    if isinstance(obj, list):
        return [_clean(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    return obj


def _schema(obj, required, optional=""):
    _check(isinstance(obj, dict), "需要对象")
    missing = set(required.split()) - obj.keys()
    extra = obj.keys() - set((required + " " + optional).split())
    _check(not missing and not extra, f"缺少字段 {sorted(missing)}，未知字段 {sorted(extra)}")


@dataclass
class _Book:
    cash: Decimal
    debt: Decimal
    positions: dict
    prices: dict
    costs: dict
    margin: bool
    budgets: dict = field(default_factory=dict)
    peaks: dict = field(default_factory=dict)
    stops: dict = field(default_factory=dict)
    flows: Decimal = ZERO
    fees: Decimal = ZERO
    interest: Decimal = ZERO
    instrument_flows: dict = field(default_factory=dict)

    def stock_value(self):
        return sum((self.prices[s] * q for s, q in self.positions.items()), ZERO)

    def nav(self):
        return self.stock_value() + self.cash - self.debt

    def within_caps(self, value, debt, nav):
        return (nav > 0 and value <= nav * (Decimal("1.30") if self.margin else 1)
                and debt <= nav * (Decimal("0.30") if self.margin else 0))

    def fill(self, symbol, qty, price, fee):
        """qty 带方向。买入费用计入剩余持仓成本，卖出按平均成本转出。"""
        old = self.positions.get(symbol, 0)
        _check(old + qty >= 0, f"{symbol} 卖出超过持仓")
        self.cash -= qty * price + fee
        self.instrument_flows[symbol] = self.instrument_flows.get(symbol, ZERO) - qty * price - fee
        self.fees += fee
        self.prices[symbol] = price
        if not old + qty:
            for mapping in (self.positions, self.costs, self.budgets, self.peaks, self.stops):
                mapping.pop(symbol, None)
        else:
            self.positions[symbol] = old + qty
            if qty > 0:
                self.costs[symbol] = self.costs.get(symbol, ZERO) + qty * price + fee
            else:
                self.costs[symbol] *= Decimal(old + qty) / old

    def flow(self, kind, amount, symbol=None):
        if kind in {"borrow", "repay"}:
            _check(self.margin, "A 股账户不支持融资")
            self.debt += amount if kind == "borrow" else -amount
            _check(self.debt >= 0, "还款超过融资余额")
        if kind == "interest":
            self.interest += amount
        if kind == "fee":
            self.fees += amount
        if kind == "dividend":
            self.instrument_flows[symbol] = self.instrument_flows.get(symbol, ZERO) + amount
        if kind in {"deposit", "withdrawal"}:
            self.flows += amount if kind == "deposit" else -amount
        self.cash += amount if kind in {"deposit", "borrow", "dividend"} else -amount

    def snapshot(self, day):
        stocks, nav = self.stock_value(), self.nav()
        largest = max((q * self.prices[s] for s, q in self.positions.items()), default=ZERO)
        contributions = self.instrument_flows.copy()
        for s, qty in self.positions.items():
            contributions[s] = contributions.get(s, ZERO) + qty * self.prices[s]
        return dict(date=day, cash=self.cash, debt=self.debt, net_assets=nav,
                    positions=self.positions.copy(), stock_value=stocks,
                    _contributions=contributions,
                    concentration_pct=largest * 100 / nav if nav > 0 else None,
                    over_limit=not self.within_caps(stocks, self.debt, nav),
                    cumulative_flows=self.flows, fees=self.fees, interest=self.interest)


def _prepare(payload):
    _schema(payload, "account_id account_type currency origin opening lots calendar days",
            "validation_start candidates costs")
    _label(payload["account_id"])
    _label(payload["currency"])
    _check(payload["origin"] in {"synthetic", "broker"}, "origin 无效")
    _check(payload["account_type"] in {"A_SHARE", "LONGBRIDGE"}, "未知账户类型")
    margin = payload["account_type"] == "LONGBRIDGE"
    _check(margin or payload["currency"] == "CNY", "A 股仅接受人民币口径")
    opening = payload["opening"]
    _schema(opening, "cash debt positions prices net_assets")
    qty, costs = {}, {}
    for symbol, row in opening["positions"].items():
        _schema(row, "qty cost")
        qty[_label(symbol)] = _qty(row["qty"])
        costs[symbol] = qty[symbol] * _number(row["cost"], "cost")
    book = _Book(_number(opening["cash"], "cash"), _number(opening["debt"], "debt"),
                 qty, _price_map(opening["prices"]), costs, margin)
    _check(margin or not book.debt, "A 股期初不允许借款")
    _check(abs(book.nav() - _number(opening["net_assets"], "net_assets", positive=True))
           <= Decimal("0.01"), "期初净资产不平")
    lots = {_label(s): _qty(q) for s, q in payload["lots"].items()}
    _check(qty.keys() <= lots.keys(), "期初持仓缺少交易单位")
    calendar = payload["calendar"]
    _check(isinstance(calendar, list) and calendar and calendar == sorted(set(calendar)),
           "calendar 必须严格递增")
    for day in calendar:
        _check(date.fromisoformat(day).isoformat() == day, "日期格式应为 YYYY-MM-DD")
    split = payload.get("validation_start")
    _check(split is None or split in calendar[1:], "验证期需在训练期之后")
    seen, days, duplicates = {}, {}, 0
    for row in payload["days"]:
        _schema(row, "date events close", "statement financing_rate")
        day = row["date"]
        _check(day in calendar and day not in days, "日期重复或不在 calendar 内")
        _check(isinstance(row["events"], list), "events 应为数组")
        events = []
        for event in row["events"]:
            key = _label(event["id"])
            if key in seen:
                _check(seen[key] == (day, event), f"冲突的流水 ID {key}")
                duplicates += 1
                continue
            seen[key] = day, event
            kind = event["type"]
            if kind in FLOW_TYPES:
                if kind == "dividend":
                    _schema(event, "id type amount symbol record_date", "time")
                    _check(event["symbol"] in lots and event["record_date"] in calendar
                           and event["record_date"] < day, "分红需要此前的股权登记日")
                else:
                    _schema(event, "id type amount", "time")
                _number(event["amount"], "amount", positive=True)
            else:
                _check(kind in {"buy", "sell"}, "只接受逐笔成交和已入账的资金流水")
                _schema(event, "id type symbol qty price fee", "time marks signal" if
                        kind == "buy" else "time marks")
                _check(event["symbol"] in lots, "缺少交易单位")
                _qty(event["qty"])
                _number(event["price"], "price", positive=True)
                _number(event["fee"], "fee")
                _price_map(event.get("marks", {}))
                if "signal" in event:
                    _validate_signal(event, lots)
            events.append(event)
        timestamps = [_timestamp(e["time"]) for e in events if "time" in e]
        _check(timestamps == sorted(timestamps), "日内时间倒序")
        _check(all(t.date().isoformat() == day for t in timestamps), "流水日期不符")
        days[day] = dict(row, events=events, close=_price_map(row["close"]),
                         ambiguous=len(events) > 1 and len(set(timestamps)) != len(events))
    return book, lots, days, duplicates


def _validate_signal(event, lots):
    signal = event["signal"]
    _schema(signal, "as_of source", "stop structure_stop structure_reason atr tranche "
            "profit_add risk_factor quality funding_sales rating_source")
    _check("time" in event and _timestamp(signal["as_of"]) <= _timestamp(event["time"]),
           "信号必须在成交时点已经可见")
    _label(signal["source"])
    for field_name in ("stop", "structure_stop", "atr", "risk_factor"):
        if field_name in signal:
            _number(signal[field_name], field_name, positive=True)
    if "structure_stop" in signal:
        _label(signal["structure_reason"])
    if "tranche" in signal:
        _qty(signal["tranche"])
    _check(type(signal.get("profit_add", False)) is bool, "profit_add 必须为布尔值")
    seen = {event["symbol"]}
    for sale in signal.get("funding_sales", []):
        _check(signal.get("rating_source") in {"recorded", "reconstructed"},
               "需说明换仓评级来源")
        _schema(sale, "symbol price sellable quality")
        _number(signal["quality"], "quality")
        _number(sale["quality"], "quality")
        _number(sale["price"], "price", positive=True)
        _qty(sale["sellable"])
        _check(sale["symbol"] in lots and sale["symbol"] not in seen, "供资标的无效或重复")
        seen.add(sale["symbol"])


def _summary(start, rows, trades):
    if not rows:
        return None
    end = rows[-1]
    peak = start["net_assets"]
    drawdown, days_underwater, longest = ZERO, 0, 0
    for row in rows:
        equity = row["net_assets"] - row["cumulative_flows"] + start["cumulative_flows"]
        peak = max(peak, equity)
        if peak > 0:
            drawdown = max(drawdown, (peak - equity) * 100 / peak)
        days_underwater = days_underwater + 1 if equity < peak else 0
        longest = max(longest, days_underwater)
    selected = [t for t in trades if rows[0]["date"] <= t["date"] <= end["date"]]
    flows = end["cumulative_flows"] - start["cumulative_flows"]
    profit = end["net_assets"] - start["net_assets"] - flows
    initial, final = start["_contributions"], end["_contributions"]
    attribution = {s: final.get(s, ZERO) - initial.get(s, ZERO)
                   for s in sorted(initial.keys() | final.keys())}
    winner = max(attribution, key=attribution.get, default=None)
    biggest = max(ZERO, attribution.get(winner, ZERO))
    estimated = [t for t in selected if t.get("basis") in {"structure", "atr", "fixed"}]
    purchases = sum(t["qty"] * t["price"] for t in selected if t["type"] == "buy")
    return dict(start=rows[0]["date"], end=end["date"], days=len(rows),
                net_profit=profit, symbol_profit=attribution,
                unallocated_profit=profit - sum(attribution.values()),
                largest_winner=winner if biggest else None, excluding_largest_winner=profit - biggest,
                external_flows=flows, fees=end["fees"] - start["fees"],
                interest=end["interest"] - start["interest"], max_drawdown_pct=drawdown,
                max_underwater_sessions=longest, unrecovered=bool(days_underwater),
                peak_concentration_pct=max((r["concentration_pct"] for r in rows
                                            if r["concentration_pct"] is not None), default=None),
                over_limit_days=sum(r["over_limit"] for r in rows),
                constrained_buys=sum(t.get("constrained", False) for t in selected),
                rotation_sales=sum(t["type"] == "rotation_sale" for t in selected),
                estimated_stops=len(estimated),
                estimated_purchase_pct=(sum(t["qty"] * t["price"] for t in estimated)
                                        * HUNDRED / purchases if purchases else None),
                sized_buys=sum(t.get("basis") in METHODS for t in selected),
                buy_events=sum(t["type"] == "buy" for t in selected))


def _result(opening, rows, trades, split):
    cut = sum(row["date"] < split for row in rows) if split else len(rows)
    result = dict(daily=rows, trades=trades, summary=_summary(opening, rows, trades),
                  training=_summary(opening, rows[:cut], trades),
                  holdout=_summary(rows[cut - 1] if cut else opening, rows[cut:], trades))
    for row in rows:
        row.pop("_contributions")
    return result


def _reconcile(payload, initial, days, duplicates):
    book = deepcopy(initial)
    rows, trades, gaps, ranges, before = [], [], [], [], {}
    consecutive = False
    for day in payload["calendar"]:
        row = days.get(day)
        if row is None:
            gaps.append(dict(date=day, reasons=["missing_day"]))
            consecutive = False
            continue
        reasons = []
        if row["ambiguous"]:
            reasons.append("unknown_intraday_order")
        try:
            for e in row["events"]:
                kind = e["type"]
                if kind in FLOW_TYPES:
                    book.flow(kind, _number(e["amount"], "amount"), e.get("symbol"))
                else:
                    symbol, qty = e["symbol"], e["qty"]
                    before[e["id"]] = book.positions.get(symbol, 0)
                    price, fee = _number(e["price"], "price"), _number(e["fee"], "fee")
                    book.fill(symbol, qty if kind == "buy" else -qty, price, fee)
                    trades.append(dict(date=day, id=e["id"], type=kind, symbol=symbol,
                                       qty=qty, price=price, fee=fee,
                                       recorded_stop=e.get("signal", {}).get("stop")))
                if book.cash < 0 and not row["ambiguous"]:
                    reasons.append("negative_cash")
        except ValueError:
            if not gaps and not row["ambiguous"]:
                raise
            gaps.append(dict(date=day, reasons=["incomplete_ledger"]))
            break
        if book.cash < 0:
            reasons.append("negative_close_cash")
        if not book.positions.keys() <= row["close"].keys():
            gaps.append(dict(date=day, reasons=["missing_close"]))
            break
        book.prices.update(row["close"])
        snap = book.snapshot(day)
        rows.append(snap)
        statement = row.get("statement")
        if statement is None:
            reasons.append("missing_statement")
        else:
            _schema(statement, "cash debt positions net_assets")
            for key in ("cash", "debt", "net_assets"):
                delta = snap[key] - _number(statement[key], key)
                if abs(delta) > Decimal("0.01"):
                    reasons.append(f"{key}_mismatch")
                    snap.setdefault("differences", {})[key] = delta
            if book.positions != {_label(s): _qty(q) for s, q in statement["positions"].items()}:
                reasons.append("positions_mismatch")
        if reasons:
            gaps.append(dict(date=day, reasons=sorted(set(reasons))))
            consecutive = False
        elif consecutive:
            ranges[-1]["end"] = day
        else:
            ranges.append(dict(start=day, end=day))
            consecutive = True
    accounted = {row["date"] for row in rows} | {gap["date"] for gap in gaps}
    for day in payload["calendar"]:
        if day not in accounted:
            gaps.append(dict(date=day, reasons=["blocked_by_earlier_gap"]))
    coverage = dict(complete=not gaps, gaps=gaps, reconciled_ranges=ranges,
                    expected_days=len(payload["calendar"]), replayed_days=len(rows),
                    duplicate_events=duplicates)
    result = _result(initial.snapshot(None), rows, trades, payload.get("validation_start"))
    if gaps:
        result.update(summary=None, training=None, holdout=None)
    return coverage, result, before


def _candidate(row):
    _schema(row, "id method risk_pct", "max_risk_pct tranches_pct atr_multiple "
            "fixed_pct rotation_gap protection_pct")
    result = {"id": _label(row["id"]), "method": row["method"]}
    _check(result["id"] != "caps" and result["method"] in METHODS, "候选名或止损方法无效")
    for key in ("risk_pct", "max_risk_pct", "atr_multiple", "fixed_pct",
                "rotation_gap", "protection_pct"):
        if key in row:
            result[key] = _number(row[key], key, positive=True)
    base = result["risk_pct"]
    _check(base <= result.setdefault("max_risk_pct", base) <= 100, "基础风险或上限无效")
    _check(50 <= result.setdefault("protection_pct", Decimal(50)) <= 75, "保护比例无效")
    shares = [_number(v, "tranches_pct", positive=True) for v in row.get("tranches_pct", [100])]
    _check(sum(shares) == 100, "计划各批风险之和应为 100%")
    result["tranches_pct"] = shares
    if result["method"] == "atr":
        _check("atr_multiple" in result, "需指定 ATR 倍数")
    if result["method"] == "fixed":
        _check(result.get("fixed_pct", 100) < 100, "需指定 0 至 100 之间的固定比例")
    return result


@dataclass
class _Charges:
    fee_bps: Decimal
    minimum_fee: Decimal
    slippage_bps: Decimal

    def __call__(self, value):
        if not value:
            return ZERO
        return max(self.minimum_fee, self.fee_bps * value / 10000) + (
            self.slippage_bps * value / 10000)


def _max_units(target, lot, fits):
    lo, hi = 0, target // lot
    while lo < hi:
        n = (lo + hi + 1) // 2
        if fits(n * lot):
            lo = n
        else:
            hi = n - 1
    return lo * lot


def _stop(event, candidate, price):
    signal = event.get("signal", {})
    if "stop" in signal:
        return "recorded", _number(signal["stop"], "stop")
    method = candidate["method"]
    if method == "structure" and "structure_stop" in signal:
        return method, _number(signal["structure_stop"], "structure_stop")
    if method == "atr" and "atr" in signal:
        return method, price - candidate["atr_multiple"] * _number(signal["atr"], "atr")
    if method == "fixed" and "time" in event:
        return method, price * (1 - candidate["fixed_pct"] / 100)
    return "unknown", None


def _target(book, event, price, lot, charges, candidate, shared, entry):
    """基于本轮剩余风险定股数，不将每个成交拆单视为一次新授权。"""
    symbol, signal = event["symbol"], event.get("signal", {})
    basis, stop = _stop(event, candidate, price)
    entry.update(basis=basis, stop=stop, source=signal.get("source"),
                 rating_source=signal.get("rating_source"),
                 structure_reason=signal.get("structure_reason"), as_of=signal.get("as_of"))
    if not shared:
        entry["basis"] = "outside_common_sample"
        return event["qty"]
    if stop is None:
        return event["qty"]
    stop = max(stop, book.stops.get(symbol, ZERO))
    entry["stop"] = stop
    if not 0 < stop < price or book.nav() <= 0:
        entry["basis"] = "invalid_stop_or_nav"
        return 0
    qty = book.positions.get(symbol, 0)
    profit_at_stop = qty * stop - book.costs.get(symbol, ZERO) - charges(qty * stop)
    book.stops[symbol] = stop
    book.peaks[symbol] = max(book.peaks.get(symbol, ZERO), profit_at_stop)
    factor = _number(signal.get("risk_factor", 1), "risk_factor")
    risk = min(candidate["risk_pct"] * factor, candidate["max_risk_pct"])
    budget = min(book.budgets.setdefault(symbol, book.nav() * risk / 100),
                 book.nav() * risk / 100)
    if signal.get("profit_add"):
        floor = book.peaks[symbol] * candidate["protection_pct"] / 100
        available = profit_at_stop - floor
        entry["protected_profit"] = floor
    else:
        shares = candidate["tranches_pct"]
        tranche = signal.get("tranche", 1)
        _check(tranche <= len(shares), "批次超出候选风险分配")
        cumulative = budget * sum(shares[:tranche]) / 100
        available = min(budget * shares[tranche - 1] / 100, cumulative + min(ZERO, profit_at_stop))
        if book.peaks[symbol] > 0:
            floor = book.peaks[symbol] * candidate["protection_pct"] / 100
            available = min(available, profit_at_stop - floor)
            entry["protected_profit"] = floor
    entry.update(round_budget=budget, available_risk=max(ZERO, available))

    def fits(n):
        return (n * (price - stop) + charges(n * price) + charges((qty + n) * stop)
                - charges(qty * stop) <= available)

    return _max_units(max(0, int(available / (price - stop))), lot, fits)


def _capacity(book, target, lot, price, charges):
    """总持仓和融资余额独立校验，融资只补现金缺口。"""
    stocks, nav = book.stock_value(), book.nav()

    def fits(n):
        amount = n * price
        fee = charges(amount)
        loan = max(ZERO, amount + fee - book.cash)
        return book.within_caps(stocks + amount, book.debt + loan, nav - fee)

    return _max_units(target, lot, fits)


def _rotate(book, signal, gap, target, lot, price, charges, lots, entry):
    """只在可用净回款足以实现目标时换仓。每个候选价格均须事前提供。"""
    trial, sales = deepcopy(book), []
    for sale in sorted(signal.get("funding_sales", []),
                       key=lambda s: _number(s["quality"], "quality")):
        if _number(signal["quality"], "quality") - _number(sale["quality"], "quality") < gap:
            break
        sym = sale["symbol"]
        unit = lots[sym]
        limit = min(trial.positions.get(sym, 0), sale["sellable"]) // unit
        if not limit:
            continue
        bid = _number(sale["price"], "price")

        def sell(n):
            revised = deepcopy(trial)
            revised.fill(sym, -n * unit, bid, charges(n * unit * bid))
            return revised

        if limit * unit * bid <= charges(limit * unit * bid):
            continue
        lo, hi = 1, limit
        while lo < hi:
            mid = (lo + hi) // 2
            if _capacity(sell(mid), target, lot, price, charges) >= target:
                hi = mid
            else:
                lo = mid + 1
        trial = sell(lo)
        sales.append(dict(date=entry["date"], funds_for=entry["id"], type="rotation_sale",
                          symbol=sym, qty=lo * unit, price=bid, fee=charges(lo * unit * bid)))
        if _capacity(trial, target, lot, price, charges) >= target:
            return trial, sales
    return book, []


def _trade(book, day, e, lots, charges, candidate, rotate, shared, before, trades):
    sym = e["symbol"]
    price, lot = _number(e["price"], "price"), lots[sym]
    signal = e.get("signal", {})
    book.prices.update(_price_map(e.get("marks", {})))
    for sale in signal.get("funding_sales", []):
        book.prices[sale["symbol"]] = _number(sale["price"], "price")
    book.prices[sym] = price
    entry = dict(date=day, id=e["id"], type=e["type"], symbol=sym, price=price,
                 actual_qty=e["qty"])
    if e["type"] == "sell":
        # 真实清仓时点仍清仓。部分卖出保留当时卖出比例。
        held = book.positions.get(sym, 0)
        qty = held if before[e["id"]] == e["qty"] else (
            held * e["qty"] // before[e["id"]] // lot * lot)
        signed = -qty
    else:
        target = e["qty"]
        if candidate:
            target = _target(book, e, price, lot, charges, candidate, shared, entry)
        capacity = _capacity(book, target, lot, price, charges)
        entry.update(target_qty=target, before_rotation_qty=capacity,
                     cash_gap=max(ZERO, target * price + charges(target * price) - book.cash))
        if (rotate and capacity < target and entry.get("basis") in METHODS
                and (candidate["method"] != "recorded" or signal.get("rating_source") == "recorded")
                and target % lot == 0):
            book, sales = _rotate(book, signal, candidate["rotation_gap"], target, lot,
                                  price, charges, lots, entry)
            trades.extend(sales)
        qty = signed = _capacity(book, target, lot, price, charges)
        entry["constrained"] = qty < target
    fee = charges(price * qty)
    if qty:
        book.fill(sym, signed, price, fee)
    elif not book.positions.get(sym):
        for mapping in (book.stops, book.peaks, book.budgets):
            mapping.pop(sym, None)
    entry.update(qty=qty, fee=fee)
    trades.append(entry)
    return book


def _settle(book, repay=False):
    if book.cash < 0:
        if not book.margin:
            return False
        book.debt -= book.cash
        book.cash = ZERO
    elif repay and book.debt:
        payment = min(book.cash, book.debt)
        book.flow("repay", payment)
    return True


def _scenario(initial, calendar, days, lots, charges, split, before, holdings, common,
              candidate=None, rotate=False):
    book = deepcopy(initial)
    history, trades, rows = {}, [], []
    stage = "rotation" if rotate else ("sizing" if candidate else "caps")
    result = dict(stage=stage, candidate_id=candidate["id"] if candidate else "caps",
                  parameters=candidate, simulated=True, status="complete")

    def incomplete(reason):
        result.update(status="incomplete", date=day, reason=reason)
        partial = _result(initial.snapshot(None), rows, trades, split)
        partial.update(summary=None, holdout=None)
        if not split or day < split:
            partial["training"] = None
        return dict(result, **partial)

    for day in calendar:
        row = days[day]
        for e in row["events"]:
            kind = e["type"]
            if kind in {"borrow", "repay", "interest"}:
                continue  # 模拟独立按现金缺口借款，按逐日利率计息。
            if kind in FLOW_TYPES:
                amount = _number(e["amount"], "amount")
                if kind == "dividend":
                    record, sym = e["record_date"], e["symbol"]
                    actual_qty = holdings[record].get(sym, 0)
                    _check(actual_qty, "实际登记日无分红持仓")
                    amount *= Decimal(history[record].get(sym, 0)) / actual_qty
                book.flow(kind, amount, e.get("symbol"))
            else:
                shared = (not candidate or candidate["method"] == "recorded"
                          or e["id"] in common)
                book = _trade(book, day, e, lots, charges, candidate, rotate, shared, before, trades)
            if not _settle(book, kind in {"sell", "deposit", "dividend"}):
                return incomplete("unfunded_flow")
        if not book.positions.keys() <= row["close"].keys():
            return incomplete("missing_simulated_close")
        book.prices.update(row["close"])
        if book.margin:
            if book.debt and "financing_rate" not in row:
                return incomplete("missing_financing_rate")
            rate = _number(row.get("financing_rate", 0), "financing_rate")
            _check(rate <= 1, "financing_rate 应为当期利率小数")
            book.flow("interest", book.debt * rate)
            _settle(book)
        history[day] = book.positions.copy()
        rows.append(book.snapshot(day))
    return dict(result, **_result(initial.snapshot(None), rows, trades, split))


def _difference(current, baseline):
    return {
        phase: {key: current[phase][key] - baseline[phase][key]
                for key in ("net_profit", "max_drawdown_pct", "fees", "interest")}
        if current[phase] and baseline[phase] else None
        for phase in ("summary", "training", "holdout")
    }


def _coverage(buys, candidates):
    # 不用之后才知道的资料筛选前段交易。每笔只检查该笔的可见输入。
    available = {}
    common = {e["id"] for e in buys}
    for candidate in candidates:
        ids = set()
        for e in buys:
            p = _number(e["price"], "price")
            _, stop = _stop(e, candidate, p)
            if stop is not None and 0 < stop < p:
                ids.add(e["id"])
        if candidate["method"] != "recorded":
            common &= ids
        available[candidate["id"]] = len(ids)
    return common, dict(buys=len(buys), common_reconstructed_sample=len(common),
                        recorded_stops=sum("stop" in e.get("signal", {}) for e in buys),
                        eligible_by_candidate=available)


def _validate_periods(result):
    validation = result["validation"]
    if not validation["start"]:
        validation["status"] = "no_holdout"
        return
    candidates = [s for s in result["scenarios"] if s["stage"] == "sizing"]
    if not candidates:
        validation["status"] = "no_candidates"
        return
    if any(not s["training"] for s in result["scenarios"]):
        validation["status"] = "incomplete_training"
        return
    # 在每种证据口径内选训练期候选。冻结后查看对应组合层，不用后段改选。
    groups = {}
    for scenario in candidates:
        if scenario["training"]["sized_buys"]:
            groups.setdefault(scenario["parameters"]["method"], []).append(scenario)
    selections = {}
    for method, group in groups.items():
        ordered = sorted(group, key=lambda s: (-s["training"]["net_profit"], s["candidate_id"]))
        winner = ordered[0]
        rotation = next((s for s in result["scenarios"] if s["stage"] == "rotation"
                         and s["candidate_id"] == winner["candidate_id"]), None)
        selections[method] = dict(
            training_order=[s["candidate_id"] for s in ordered],
            tied_for_first=[s["candidate_id"] for s in ordered
                            if s["training"]["net_profit"] == winner["training"]["net_profit"]],
            training_order_excluding_largest_winner=[
                s["candidate_id"] for s in sorted(group, key=lambda item: (
                    -item["training"]["excluding_largest_winner"], item["candidate_id"]))],
            frozen_candidate=winner["candidate_id"],
            sizing_holdout=winner["holdout"],
            rotation_holdout=rotation["holdout"] if rotation else None,
        )
    validation["by_method"] = selections
    if not selections:
        validation["status"] = "no_sized_trades"
    elif any(not s["holdout"] for s in result["scenarios"]):
        validation["status"] = "incomplete_holdout"
    else:
        validation["status"] = "diagnostic_only"


def _replay(payload):
    initial, lots, days, duplicates = _prepare(payload)
    split = payload.get("validation_start")
    coverage, actual, before = _reconcile(payload, initial, days, duplicates)
    result = {key: payload[key] for key in ("account_id", "account_type", "currency", "origin")}
    result.update(coverage=coverage, actual=actual, scenarios=[],
                  validation=dict(enabled=False, start=split, status="reconciliation_required"))
    if not coverage["complete"]:
        return result
    if "costs" not in payload:
        _check(not payload.get("candidates"), "模拟须明确 costs")
        result["validation"]["status"] = "actual_only"
        return result
    _schema(payload["costs"], "fee_bps minimum_fee slippage_bps")
    charges = _Charges(**{k: _number(v, k) for k, v in payload["costs"].items()})
    _check(charges.fee_bps + charges.slippage_bps < 10000, "交易成本设置无效")
    result["costs"] = payload["costs"].copy()
    candidates = [_candidate(row) for row in payload.get("candidates", [])]
    _check(len(candidates) == len({c["id"] for c in candidates}), "候选编号重复")
    buys = [e for row in days.values() for e in row["events"] if e["type"] == "buy"]
    common, result["evidence"] = _coverage(buys, candidates)
    holdings = {row["date"]: row["positions"] for row in actual["daily"]}
    args = (initial, payload["calendar"], days, lots, charges, split, before, holdings, common)
    caps = _scenario(*args)
    caps["delta_vs_actual"] = _difference(caps, actual)
    result["scenarios"].append(caps)
    for candidate in candidates:
        sizing = _scenario(*args, candidate)
        sizing["delta_vs_caps"] = _difference(sizing, caps)
        result["scenarios"].append(sizing)
        if "rotation_gap" in candidate:
            rotation = _scenario(*args, candidate, True)
            rotation["delta_vs_sizing"] = _difference(rotation, sizing)
            result["scenarios"].append(rotation)
    _validate_periods(result)
    return result


def replay_account(payload: dict) -> dict:
    """按账单日顺序回放一个账户，纯计算，输入错误抛 ValueError。"""
    try:
        with localcontext() as ctx:
            ctx.prec = 44
            return _clean(_replay(payload))
    except (KeyError, TypeError, AttributeError, DecimalException, OverflowError) as ex:
        raise ValueError(f"账户回放输入错误：{ex}") from ex
