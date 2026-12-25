"""账户资金与计划。只核算已核实的现金，不执行交易或预测收益。"""
import json
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from config import Config
from data.manager import DataManager
from web import db

ACCOUNTS = ("longbridge", "ashare")
CURRENCIES = ("CNY", "USD", "HKD")
ZERO = Decimal(0)
CENT = Decimal(".01")


class Conflict(ValueError):
    """来源或版本变化，需要重新核对。"""


def now():
    return datetime.now(timezone.utc)


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False, sort_keys=True)


def amount(value, label="金额", *, positive=False):
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label}缺失或格式错误") from None
    if (not n.is_finite() or n < 0 or n > 10**14 or abs(n.as_tuple().exponent) > 16
            or (positive and not n)):
        raise ValueError(f"请核对{label}的数值或精度")
    return n


def _label(value, name, limit=80):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"请核对{name}")
    return value.strip()


def _account(value):
    if value not in ACCOUNTS:
        raise ValueError("未知账户")
    return value


def _symbol(value, account):
    code = DataManager.normalize_symbol(_label(value, "股票代码", 24))
    if account == "ashare" and re.fullmatch(r"(SH|SZ)\d{6}", code):
        return code
    if account == "longbridge":
        if re.fullmatch(r"\d{1,5}\.HK", code):
            return code[:-3].zfill(5) + ".HK"
        if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,13}\.US", code):
            return code
    raise ValueError("代码与账户不匹配，请检查市场和股票代码")


def _date(value):
    try:
        t = datetime.fromisoformat(str(value))
        if t.tzinfo is not None:
            return t.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError("快照时间需要包含时区")


def _records(items):
    if not isinstance(items, list) or len(items) > 2000 or any(not isinstance(i, dict) for i in items):
        raise ValueError("明细应为记录列表")
    return items


def _evidence(raw, account):
    """快照附属凭证只用于核对，不在汇总余额上再次累加。"""
    result = {}
    for key in ("fills", "order_reports", "cash_flows"):
        rows, ids = [], {}
        for row in _records(raw.get(key, [])):
            if key == "cash_flows":
                balance = str(row.get("balance"))
                amount(balance.removeprefix("-"), "流水金额")
                if row.get("direction") not in ("out", "in"):
                    raise ValueError("资金方向缺失")
                rows.append(dict(name=_label(row.get("name"), "流水名称"),
                                 as_of=_date(row.get("as_of")).isoformat(),
                                 balance=balance, direction=row["direction"]))
                continue
            ref = _label(row.get("id"), "记录编号", 120)
            record = dict(id=ref, symbol=_symbol(row.get("symbol"), account),
                          side=row.get("side"), quantity=amount(row.get("quantity"), positive=True))
            if record["side"] not in ("Buy", "Sell"):
                raise ValueError("委托方向不明")
            if key == "fills":
                record.update(order_id=_label(row.get("order_id"), "委托号", 120),
                              price=amount(row.get("price"), positive=True),
                              as_of=_date(row.get("as_of")).isoformat())
            else:
                done = amount(row.get("executed_quantity"))
                if done > record["quantity"]:
                    raise ValueError("累计成交数量超出委托")
                record.update(status=_label(row.get("status"), "委托状态"), executed_quantity=done)
            if ref in ids and ids[ref] != record:
                raise ValueError("同一记录编号的明细冲突")
            ids[ref] = record
        result[key] = rows or list(ids.values())
    return result


