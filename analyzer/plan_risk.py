"""单账户、同一币种、普通多头持仓的离线计划试算。

输入由调用方核对。所有函数无 I/O，金额返回 Decimal，股数返回 int。
只计算指定情景，不产生交易指令、不保存计划、不加载旧版单股建议比例。
"""
from decimal import Decimal, InvalidOperation, localcontext
from functools import wraps


ZERO = Decimal(0)


def _precise(function):
    """局部提高精度，避免价差乘股数、保护比例或整手截断受外部上下文影响。"""
    @wraps(function)
    def run(*args, **kwargs):
        with localcontext() as ctx:
            ctx.prec = 100
            return function(*args, **kwargs)
    return run


def _amount(value, name, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"{name} 应为数值")
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(f"{name} 应为有效数值") from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ValueError(f"{name} 应为有限{'正数' if positive else '非负数'}")
    if number.adjusted() >= 18 or abs(number.as_tuple().exponent) > 12:
        raise ValueError(f"{name} 超出支持的数值范围或精度")
    return number


def _integer(value, name, *, positive=False):
    number = _amount(value, name, positive=positive)
    if number != number.to_integral_value() or number >= 10 ** 18:
        raise ValueError(f"{name} 应为不超过 18 位的整数")
    return int(number)


def _account(account):
    if account not in ("ashare", "longbridge"):
        raise ValueError("请指定账户 ashare 或 longbridge")


@_precise
def account_limits(account: str, *, nav, market_value, financing) -> dict:
    """按净资产同时检查持股市值和实际融资。减持额假设净回款优先还款。"""
    _account(account)
    nav = _amount(nav, "净资产", positive=True)
    market_value = _amount(market_value, "持股市值")
    financing = _amount(financing, "实际融资余额")
    financing_cap = nav * Decimal("0.30") if account == "longbridge" else ZERO
    stock_cap = nav + financing_cap
    stock_excess = max(ZERO, market_value - stock_cap)
    financing_excess = max(ZERO, financing - financing_cap)
    reduction = max(stock_excess, financing_excess)
    return {
        "stock_cap": stock_cap,
        "financing_cap": financing_cap,
        "stock_room": max(ZERO, stock_cap - market_value),
        "financing_room": max(ZERO, financing_cap - financing),
        "stock_excess": stock_excess,
        "financing_excess": financing_excess,
        "min_reduction": reduction,
        "breached": reduction > 0,
        "uncovered_after_sale": max(ZERO, reduction - market_value),
    }


