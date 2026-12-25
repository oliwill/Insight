"""长桥双币种、交易日口径的年度实验。没有交易接口或文件写入。"""
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
import math
from statistics import mean
from zoneinfo import ZoneInfo

START = "2025-12-31"
END = "2026-12-22"
EPS = 1e-7


def symbol(code):
    token, market = code.rsplit(".", 1)
    return token.zfill(5) + ".HK" if market == "HK" else code


def currency(code):
    return "HKD" if code.endswith(".HK") else "USD"


def match_orders(orders, statements, *, end=END):
    """同价重复合约只做等价组匹配，拒绝非唯一费率及未消耗合约。"""
    rows = defaultdict(list)
    for snap in statements:
        for r in snap["trades"]:
            if START < r["date"] <= end:
                rows[r["symbol"], r["side"], r["qty"]].append(r)
    ledger, audit = defaultdict(list), Counter()
    zones = {"USD": ZoneInfo("America/New_York"), "HKD": ZoneInfo("Asia/Hong_Kong")}
    for o in sorted(orders, key=lambda x: x["end"]):
        k, day = o["symbol"], o["date"]
        if not START < day <= end or o["qty"] <= 0 or o["gross"] <= 0:
            raise ValueError("成交日期或金额异常")
        pool = rows[k, o["side"], o["qty"]]
        candidates = [r for r in pool if abs(o["gross"]-r["gross"]) <= .00501 and
                      0 <= (date.fromisoformat(r["date"])-date.fromisoformat(day)).days <= 1]
        same = [r for r in candidates if r["date"] == day]
        candidates = same or candidates
        if len({(r["gross"], r["fee"]) for r in candidates}) != 1:
            raise ValueError(f"{day} 找不到等价唯一的结算金额")
        t = candidates[0]
        pool.remove(t)
        audit["next_date" if not same else "same_date"] += 1
        audit["fills"] += o["count"]
        stamp = datetime.fromtimestamp(o["end"], zones[t["currency"]])
        early = (stamp.hour, stamp.minute) < (9, 30)
        audit["early"] += int(early)
        ledger[day].append(dict(t, date=day, price=t["gross"]/t["qty"], early=early))
    if any(rows.values()):
        raise ValueError("存在未匹配合约")
    by_key = Counter((o["symbol"], o["side"], o["qty"], o["date"], round(o["gross"], 4))
                     for o in orders)
    audit["duplicates"] = sum(n for n in by_key.values() if n > 1)
    return ledger, audit


class Market:
    def __init__(self, read, *, end=END):
        daily, tail = read("daily"), read("tail")
        if (daily[0]["date"] != START or daily[-1]["date"] != end or
                any(r["gaps"] for r in daily+[tail])):
            raise ValueError("结单日期或完整性异常")
        self.bars = {symbol(k): {x["date"]: x for x in series} for k, series in read("bars").items()}
        self.days = {k: sorted(v) for k, v in self.bars.items()}
        self.dates = [START]+sorted({d for days in self.days.values() for d in days if START < d <= end})
        self.lots = {symbol(k): v for k, v in read("lots").items()}
        self.split = defaultdict(dict)
        for k, events in read("splits").items():
            for e in events:
                self.split[symbol(k)][e["date"]] = e["after"]/e["before"]
        self.initial = daily[0]
        self.carried = [x for s in daily[1:] for x in s["trades"] if x["date"] == START]
        self.final = {k: v["qty"] for k, v in tail["holdings"].items() if not k.endswith(".MMF")}
        self.ledger, self.audit = match_orders(read("orders"), daily+[tail], end=end)
        self.fx, self.flows = {}, defaultdict(list)
        for s in daily:
            self.fx[s["date"]] = s["fx"]
            for f in s["flows"]:
                if f["biz_code"] not in {"LCMECR", "LCMEDR", "LCDIV", "LCOTHER", "LINTDR",
                                         "LMMFP", "LMMFR"}:
                    raise ValueError("存在未支持的出入金，不能使用无现金流净值算法")
                self.flows[s["date"]].append(f)
        if set(self.ledger).difference(self.dates) or set(self.flows).difference(self.dates):
            raise ValueError("存在日历外交易或现金流")
        self.ref = read("reference_hk")
        self.signal = lru_cache(maxsize=None)(self._signal)

    def _signal(self, k, day, include_close=False):
        """只取信号日之前的完整日线，按当时已生效拆合调整。"""
        end = bisect_left(self.days[k], day)
        if include_close and day in self.bars[k]:
            end += 1
        history = []
        for d in self.days[k][max(0, end-30):end]:
            r = self.bars[k][d]
            if not r["low"] <= r["open"] <= r["high"]:
                continue
            div = math.prod(f for t, f in self.split[k].items() if d < t <= day)
            history.append([r[x]/div for x in ("close", "low", "high")])
        return indicator(history)