def normalize_snapshot(raw):
    if not isinstance(raw, dict):
        raise ValueError("请提供账户快照")
    account = _account(raw.get("account"))
    currency = raw.get("currency")
    if currency not in CURRENCIES or (account == "ashare" and currency != "CNY"):
        raise ValueError("账户本位币不正确")
    stamp = _date(raw.get("as_of"))
    if stamp > now() + timedelta(minutes=1):
        raise ValueError("快照时间不能晚于当前时间")
    result = dict(account=account, currency=currency, as_of=stamp.isoformat(),
                  source=_label(raw.get("source"), "数据来源"))
    for key, name in (("net_assets", "净资产"), ("market_value", "股票市值"),
                      ("available_cash", "可用现金"), ("frozen_cash", "冻结现金"),
                      ("financing", "融资余额")):
        result[key] = amount(raw.get(key), name)
    if account == "ashare" and result["financing"]:
        raise ValueError("A 股仅使用自有资金")
    if raw.get("verified") is False or raw.get("error") or raw.get("status") in ("error", "partial"):
        raise ValueError("快照数据待核对")
    positions, orders = {}, {}
    for item in _records(raw.get("positions")):
        code = _symbol(item.get("symbol"), account)
        if code in positions:
            raise ValueError("持仓重复，请先按代码合并")
        positions[code] = dict(symbol=code, name=_label(item.get("name") or code, "名称"),
                               quantity=amount(item.get("quantity"), "持仓数量", positive=True),
                               market_value=amount(item.get("market_value"), "持仓市值"))
        if "available_quantity" in item:
            sellable = amount(item["available_quantity"], "可卖数量")
            if sellable > positions[code]["quantity"]:
                raise ValueError("可卖数量超出持仓")
            positions[code]["available_quantity"] = sellable
    for item in _records(raw.get("orders")):
        key = _label(item.get("id"), "委托编号", 120)
        if key in orders:
            raise ValueError("委托编号重复")
        orders[key] = dict(id=key, symbol=_symbol(item.get("symbol"), account),
                           frozen=amount(item.get("frozen"), "委托冻结额"))
    result.update(positions=list(positions.values()), orders=list(orders.values()))
    if abs(sum(x["market_value"] for x in positions.values()) - result["market_value"]) > CENT:
        raise ValueError("持仓明细与股票总市值不符")
    if sum(x["frozen"] for x in orders.values()) > result["frozen_cash"]:
        raise ValueError("委托冻结额超过总冻结现金")
    rates = raw.get("fx", {})
    split = raw.get("cash_by_currency", {})
    if not isinstance(rates, dict) or not isinstance(split, dict):
        raise ValueError("请核对币种和汇率")
    fx = {currency: Decimal(1)}
    for key, val in rates.items():
        if key not in CURRENCIES or (key == currency and amount(val) != 1):
            raise ValueError("请核对本位币和汇率")
        fx[key] = amount(val, "换算汇率", positive=True)
    cash = {}
    for key, val in split.items():
        if key not in fx or not isinstance(val, dict):
            raise ValueError("分币种现金缺少汇率或金额")
        cash[key] = amount(val.get("available_cash"), "分币种可用现金")
    if cash and abs(sum(cash.values()) - result["available_cash"]) > CENT:
        raise ValueError("分币种可用现金与总额不符")
    result.update(fx=fx, cash=cash or {currency: result["available_cash"]})
    difference = (result["net_assets"] + result["financing"] - result["market_value"]
                  - result["available_cash"] - result["frozen_cash"])
    # 券商净资产还可能含在途交收、应收利息等。单列差额，不从差额推算现金或融资。
    result["other_net_assets"] = difference
    result.update(_evidence(raw, account))
    return json.loads(encode(result))


def _read(conn, user_id, account):
    row = conn.execute("""
        SELECT v.*, s.payload FROM fund_versions v LEFT JOIN fund_snapshots s
          ON s.id=v.snapshot_id AND s.user_id=v.user_id AND s.account=v.account
        WHERE v.user_id=? AND v.account=? ORDER BY v.revision DESC LIMIT 1
        """, (user_id, _account(account))).fetchone()
    return _restore(row)


def _restore(row):
    return dict(revision=row["revision"] if row else 0,
                snapshot_id=row["snapshot_id"] if row else None,
                failed=bool(row and row["failed"]),
                snapshot=json.loads(row["payload"]) if row and row["payload"] else None,
                plans=json.loads(row["plans"]) if row else {})


def versions(user_id, account, after, limit):
    if not 0 <= after < 2**63 or not 1 <= limit <= 100:
        raise ValueError("请检查分页参数")
    with closing(db.get_conn()) as conn:
        rows = conn.execute("""
            SELECT v.*, s.payload FROM fund_versions v LEFT JOIN fund_snapshots s
              ON s.id=v.snapshot_id AND s.user_id=v.user_id AND s.account=v.account
            WHERE v.user_id=? AND v.account=? AND v.revision>?
            ORDER BY v.revision LIMIT ?""", (user_id, _account(account), after, limit + 1))
        page = []
        for row in rows:
            if len(page) == limit:
                return dict(versions=page, more=True)
            page.append(describe(_restore(row)))
        return dict(versions=page, more=False)


