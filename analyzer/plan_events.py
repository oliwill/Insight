"""单个用户、单个账户的离线事件判定。无 I/O，不操作券商，不发送消息。"""

from copy import deepcopy
import json
import operator

from analyzer.plan_risk import account_limits, assess_plan, _amount, _integer


_COMPARE = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
_BUY = {"entry", "planned_add", "profit_add"}
_SELL = {"reduce", "exit"}
_NOTICES = {
    "limit": "账户风险需要处理，请登录 Insight 核对。",
    "adjusted": "计划数量已调低，请登录 Insight 核对计划和委托。",
    "review": "交易计划需要复核，请登录 Insight 查看。",
    "touch": "计划首次触价，尚未确认。请登录 Insight 查看。",
    "confirmed": "计划条件已确认，请登录 Insight 核对执行限制。",
}


def _key(*parts):
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("必须指定有效的用户、计划、标的、批次或成交编号")
    return value


def _number(value):
    if type(value) is not int or value <= 0:
        raise ValueError("版本、事件序号和确认周期结束时间必须为正整数")
    return value


def _notice(kind, key, **details):
    # 私聊文案只来自固定模板，不能拼接标的、价格、用户或账户信息。
    return {
        "kind": kind,
        "key": key,
        "web": details,
        "feishu": {"audience": "private", "text": _NOTICES[kind]},
    }


def _check_limit(snapshot, state, result):
    if snapshot.get("verified") is not True:
        return ["账户状态待核对"]
    nav = _amount(snapshot.get("nav"), "净资产")
    if not nav:
        reasons, detail = ["净资产为零，暂停增加风险"], {}
    else:
        limits = account_limits(state["account"], nav=nav, market_value=snapshot.get("market_value"),
                                financing=snapshot.get("financing"))
        reasons = []
        if limits["stock_excess"]:
            reasons.append("总仓位超限")
        if limits["financing_excess"]:
            reasons.append("融资余额超限")
        detail = {k: str(limits[k]) for k in
                  ("stock_excess", "financing_excess", "min_reduction", "uncovered_after_sale")}
    # 同一轮持续超限不刷屏，新增超限项或恢复后再次超限才通知。
    if set(reasons) - set(state["breaches"]):
        result["events"].append(_notice(
            "limit", _key("limit", state["sequence"]), reasons=reasons, **detail,
        ))
    state["breaches"] = reasons
    return reasons


def _apply_fill(plan, fill, state, result):
    receipt = _id(fill.get("id"))
    if receipt in state["fills"] or fill.get("verified") is not True:
        return False
    head = dict(plan_id=plan["id"], version=plan["version"], symbol=plan["symbol"], fill_id=receipt)
    key = _key("fill", receipt)
    # 只对已由券商回报核实、扣除已成交部分的买入余量做调整。
    rows = [r for r in plan["batches"] if r.get("action") in _BUY]
    if not rows:
        state["fills"].append(receipt)
        return False
    try:
        if any("pending_qty" not in r for r in rows):
            raise ValueError("待核对未成交委托")
        risk = plan.get("risk")
        if not isinstance(risk, dict):
            raise ValueError("未确认风险参数")
        mode = risk.get("mode", "planned")
        if any((r["action"] == "profit_add") != (mode == "profit") for r in rows):
            raise ValueError("混合加仓逻辑须人工复核")
        params = {k: risk[k] for k in ("peak_profit", "protection", "lot", "fees") if k in risk}
        decision = assess_plan(
            rows, budget=risk.get("budget"), stop=risk.get("stop"), mode=mode,
            relation=plan.get("relation"), held_qty=_integer(fill.get("held_qty"), "已成交股数", positive=True),
            held_cost=fill.get("held_cost"), **params,
        )
    except ValueError:
        result["events"].append(_notice("review", key, **head, reason="请核对成交、剩余批次与风险预算"))
        state["fills"].append(receipt)
        return True
    state["fills"].append(receipt)
    changed, excess = [], []
    for batch, row in zip(rows, decision["batches"]):
        if row["allowed_qty"] < row["qty"]:
            changed.append(dict(batch_id=batch["id"], before=row["qty"], after=row["allowed_qty"]))
        if row["pending_excess"]:
            excess.append(dict(batch_id=batch["id"], excess_qty=row["pending_excess"]))
    if changed or decision["pending_conflict"] or not decision["within_budget"]:
        if changed:
            result["updates"].append({
                "plan_id": plan["id"], "expected_version": plan["version"],
                "fill_id": receipt, "reductions": changed,
            })
        result["events"].append(_notice(
            "adjusted" if changed else "review", key, **head, reductions=changed,
            pending_excess=excess, pending_conflict=decision["pending_conflict"],
            risk_available=str(decision["additional_risk"]), risk_shortfall=str(decision["risk_shortfall"]),
            broker_note="未改变券商委托。冻结款以券商确认解冻为准。",
        ))
        return True
    return False