def indicator(history):
    if len(history) < 25:
        return None
    close = [c for c, _, _ in history]
    ma = mean(close[-20:])
    score = int(close[-1] > ma) + int(ma > mean(close[-25:-5])) + int(close[-1] > close[-21])
    atr = mean(max(high, close[i-1])-min(low, close[i-1])
               for i in range(-14, 0) for _, low, high in [history[i]])
    return score, min(x[1] for x in history[-20:]), atr


@dataclass(frozen=True)
class Settings:
    mode: str = "rotation"
    risk: float = .005
    stop: str = "structure"
    apr: float = .06
    friction: float = .0015
    extra_fee: float = 0.
    first: float = .60
    max_weight: float = .15
    stock_cap: float = 1.30
    debt_cap: float = .30
    odd_lot_sales: bool = False
    sale_rounding: str = "carry"
    keep_income: bool = True
    uniform_risk: bool = False
    scale_buys: float = 1.
    portfolio_budget: float | None = None


def rounded(qty, lot):
    return max(0, math.floor((qty+EPS)/lot)*lot)


def performance(dates, wealth):
    if len(dates) != len(wealth) or not wealth or min(wealth) <= 0:
        raise ValueError("无效净值序列")
    high = top = bottom = 0
    dd = []
    for i, value in enumerate(wealth):
        if value > wealth[high]:
            high = i
        dd.append(100*(value/wealth[high]-1))
        if dd[i] < dd[bottom]:
            top, bottom = high, i
    return dict(returns=[round(100*(x/wealth[0]-1), 5) for x in wealth],
                drawdowns=[round(d, 5) for d in dd],
                total_return=round(100*(wealth[-1]/wealth[0]-1), 5),
                max_drawdown=round(dd[bottom], 5), peak=dates[top], trough=dates[bottom])