def _append(conn, uid, account, state, event):
    state["revision"] += 1
    conn.execute("""INSERT INTO fund_versions
        (user_id,account,revision,snapshot_id,plans,failed,event,created_at)
        VALUES (?,?,?,?,?,?,?,?)""", (uid, account, state["revision"], state["snapshot_id"],
                                     encode(state["plans"]), state["failed"], event, now().isoformat()))


def _check_version(state, revision):
    if type(revision) is not int or revision != state["revision"]:
        raise Conflict("快照或预留已变化，请刷新后重新试算")


def _held(snapshot, symbol):
    return next((Decimal(p["quantity"]) for p in snapshot["positions"]
                 if p["symbol"] == symbol), ZERO)


def save_source_snapshot(user_id, payload, revision=None):
    snap = normalize_snapshot(payload)
    account = snap["account"]
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _read(conn, user_id, account)
        old = state["snapshot"]
        if old == snap and not state["failed"]:
            return describe(state)
        if revision is not None:
            _check_version(state, revision)
        if old:
            if old["currency"] != snap["currency"]:
                raise ValueError("同一账户不能切换核算本位币")
            if old != snap and _date(old["as_of"]) >= _date(snap["as_of"]):
                raise Conflict("这份快照与当前记录时间冲突，请重新核对")
            for code, plan in state["plans"].items():
                if (_held(old, code) != _held(snap, code)
                        or _orders(old, code) != _orders(snap, code)
                        or old["fx"].get(plan["currency"]) != snap["fx"].get(plan["currency"])):
                    plan["review"] = True
        if old != snap:
            state["snapshot_id"] = conn.execute(
                "INSERT INTO fund_snapshots(user_id,account,as_of,payload) VALUES (?,?,?,?)",
                (user_id, account, snap["as_of"], encode(snap))).lastrowid
        state.update(snapshot=snap, failed=False)
        _append(conn, user_id, account, state, "核对快照 · " + snap["source"])
        return describe(state)


def mark_source_failure(user_id, account):
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        state = _read(conn, user_id, account)
        if not state["failed"]:
            state["failed"] = True
            _append(conn, user_id, account, state, "同步失败，保留上次快照")


def _orders(snapshot, symbol):
    return {a["id"]: Decimal(a["frozen"]) for a in snapshot["orders"] if a["symbol"] == symbol}


def _funded(snapshot, plan):
    orders = _orders(snapshot, plan["symbol"])
    linked = sum((orders.get(i, ZERO) for i in plan["order_ids"]), ZERO)
    return max(ZERO, Decimal(plan["reserved"]) - linked)


def limits(snapshot, invested=ZERO, financing=ZERO):
    nav = Decimal(snapshot["net_assets"])
    mv = Decimal(snapshot["market_value"]) + invested
    debt = Decimal(snapshot["financing"]) + financing
    lb = snapshot["account"] == "longbridge"
    stock_limit = nav * (Decimal("1.3") if lb else 1)
    debt_limit = nav * (Decimal(".3") if lb else 0)
    return dict(stock_limit=stock_limit, debt_limit=debt_limit,
                excess=max(ZERO, mv - stock_limit, debt - debt_limit),
                stock_value=mv, debt=debt)


def describe(state):
    snap, plans = state["snapshot"], state["plans"]
    result = dict(revision=state["revision"], snapshot=snap, plans=[], status="missing")
    if state["failed"]:
        result["status"] = "failed"
    if not snap:
        return result
    if not state["failed"]:
        age = now() - _date(snap["as_of"])
        result["status"] = "stale" if age > timedelta(hours=Config.FUNDS_SNAPSHOT_MAX_HOURS) else "ready"
    total = ZERO
    for item in plans.values():
        unfilled = _funded(snap, item)
        total += unfilled
        result["plans"].append(dict(item, unfilled=unfilled,
                                    gap=Decimal(item["target"]) - Decimal(item["reserved"])))
    free = Decimal(snap["available_cash"]) - total
    return dict(result, reserved=total, free=free, limits=limits(snap),
                committed=limits(snap, total + Decimal(snap["frozen_cash"])))