def _check_quote(plan, quote, cursor, reasons):
    if quote.get("verified") is not True:
        return
    batch = next((r for r in plan["batches"] if r["id"] == quote.get("batch_id")), None)
    if not batch or batch.get("action") not in _BUY | _SELL:
        return
    rule = batch.get("condition")
    if not rule or rule.get("confirm") not in ("touch", "close"):
        return  # 需要人工确认的文字条件不能自动推断为已成立。
    comparison = rule.get("compare")
    if comparison not in _COMPARE or type(quote.get("is_close")) is not bool:
        raise ValueError("必须明确比较符及是否为确认周期收盘")
    identity = (plan["id"], plan["version"], batch["id"])
    period = _number(quote.get("period_end"))
    key = _key(*identity)
    tick = cursor.get(key)
    if tick and (period < tick["period"] or period == tick["period"] and tick["closed"]):
        return
    if not tick or period > tick["period"]:
        tick = cursor[key] = {"period": period, "touched": False, "closed": False}
    price = _amount(quote.get("price"), "行情", positive=True)
    level = _amount(batch.get("price"), "触发价", positive=True)
    tick["closed"] = quote["is_close"]
    if not _COMPARE[comparison](price, level):
        return
    if rule["confirm"] == "touch" or quote["is_close"]:
        kind = "confirmed"
        tick["closed"] = True
    elif tick["touched"]:
        return
    else:
        kind = "touch"
        tick["touched"] = True
    blockers = list(reasons) if batch["action"] in _BUY or "账户状态待核对" in reasons else []
    checks = plan.get("checks", {})
    for field, label in (("funds", "资金"), ("risk", "风险"), ("orders", "委托")):
        if checks.get(field) is not True:
            blockers.append(label + "未通过或待核对")
    return _notice(
        kind, _key(*identity, period, kind), plan_id=plan["id"], version=plan["version"],
        symbol=plan["symbol"], batch_id=batch["id"], action=batch["action"], price=str(price),
        level=str(level), period_end=period, condition_confirmed=kind == "confirmed",
        blockers=blockers,
    )


def evaluate_events(*, owner, account, sequence, snapshot, plans, quotes=(), fills=(), state=None):
    """处理一轮已排序事件。输入及返回的 state 均可 JSON 序列化，须按用户与账户独立保存。"""
    if account not in ("longbridge", "ashare"):
        raise ValueError("未知账户")
    owner, sequence = _id(owner), _number(sequence)
    if state is None:
        state = dict(owner=owner, account=account, sequence=0, breaches=[], fills=[], cursors={}, retired={})
    if state["owner"] != owner or state["account"] != account:
        raise ValueError("禁止复用其他用户或账户的提醒状态")
    state = deepcopy(state)
    result = dict(state=state, events=[], updates=[])
    if sequence <= state["sequence"]:
        return result
    state["sequence"] = sequence
    reasons = _check_limit(snapshot, state, result)
    active = {}
    for plan in plans:
        if plan.get("status") != "active":
            continue
        ref = _id(plan.get("id"))
        if ref in active or plan.get("account") != account:
            raise ValueError("计划重复或所属账户不一致")
        _id(plan.get("symbol"))
        _number(plan.get("version"))
        if plan["version"] <= state["retired"].get(ref, 0):
            continue
        if len({_id(r.get("id")) for r in plan["batches"]}) != len(plan["batches"]):
            raise ValueError("批次编号重复")
        active[ref] = plan

    def resolve(event):
        p = active.get(event.get("plan_id"))
        if p and event.get("account") == account and _number(event.get("version")) == p["version"]:
            return p

    changed = set()
    handled = {}
    if snapshot.get("verified") is True:
        for fill in fills:
            plan = resolve(fill)
            if not plan or fill.get("verified") is not True:
                continue
            if plan["id"] in handled and handled[plan["id"]] != fill["id"]:
                raise ValueError("请按成交先后逐轮提供每笔成交后的账户及未执行批次")
            handled[plan["id"]] = fill["id"]
            if _apply_fill(plan, fill, state, result):
                changed.add(plan["id"])
                state["retired"][plan["id"]] = plan["version"]
    for quote in quotes:
        plan = resolve(quote)
        if not plan or plan["id"] in changed:
            continue
        event = _check_quote(plan, quote, state["cursors"], reasons)
        if event:
            result["events"].append(event)
    return result