def _lot_floor(risk, risk_per_share, lot):
    return int(risk // (risk_per_share * lot)) * lot


@_precise
def assess_plan(batches: list[dict], *, stop, budget, relation=None, lot=1,
                held_qty=0, held_cost=None, held_total_cost=None, mode="planned",
                peak_profit=None, protection=None, fees=0) -> dict:
    """核对未执行批次。预算为整笔亏损额度，累计批次按给定先后顺序占用。

    已成交成本按 held_qty 和 held_cost 计算，也可直接传 held_total_cost。
    fees 是新增批次预计总费用，不含已计入持仓成本的费用。pending_qty 为
    各批在券商尚未成交的挂单股数，按同价测算，冻结金额以券商快照为准。
    """
    if not isinstance(batches, list) or not batches:
        raise ValueError("请提供至少一笔未执行批次")
    if relation is None and len(batches) == 1:
        relation = "cumulative"
    if relation not in ("cumulative", "exclusive"):
        raise ValueError("多买点需明确累计执行 cumulative 或互斥 exclusive")
    if mode not in ("planned", "profit"):
        raise ValueError("请指定计划内或盈利加仓")
    stop = _amount(stop, "止损价", positive=True)
    budget = _amount(budget, "整笔风险预算")
    fees = _amount(fees, "预估费用")
    lot = _integer(lot, "整手股数", positive=True)
    held_qty = _integer(held_qty, "已成交股数")
    if held_total_cost is not None:
        if held_cost is not None or not held_qty:
            raise ValueError("仅已有持仓可填写总成本，均价和总成本只填一项")
        basis = _amount(held_total_cost, "持仓总成本", positive=True)
    elif held_qty:
        basis = held_qty * _amount(held_cost, "已成交均价", positive=True)
    elif held_cost is not None and _amount(held_cost, "已成交均价") != 0:
        raise ValueError("空仓不应填入成交均价")
    else:
        basis = ZERO
    # 计划内加仓不自动借用浮盈。若本轮已有利润保护，任何批次都须遵守。
    held_pnl = stop * held_qty - basis
    held_loss = max(ZERO, -held_pnl)
    room = budget - held_loss
    peak = floor = None
    if mode == "profit" or peak_profit is not None or protection is not None:
        if not held_qty:
            raise ValueError("利润保护需要已成交持仓")
        ratio = _amount(protection, "保护比例")
        if not Decimal("0.50") <= ratio <= Decimal("0.75"):
            raise ValueError("保护比例应在 0.50 至 0.75 之间")
        peak = max(_amount(peak_profit, "本轮历史最高预计利润"), held_pnl)
        floor = peak * ratio
        profit_room = held_pnl - floor
        room = profit_room if mode == "profit" else min(room, profit_room)

    # 仅下调剩余计划。互斥路径各自试算，实际可同时成交的委托则累加。
    room -= fees
    capacity = max(ZERO, room)
    remaining = capacity
    rows = []
    for batch in batches:
        if not isinstance(batch, dict):
            raise ValueError("每个批次需提供 price 和 qty")
        price = _amount(batch.get("price"), "买入价", positive=True)
        qty = _integer(batch.get("qty"), "未执行计划股数", positive=True)
        pending = _integer(batch.get("pending_qty", 0), "未成交委托股数")
        if price <= stop or qty % lot:
            raise ValueError("买入价需高于止损价，计划股数需为整手")
        unit_risk = price - stop
        allowed = min(qty, _lot_floor(remaining, unit_risk, lot))
        if relation == "cumulative":
            # 前置批次无法补齐时，不能用零碎风险额度越过它执行后续批次。
            remaining = max(ZERO, remaining - unit_risk * qty)
        rows.append({
            "price": price, "qty": qty, "allowed_qty": allowed,
            "cash": price * qty, "risk": unit_risk * qty,
            "pending_qty": pending, "pending_excess": max(0, pending - allowed),
        })

    def exposure(key, *, adjusted=False):
        amounts, orders = [], []
        for row in rows:
            per_share = row["price"] if key == "cash" else row["price"] - stop
            quantity = row["allowed_qty"] if adjusted else row["qty"]
            amounts.append(per_share * quantity)
            orders.append(per_share * row["pending_qty"])
        if relation == "exclusive":
            return max(max(amounts), sum(orders))
        return sum(max(target, order) for target, order in zip(amounts, orders))

    requested_risk = exposure("risk")
    pending_conflict = any(row["pending_excess"] for row in rows) or (
        relation == "exclusive" and sum(row["pending_qty"] > 0 for row in rows) > 1
    )
    return {
        "relation": relation, "mode": mode, "batches": rows,
        "held_exit_profit": held_pnl, "peak_profit": peak, "protected_profit": floor,
        "additional_risk": capacity,
        "required_cash": exposure("cash"),
        "adjusted_cash": exposure("cash", adjusted=True),
        "planned_loss": max(ZERO, requested_risk - held_pnl),
        "planned_loss_with_fees": max(ZERO, requested_risk + fees - held_pnl),
        "exit_profit": held_pnl - requested_risk,
        "risk_left": max(ZERO, room - requested_risk),
        "risk_shortfall": max(ZERO, requested_risk - room),
        "within_budget": requested_risk <= room,
        "pending_conflict": pending_conflict,
    }


def _size_case(case, budget, lot, cash, stock_room):
    """按外部指定的风险分配试算一个新开仓方案，不隐含固定仓位比例。"""
    if not isinstance(case, dict):
        raise ValueError("方案需包含止损价、买点和独立评分")
    score = _amount(case.get("score"), "机会评分")
    stop = _amount(case.get("stop"), "止损价", positive=True)
    entries = case.get("entries")
    if not isinstance(entries, list) or not entries or not all(isinstance(x, dict) for x in entries):
        raise ValueError("请提供买点列表")
    relation = case.get("relation", "cumulative" if len(entries) == 1 else None)
    if relation not in ("cumulative", "exclusive"):
        raise ValueError("请明确买点关系")
    # 单个或互斥的入场路径各自可使用整笔预算。累计批次须提供明确分配。
    separate = len(entries) == 1 or relation == "exclusive"
    if any("risk_amount" in row for row in entries):
        if any("weight" in row for row in entries):
            raise ValueError("批次预算请统一填写金额或占比")
        amounts = [_amount(row.get("risk_amount"), "批次风险金额", positive=True) for row in entries]
        if (separate and any(n != budget for n in amounts)) or (not separate and sum(amounts) != budget):
            raise ValueError("批次风险金额与整笔预算不一致")
    else:
        weights = [
            _amount(row.get("weight", 1 if separate else None), "批次预算占比", positive=True)
            for row in entries
        ]
        if (separate and any(w != 1 for w in weights)) or (not separate and sum(weights) != 1):
            raise ValueError("累计批次的预算占比之和应为 1，互斥路径各为 1")
        amounts = [budget * weight for weight in weights]
    batches = []
    for item, amount in zip(entries, amounts):
        price = _amount(item.get("price"), "买入价", positive=True)
        if price <= stop:
            raise ValueError("买入价需高于止损价")
        qty = _lot_floor(amount, price - stop, lot)
        batches.append({"price": price, "qty": qty})
    if any(row["qty"] == 0 for row in batches):
        return {"score": score, "batches": batches, "status": "below_lot"}
    result = assess_plan(batches, stop=stop, budget=budget, relation=relation, lot=lot)
    needed = result["required_cash"]
    return {
        **result, "score": score, "stop": stop,
        "cash_gap": max(ZERO, needed - cash),
        "stock_gap": max(ZERO, needed - stock_room),
        "status": "fits" if needed <= min(cash, stock_room) else "shortfall",
    }


@_precise
def compare_plans(user: dict, independent: dict, *, budget, lot, cash, stock_room) -> dict:
    """同一快照分别核算两案。外部先独立评估，传入同尺度的质量与空间综合评分。"""
    args = (_amount(budget, "风险预算"), _integer(lot, "整手股数", positive=True),
            _amount(cash, "可自由安排资金"), _amount(stock_room, "剩余市值空间"))
    cases = {"user": _size_case(user, *args), "independent": _size_case(independent, *args)}
    fitting = [name for name, case in cases.items() if case["status"] == "fits"]
    if not fitting:
        preferred, reason = None, "no_complete_plan"
    elif len(fitting) == 1:
        preferred, reason = fitting[0], "only_complete_plan"
    else:
        ranked = sorted(fitting, key=lambda name: cases[name]["score"], reverse=True)
        if cases[ranked[0]]["score"] == cases[ranked[1]]["score"]:
            preferred, reason = None, "equal_scores"
        else:
            preferred, reason = ranked[0], "higher_score"
    return {**cases, "preferred": preferred, "reason": reason}


def _ranked_plans(account, plans, near_tie):
    if not isinstance(plans, list):
        raise ValueError("请传入同一账户的计划列表")
    seen = set()
    pending = []
    for plan in plans:
        if not isinstance(plan, dict) or plan.get("account") != account:
            raise ValueError("不能跨账户调动预留")
        key = plan.get("id")
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise ValueError("每个计划应有唯一编号")
        seen.add(key)
        if plan.get("confirmed") is not True:
            raise ValueError("草案不得参与自动调动")
        required = _amount(plan.get("required_cash"), "完整目标金额", positive=True)
        frozen = _amount(plan.get("frozen"), "已冻结款")
        reserved = _amount(plan.get("reserved"), "未冻结预留")
        if reserved + frozen > required:
            raise ValueError("冻结与预留超过目标，需先核对挂单和预留")
        pending.append({
            "id": key, "score": _amount(plan.get("score"), "机会评分"),
            "days": _amount(plan.get("days"), "预计占用天数"),
            "need": required - frozen, "risk": _amount(plan.get("risk"), "增量风险"),
            "reserved_before": reserved, "reserved": reserved, "frozen": frozen,
        })

    # 以每组最高分为锚点，避免两个相邻分差都很小而跨越整条排序。
    pending.sort(key=lambda row: row["score"], reverse=True)
    start = 0
    while start < len(pending):
        end = start + 1
        while end < len(pending) and pending[start]["score"] - pending[end]["score"] <= near_tie:
            end += 1
        yield from sorted(pending[start:end], key=lambda row: (
            row["days"], -row["score"], -row["reserved"], row["id"],
        ))
        start = end


@_precise
def allocate_reserves(account: str, plans: list[dict], *, cash, risk_room, stock_room,
                      near_tie, move_threshold) -> dict:
    """给同一账户的已确认计划重排未冻结预留，返回拟议变动，不写账户。

    cash 已扣券商冻结、未扣软件预留。市值及风险空间先扣实仓与挂单。
    评分和调动门槛须由外部提供。未到账的未来减持款不能计入现金。
    """
    _account(account)
    cash = _amount(cash, "券商可用现金")
    risk_room = _amount(risk_room, "剩余风险空间")
    stock_room = _amount(stock_room, "剩余市值空间")
    margin = _amount(move_threshold, "调动所需评分优势")
    ranked = list(_ranked_plans(account, plans, _amount(near_tie, "评分接近范围")))
    free = cash - sum(row["reserved"] for row in ranked)
    if free < 0:
        raise ValueError("现有预留超过可用现金，需先对账")
    transfers = []
    for i, row in enumerate(ranked):
        gap = row["need"] - row["reserved"]
        if row["risk"] > risk_room:
            row["status"] = "risk_limit"
        elif row["need"] > stock_room:
            row["status"] = "stock_limit"
        else:
            needed = max(ZERO, gap - free)
            donors = []
            if needed:
                for source in reversed(ranked[i + 1:]):
                    if row["score"] - source["score"] < margin:
                        continue
                    take = min(needed, source["reserved"])
                    if take:
                        donors.append((source, take))
                        needed -= take
                    if not needed:
                        break
            if needed:
                row["status"] = "cash_shortfall"
            else:
                # 先核实能凑足目标及风险预算，再整体生效。保留调出路径供通知。
                for source, take in donors:
                    source["reserved"] -= take
                    free += take
                    transfers.append({"from": source["id"], "to": row["id"], "amount": take})
                free -= gap
                row["reserved"] += gap
                stock_room -= row["need"]
                risk_room -= row["risk"]
                row["status"] = "funded"
        row["cash_gap"] = row["need"] - row["reserved"]
    return {
        "account": account, "plans": ranked, "transfers": transfers,
        "free_cash": free, "stock_room": stock_room, "risk_room": risk_room,
        "funded_count": sum(row["status"] == "funded" for row in ranked),
    }