def dashboard(user_id):
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        accounts = {}
        for account in ACCOUNTS:
            account_state = describe(_read(conn, user_id, account))
            account_state["events"] = [dict(r) for r in conn.execute(
                """SELECT revision, event, created_at FROM fund_versions
                   WHERE user_id=? AND account=? ORDER BY revision DESC LIMIT 25""",
                (user_id, account))]
            accounts[account] = account_state
        return accounts


def _target(raw, snap, code, previous=None):
    currency = "HKD" if code.endswith(".HK") else "USD" if code.endswith(".US") else "CNY"
    if currency not in snap["fx"]:
        raise ValueError(f"需先补充 {currency} 兑 {snap['currency']} 汇率")
    relation = raw.get("relation")
    if relation not in ("cumulative", "exclusive"):
        raise ValueError("请明确买点是否互斥")
    batches = _records(raw.get("batches", []))
    if len(batches) > 20:
        raise ValueError("单个计划最多支持 20 笔")
    fees = amount(raw.get("fees", 0), "费用")
    legs, risk, checked = [], None, None
    if batches:
        for item in batches:
            qty = amount(item.get("qty"), "股数", positive=True)
            if qty != int(qty):
                raise ValueError("请输入整数股数")
            legs.append(dict(price=amount(item.get("price"), "价格", positive=True), qty=int(qty)))
        values = [leg["price"] * leg["qty"] for leg in legs]
        principal = max(values) if relation == "exclusive" else sum(values)
        if raw.get("risk") is not None:
            from analyzer.plan_risk import assess_plan
            params = raw["risk"]
            fields = ("stop", "budget", "lot", "held_qty", "held_cost", "mode", "peak_profit", "protection")
            if not isinstance(params, dict) or "budget" not in params or "stop" not in params:
                raise ValueError("请填写整笔亏损预算和止损价")
            checked = {k: params[k] for k in fields if k in params}
            if previous and previous.get("peak_profit") is not None:
                checked["peak_profit"] = max(amount(previous["peak_profit"]),
                                             amount(checked.get("peak_profit", 0)))
                checked.setdefault("protection", previous["protection"])
            if amount(params.get("held_qty", 0)) != _held(snap, code):
                raise ValueError("请按快照填写本次持仓股数和实际成本")
            budget = amount(params["budget"], "整笔风险预算")
            risk = assess_plan(legs, relation=relation,
                               **{k: v for k, v in checked.items() if k != "budget"},
                               budget=budget, fees=fees)
            if risk["peak_profit"] is not None:
                checked["peak_profit"] = risk["peak_profit"]
    else:
        principal = amount(raw.get("amount"), "计划金额", positive=True)
        if raw.get("risk") is not None:
            raise ValueError("请先逐笔填写价格和股数")
    orders = _orders(snap, code)
    ids = raw.get("order_ids", [])
    if (not isinstance(ids, list) or not all(isinstance(i, str) and i in orders for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("请核对关联的冻结委托")
    rate = Decimal(snap["fx"][currency])
    total = amount(((principal + fees) * rate).quantize(CENT, rounding=ROUND_CEILING),
                   "计划总额", positive=True)
    return dict(symbol=code, currency=currency, target=total, reserved=total, relation=relation,
                batches=legs, fees=fees, order_ids=ids, review=False, amount=principal,
                risk=checked), risk


def _trial(state, raw):
    """重新核算本币资金占用。在副本上移动预留，确认前不写入数据库。"""
    current = describe(state)
    snap = state["snapshot"]
    if not snap:
        raise ValueError("请先核对当前账户")
    code = _symbol(raw.get("symbol"), snap["account"])
    prior = state["plans"].get(code)
    previous = prior.get("risk") if prior and _held(snap, code) else None
    new, risk = _target(raw, snap, code, previous)
    currency = new["currency"]
    plans = {key: dict(v) for key, v in state["plans"].items() if key != code}
    reasons = []
    if current["status"] != "ready":
        reasons.append("来源过期或同步失败，请先核对账户")
    if not Decimal(snap["net_assets"]) or current["limits"]["excess"]:
        reasons.append("请先处理净资产或账户超限")
    if risk and not risk["within_budget"]:
        reasons.append("超过你输入的风险预算或利润保护要求")
    if previous and risk is None:
        reasons.append("原计划已有风险约束，需先按原条件复核")
    if new["relation"] == "exclusive" and len(new["order_ids"]) > 1:
        reasons.append("多笔委托可能同时成交，请先核实互斥条件")
    requested = _funded(snap, new)
    recheck = (prior and prior.get("review") and requested <= _funded(snap, prior)
               and not amount(raw.get("transfer", 0)))
    if not recheck and any(p.get("review") for p in plans.values()):
        reasons.append("其他预留涉及成交、委托或汇率变化，请先复核或释放")
    tie = new["target"] - requested
    unallocated = Decimal(snap["cash"].get(currency, 0)) - sum(
        _funded(snap, p) for p in plans.values() if p["currency"] == currency)
    overall = Decimal(snap["available_cash"]) - sum(_funded(snap, p) for p in plans.values())
    free = min(unallocated, overall)
    gap = max(ZERO, requested - free)
    move = amount(raw.get("transfer", 0), "调入预留")
    source = raw.get("from_symbol")
    if move:
        donor = plans.get(_symbol(source, snap["account"]))
        if not donor or donor["currency"] != currency or donor.get("review"):
            raise ValueError("需选择同一账户、同币种、已核对的其他预留")
        if move > min(gap, _funded(snap, donor)):
            raise ValueError("调入额不能超过资金缺口或可调预留")
        donor["reserved"] = Decimal(donor["reserved"]) - move
    debt = amount(raw.get("borrow", 0), "预计融资")
    sale = amount(raw.get("sale", 0), "预计可用净回款")
    if debt and snap["account"] == "ashare":
        raise ValueError("A 股账户不能使用融资")
    if sale:
        sale_symbol = _symbol(raw.get("sale_symbol"), snap["account"])
        position = next((p for p in snap["positions"] if p["symbol"] == sale_symbol), None)
        if not position or sale_symbol == code or sale > Decimal(position["market_value"]):
            raise ValueError("请核对拟减持的其他持仓和预计回款")
        if "available_quantity" in position and (sale * Decimal(position["quantity"]) >
                Decimal(position["market_value"]) * Decimal(position["available_quantity"])):
            raise ValueError("预计净回款超过可卖持仓市值")
    if debt or sale:
        reasons.append("预计回款或新增融资尚未核实，只能试算")
    if gap > move:
        reasons.append("仍有未落实的资金来源")
    plans[code] = new
    total = sum(_funded(snap, p) for p in plans.values())
    projected = limits(snap, total + Decimal(snap["frozen_cash"]) - sale, debt)
    if projected["excess"]:
        reasons.append("所有预留及冻结款同时使用时将超过账户上限")
    return dict(plan=new, risk=risk, available=free, overlap=tie, before_gap=gap,
                gap=max(ZERO, gap - move - sale - debt), transfer=move, remaining=free+move-requested,
                after=projected, blocked=reasons, can_confirm=not reasons), plans


def change(user_id, account, raw, action="preview"):
    if action not in ("preview", "confirm", "release"):
        raise ValueError("未知操作")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN" if action == "preview" else "BEGIN IMMEDIATE")
        state = _read(conn, user_id, account)
        _check_version(state, raw.get("revision"))
        code = _symbol(raw.get("symbol"), account)
        if action == "release":
            if not state["plans"].pop(code, None):
                raise Conflict("找不到该预留")
            event = f"释放计划预留 · {code}，券商冻结不变"
        else:
            trial, plans = _trial(state, raw)
            if action == "preview":
                return trial
            if not trial["can_confirm"]:
                raise Conflict("，".join(trial["blocked"]))
            state["plans"] = plans
            event = f"确认预留 · {code} {trial['plan']['target']} {state['snapshot']['currency']}"
            if trial["transfer"]:
                event += f"（从 {raw['from_symbol']} 调入 {trial['transfer']}）"
        _append(conn, user_id, account, state, event)
        return describe(state)