class Book:
    def __init__(self, m, config):
        self.m, self.cfg = m, config
        self.actual = config.mode == "actual"
        self.rotate = config.mode == "rotation"
        self.size = config.mode in {"sizing", "rotation"}
        if not self.size and config.mode not in {"actual", "caps"}:
            raise ValueError("未知实验")
        self.day, self.fx = START, m.initial["fx"]
        self.cash = m.initial["cash"].copy()
        self.pos, self.cost, self.px = Counter(), {}, {}
        self.residual = Counter()
        self.lots = m.lots.copy()
        self.targets, self.reserve, self.wait = {}, {}, {}
        self.budgets, self.peaks = {}, Counter()
        self.events, self.amount = Counter(), Counter()
        self.first_entry = None
        for k, r in m.initial["holdings"].items():
            self.pos[k] = r["qty"]
            if currency(k) == "HKD":
                self.lots[k] = math.gcd(int(r["qty"]), m.lots[k])
            d = max(d for d in m.days[k] if d <= START)
            self.px[k] = self.cost[k] = m.bars[k][d]["close"]
        for t in m.carried:
            k, sign = t["symbol"], (1 if t["side"] == "BUY" else -1)
            self.cash[currency(k)] -= sign*t["gross"]+t["fee"]
            self.pos[k] += sign*t["qty"]
            if not self.pos[k]:
                del self.pos[k]
        self.original = self.pos.copy()
        self.initial = self.nav()
        if config.portfolio_budget is not None:
            # 探索性对照。老仓以期初可见的结构距离计占用，保持到该轮清仓。
            for k, q in self.pos.items():
                signal = m.signal(k, m.dates[1])
                if not signal:
                    self.budgets[k] = self.initial*self.cfg.risk*self.fx_of(k)
                else:
                    _, low, atr = signal
                    self.budgets[k] = q*max(atr, self.px[k]-low)
        self.attribution = Counter({k: -q*self.px[k]/self.fx_of(k) for k, q in self.pos.items()})
        self.wealth, self.weights, self.debts, self.counts = [self.initial], [], [], []
        self.opening_weight = self.stocks()/self.initial
        self.mmf = 0.

    def fx_of(self, k):
        return self.fx if currency(k) == "HKD" else 1.

    def stocks(self):
        return sum(self.px[k]*q/self.fx_of(k) for k, q in self.pos.items())

    def nav(self):
        return self.stocks() + self.cash["USD"] + self.cash["HKD"]/self.fx

    def debt(self):
        return max(0., -self.cash["USD"])+max(0., -self.cash["HKD"])/self.fx

    def sweep(self):
        """假设正余额可用于跨币种还款。"""
        u, h = self.cash["USD"], self.cash["HKD"]/self.fx
        if self.actual or u*h >= 0:
            return
        source, dest = ("HKD", "USD") if h > 0 else ("USD", "HKD")
        mult = self.fx if source == "HKD" else 1.
        value = min(max(u, h), -min(u, h)/.9995)
        self.cash[source] -= value*mult
        self.cash[dest] += value*.9995*(self.fx/mult)
        self.amount["conversion"] += value*.0005

    def room(self):
        nav, stocks = self.nav(), self.stocks()
        positive = max(0., self.cash["USD"]) + max(0., self.cash["HKD"])/self.fx
        return min(self.cfg.stock_cap*nav-stocks, self.cfg.debt_cap*nav-self.debt()+positive)

    def trade(self, k, qty, fee):
        """qty 带方向，fee 以报价币种计。"""
        if abs(qty) < EPS:
            return
        price, old = self.px[k], self.pos[k]
        if old + qty < -EPS:
            raise ValueError(f"{self.day} 持仓不足")
        if qty > 0:
            self.cost[k] = (self.cost.get(k, 0)*old+price*qty+fee)/(old+qty)
        self.cash[currency(k)] -= qty*price+fee
        self.amount["gross"] += abs(qty)*price/self.fx_of(k)
        self.amount["fees"] += fee/self.fx_of(k)
        self.attribution[k] -= (qty*price+fee)/self.fx_of(k)
        self.events["orders"] += 1
        self.pos[k] += qty
        if self.pos[k] <= EPS:
            del self.pos[k]
            self.residual.pop(k, None)
            self.peaks.pop(k, None)
            self.budgets.pop(k, None)
            self.targets.pop(k, None)
            self.reserve.pop(k, None)
        self.sweep()

    def fee(self, k, qty, contract=None):
        if not qty:
            return 0.
        value = self.px[k]*qty
        if contract:
            floor = min(contract["fee"], 15. if currency(k) == "HKD" else 1.)
            charge = max(floor, contract["fee"]*qty/contract["qty"])
        else:
            charge = (15. if currency(k) == "HKD" else 1.)+value*self.cfg.friction
        return charge + value*self.cfg.extra_fee

    def reductions(self):
        """开市前按组合分摊，不让先开市的港股独自承担全账户的缺口。"""
        if self.room() >= -EPS:
            return {}
        fraction = min(1., -self.room()/self.stocks())
        lots = {k: (1 if self.cfg.odd_lot_sales else self.lots[k]) for k in self.pos}
        sales = {k: rounded(q*fraction, lots[k]) for k, q in self.pos.items()}

        def released(k, q):
            return (q*self.px[k]-1.31*self.fee(k, q))/self.fx_of(k)

        gap = -self.room()-sum(released(k, q) for k, q in sales.items())
        # 最大余数补齐，允许清掉已持有的非整手尾仓。
        for k in sorted(sales, key=lambda k: (-(self.pos[k]*fraction-sales[k])/lots[k], k)):
            if gap <= 0:
                break
            q = min(self.pos[k], sales[k]+lots[k])
            delta = released(k, q)-released(k, sales[k])
            if delta > 0:
                gap -= delta
                sales[k] = q
        return {k: q for k, q in sales.items() if q}

    def score(self, k):
        signal = self.m.signal(k, self.day)
        return signal[0] if signal else -1

    def proposal(self, k, contract=None):
        signal = self.m.signal(k, self.day)
        if not signal:
            return 0, 0, "missing"
        score, low, atr = signal
        p, nav, fx = self.px[k], self.nav(), self.fx_of(k)
        if self.cfg.stop == "structure":
            distance = max(atr, p-low) if p > low else 0
        elif self.cfg.stop == "atr":
            distance = 2.5*atr
        elif self.cfg.stop == "fixed":
            distance = .07*p
        else:
            raise ValueError("未知失效价模型")
        if not 0 < distance < p:
            return 0, 0, "invalid"
        budget = nav*self.cfg.risk*fx*(1.5 if score == 3 and not self.cfg.uniform_risk else 1.)
        budget = min(budget, self.budgets.get(k, budget))
        lot, held = self.lots[k], self.pos[k]
        ceiling = rounded(nav*self.cfg.max_weight*fx/p, lot)

        def fit(limit, allowance):
            q = rounded(min(limit, allowance/distance), lot)
            while q and distance*q+self.fee(k, q, contract) > allowance+EPS:
                q -= lot
            return q

        if not held:
            target = fit(ceiling, budget)
            first = min(target, max(lot, rounded(target*self.cfg.first, lot)))
            return first, target, "entry"
        stop = p-distance
        at_stop = (stop-self.cost[k])*held
        remaining = self.targets.get(k, 0)-held
        if remaining > 0:
            # 尚未补齐计划的部分不能动用老仓盈利。
            q = fit(min(remaining, ceiling-held), budget+min(0, at_stop))
            kind = "planned"
        else:
            # 以各次买入决策时重建的失效位作为确认点，基准在清仓前不重置。
            self.peaks[k] = max(self.peaks[k], at_stop)
            protected = self.peaks[k]*(.75-score/12)
            q = fit(ceiling-held, at_stop-protected)
            kind = "profit"
        return q, q, kind

    def available(self, k):
        return self.room()-sum(v for key, v in self.reserve.items() if key != k)

    def fund(self, k, need, opened):
        if not self.rotate or need <= self.available(k):
            return
        score = self.score(k)
        release = sorted((key for key in self.reserve if key != k and self.score(key) < score),
                         key=lambda key: (self.score(key), key))
        def release_needed():
            for key in release:
                gap = need-self.available(k)
                if gap <= EPS:
                    break
                if key in self.reserve:
                    self.reserve[key] = max(0, self.reserve[key]-gap)
                    if self.reserve[key] <= EPS:
                        del self.reserve[key]
                    self.events["release"] += 1

        gap = need-self.available(k)-sum(self.reserve[key] for key in release)
        if gap <= 0:
            release_needed()
            return
        if opened is None:
            return
        # 同一市场下个开盘同时成交。先构造能完成目标的方案，再处理卖出。
        sales = []
        for key in sorted(self.pos.keys() & opened, key=lambda x: (self.score(x), x)):
            if key == k or self.score(key) < 0:
                continue
            qty = self.pos[key]
            value = qty*self.px[key]
            threshold = 2 + int(self.fee(key, qty)/value > .01)
            if score-self.score(key) < threshold:
                continue
            net = (value-1.31*self.fee(key, qty))/self.fx_of(key)
            if net <= 0:
                continue
            lot = self.lots[key]
            q = min(qty, math.ceil((gap+.01)*qty/net/lot)*lot)
            fee = self.fee(key, q)
            gap -= (q*self.px[key]-1.31*fee)/self.fx_of(key)
            sales.append((key, q, fee))
            if gap <= 0:
                for code, shares, cost in sales:
                    self.trade(code, -shares, cost)
                    self.events["donors"] += 1
                release_needed()
                return

    def buy(self, k, t, opened=None):
        lot, p, fx = self.lots[k], self.px[k], self.fx_of(k)
        if self.size:
            q, target, kind = self.proposal(k, t)
            if not q:
                self.events["no_size"] += 1
                return
            strong = self.score(k) == 3 and not self.cfg.uniform_risk
            new_budget = self.nav()*self.cfg.risk*(1.5 if strong else 1.)
            if self.cfg.portfolio_budget is not None:
                used = sum(v/self.fx_of(key) for key, v in self.budgets.items())
                proposed = used + (new_budget if kind == "entry" else 0.)
                if proposed > self.cfg.portfolio_budget*self.nav()+EPS:
                    self.events["risk_blocked"] += 1
                    return
            need = (p*target+1.31*(self.fee(k, target, t)+.0005*p*target))/fx
            self.fund(k, need, opened)
            if need > self.available(k)+EPS:
                self.events["no_room"] += 1
                if self.rotate and opened is None and self.score(k) >= 2:
                    self.wait[k] = self.day
                return
        else:
            q = min(rounded(t["qty"]*self.cfg.scale_buys, lot), rounded(self.room()*fx/p, lot))
            while q and (q*p+1.31*(self.fee(k, q, t)+.0005*p*q))/fx > self.room():
                q = max(0, q-lot)
            if not q:
                return
            kind, target = "original", q
        if kind == "entry":
            if self.first_entry is None:
                self.first_entry = self.day
            self.targets[k] = target
            self.budgets[k] = new_budget*fx
        self.trade(k, q, self.fee(k, q, t))
        if self.room() < -EPS:
            raise ValueError("模拟买入越过上限")
        self.events[kind] += 1
        if opened is not None:
            self.events["deferred"] += 1
        self.wait.pop(k, None)
        if self.size:
            pending = max(0, self.targets.get(k, 0)-self.pos[k])
            if pending:
                self.reserve[k] = pending*p/fx
            else:
                self.reserve.pop(k, None)

    def fill(self, t):
        k, qty = t["symbol"], t["qty"]
        if currency(k) == "HKD":
            # 当时的真实合约可能小于现行每手股数，按当笔可观察数量近似，不查未来成交。
            self.lots[k] = math.gcd(self.m.lots[k], int(qty))
        old = self.original[k]
        self.px[k] = t["price"]
        buy = t["side"] == "BUY"
        self.original[k] += qty if buy else -qty
        if self.original[k] < -EPS:
            raise ValueError(f"{self.day} 原交易出现负数量")
        if self.actual:
            self.trade(k, qty if buy else -qty, t["fee"])
        elif buy:
            self.buy(k, t)
        else:
            self.wait.pop(k, None)
            lot = self.lots[k]
            if old <= qty+EPS:
                q = self.full_sale(k, self.pos[k])
            else:
                # 记录理论剩余仓位和实有整手之间的差，避免反复取整吞掉小额减仓。
                left = max(0, self.pos[k]+self.residual[k])*(1-qty/old)
                bias = 0 if self.cfg.sale_rounding == "floor" else .5*lot
                q = min(self.pos[k], rounded(self.pos[k]-left+bias, lot))
                if self.cfg.sale_rounding == "carry":
                    self.residual[k] = left-(self.pos[k]-q)
                q = self.partial_sale(k, q)
            self.trade(k, -q, self.fee(k, q, t))
            # 真实卖出表示开始兑现，取消剩余加仓预留。
            self.targets.pop(k, None)
            self.reserve.pop(k, None)

    def full_sale(self, k, qty):
        """默认跟随原账户清仓。"""
        return qty

    def partial_sale(self, k, qty):
        """只对原账户未清仓的分批卖出调用。"""
        return qty

    def after_open(self, opened):
        """可选实验入口。在开盘降杠杆和已排队的调仓之后运行。"""

    def before_queue(self, opened):
        """先执行已确定的退出，避免重复卖股筹资。"""

    def queue_key(self, k):
        return -self.score(k), k

    def opening_symbols(self):
        return self.pos.keys() | self.wait.keys()

    def before_close(self, market):
        """可选日内退出实验。在原交易处理后结算，不能影响当日先前的决策。"""

    def session(self, day, prev):
        self.day = day
        if not self.actual:
            interest = self.debt()*self.cfg.apr*(date.fromisoformat(day)-date.fromisoformat(prev)).days/365
            self.cash["USD"] -= interest
            self.amount["interest"] += interest
        for k in list(self.original):
            ratio = self.m.split[k].get(day, 1.)
            if ratio != 1 and (self.original[k] or k in self.pos):
                self.original[k] *= ratio
                if k in self.pos:
                    self.pos[k] *= ratio
                    self.cost[k] /= ratio
                    self.px[k] /= ratio
                    self.residual[k] *= ratio
                    if k in self.targets:
                        self.targets[k] *= ratio

        sales = {} if self.actual else self.reductions()
        for market in ("HKD", "USD"):
            orders = [t for t in self.m.ledger.get(day, []) if t["currency"] == market]
            for t in orders:
                if t.get("early"):
                    self.fill(t)
            opened = {k for k in self.opening_symbols()
                      if currency(k) == market and day in self.m.bars[k]}
            if not self.actual:
                for k in opened:
                    row = self.m.bars[k][day]
                    if not row["open"] > 0:
                        raise ValueError("缺少有效开盘价")
                    self.px[k] = row["open"]
                for k in sorted(opened & sales.keys()):
                    q = min(self.pos[k], sales[k])
                    self.trade(k, -q, self.fee(k, q))
                    self.events["trim"] += 1
                self.before_queue(opened)
                for k in sorted(opened & self.wait.keys(), key=self.queue_key):
                    if self.wait[k] == day:
                        continue
                    self.wait.pop(k)
                    if self.original[k] > EPS:
                        self.buy(k, None, opened)
                self.after_open(opened)
            for t in orders:
                if not t.get("early"):
                    self.fill(t)
            self.before_close(market)
            for k in self.pos:
                if currency(k) == market and day in self.m.bars[k]:
                    self.px[k] = self.m.bars[k][day]["close"]

        self.fx = self.m.fx.get(day, self.fx)
        for f in self.m.flows.get(day, []):
            type_, amount = f["biz_code"], f["amount"]
            if type_ in {"LMMFP", "LMMFR"}:
                # MMF 视为现金，收回超过本金的部分计现金收益。
                self.mmf -= amount
                if self.mmf < 0:
                    self.cash["USD"] -= self.mmf
                    self.mmf = 0.
            elif self.actual or type_ == "LCOTHER" or (type_ == "LCDIV" and self.cfg.keep_income):
                self.cash[f["currency"]] += amount
                if type_ == "LINTDR":
                    self.amount["interest"] -= amount/(self.fx if f["currency"] == "HKD" else 1.)
        self.sweep()
        nav = self.nav()
        if nav <= 0:
            raise ValueError("模拟资不抵债")
        self.wealth.append(nav)
        self.weights.append(self.stocks()/nav)
        self.debts.append(self.debt()/nav)
        self.counts.append(len(self.pos))
        if self.room() < -EPS:
            self.events["passive"] += 1

    def run(self):
        for prev, day in zip(self.m.dates, self.m.dates[1:]):
            self.session(day, prev)
        if self.actual and (+self.pos != Counter(self.m.final) or abs(self.mmf) > .01):
            raise ValueError("期末股数或货币基金与尾单不符")
        for k, q in self.pos.items():
            self.attribution[k] += q*self.px[k]/self.fx_of(k)
        return self

    def result(self):
        return dict(**performance(self.m.dates, self.wealth),
                    turnover=round(self.amount["gross"]/self.initial, 2),
                    first_entry=self.first_entry,
                    avg_weight=round(100*mean(self.weights), 2), avg_count=round(mean(self.counts), 2),
                    max_weight=round(100*max(self.weights), 2), avg_debt=round(100*mean(self.debts), 2),
                    fees_pct=round(100*self.amount["fees"]/self.initial, 3),
                    interest_pct=round(100*self.amount["interest"]/self.initial, 3),
                    events=dict(self.events))
