"""基于同一长桥流水的保留底仓、保护退出和盈利加仓对照实验。"""
from dataclasses import dataclass
from functools import lru_cache
from math import prod
from statistics import mean

from backtest.annual_simulation import Book, Settings, EPS, rounded, currency


@dataclass(frozen=True)
class Rule:
    # legacy 复现原盈利加仓，off 关闭，guard 只跟踪退出，add 同时买入。
    mode: str = "add"
    keep_last: bool = True
    trail: float = 2.
    fraction: float | None = None
    max_adds: int = 2
    weight: float = .15
    extra_slip: float = 0.
    exclude: tuple = ()
    skip_carried: bool = False
    only: tuple = ()
    split_exit: bool = False
    buffer: float = 0.
    intraday: bool = False
    fixed_core: bool = False

    def __post_init__(self):
        if self.mode not in {"legacy", "off", "guard", "add"}:
            raise ValueError("未知实验")
        if self.fraction is not None and not .5 <= self.fraction <= .75:
            raise ValueError("保护比例必须在 50% 到 75% 之间")
        if (not self.trail > 0 or not 0 < self.weight <= 1 or self.max_adds not in (1, 2)
                or self.buffer < 0 or self.extra_slip < 0):
            raise ValueError("移动保护距离、批数或仓位上限无效")


@dataclass
class Watch:
    stop: float
    original: float
    peak: float = 0.
    floor: float = 0.
    last: float = 0.
    count: int = 0
    realized: float = 0.
    breached: bool = False
    start: str = ""
    extra: float = 0.
    core_only: bool = False


def closing_features(m, k, day):
    """当日收盘产生指令，所有成交至少滞后一根本市场日线。"""
    signal = m.signal(k, day, True)
    if not signal:
        return None
    score, _, atr = signal
    idx = m.days[k].index(day)
    bars = m.bars[k]
    if idx < 20 or atr <= 0:
        return None
    rows = []
    for d in m.days[k][idx-20:idx+1]:
        ratio = prod(f for t, f in m.split[k].items() if d < t <= day)
        rows.append((bars[d]["high"]/ratio, bars[d]["close"]/ratio))
    price = rows[-1][1]
    high = max(r[0] for r in rows[:-1])
    avg = mean(r[1] for r in rows[1:])
    return price, atr, score == 3 and price > high, (price-avg)/atr


def features_for(m):
    return lru_cache(maxsize=None)(lambda k, d: closing_features(m, k, d))


class ProfitBook(Book):
    """除了实验指定的动作，成交、估值、拆股、汇率和预留均复用年度模型。"""

    def __init__(self, m, rule=Rule(), *, features=None, config=Settings()):
        super().__init__(m, config)
        self.rule = rule
        self.features = features or features_for(m)
        self.inherited = set(self.pos)
        self.watches, self.pending = {}, {}
        self.actions, self.closed, self.changes, self.rejections = [], [], [], []
        self.attempts = []
        self.marks = {}
        self.reason = ""

    def applies(self, k):
        return (k not in self.rule.exclude and (not self.rule.only or k in self.rule.only)
                and not (self.rule.skip_carried and k in self.inherited))

    def partial_sale(self, k, qty):
        # 只有历史交易仍在持有，且整手取整恰好会清仓时，才保留底仓。
        if (self.rule.keep_last and self.applies(k) and self.pos[k] > 0
                and qty >= self.pos[k]-EPS and self.pos[k] >= self.lots[k]
                and self.px[k] > self.cost[k] and self.score(k) == 3):
            self.residual[k] = 0
            self.events["keep_core"] += 1
            self.changes.append((self.day, k, "keep", self.lots[k], self.px[k]))
            return self.pos[k]-self.lots[k]
        return qty

    def proposal(self, k, contract=None):
        if self.rule.mode != "legacy" and self.applies(k) and self.pos[k]:
            if k in self.watches or self.targets.get(k, 0) <= self.pos[k]:
                return 0, 0, "profit"
        return super().proposal(k, contract)

    def trade(self, k, qty, fee):
        if not qty:
            return
        old = self.pos[k]
        price = self.px[k]
        watch = self.watches.get(k)
        if watch and qty < 0:
            watch.realized += (-qty)*(price-self.cost[k])-fee
            watch.extra = max(0., watch.extra+qty)
        super().trade(k, qty, fee)
        self.changes.append((self.day, k, self.reason or ("buy" if qty > 0 else "sell"), qty, price))
        if old and not self.pos[k]:
            self.inherited.discard(k)
            self.pending.pop(k, None)
            if watch:
                self.closed.append(dict(k=k, start=watch.start, end=self.day, reason=self.reason or "sell",
                                        realized=watch.realized, floor=watch.floor, count=watch.count,
                                        shortfall=max(0., watch.floor-watch.realized)/self.fx_of(k)))
                del self.watches[k]

    def charge(self, k, p, q):
        return (15 if k.endswith(".HK") else 1) + p*q*(
            self.cfg.friction+self.cfg.extra_fee+self.rule.extra_slip)

    def at_stop(self, k, stop):
        return ((stop-self.cost[k])*self.pos[k]-self.charge(k, stop, self.pos[k]))

    def size_add(self, k, stop, ratio, atr=0.):
        """用报价币种核算净利润下限，既不重复使用已兑现收益，也不扣两次费用。"""
        p, old, lot = self.px[k], self.pos[k], self.lots[k]
        w = self.watches.get(k)
        net = self.at_stop(k, stop)
        peak = max(net, w.peak if w else 0.)
        floor = peak*ratio
        test_price = stop-self.rule.buffer*atr
        if net <= 0 or net < floor or p <= stop:
            return 0, "protection", floor, net
        ceiling = (w.original if w else old)*2
        batch = min(max(lot, rounded(old/2, lot)), ceiling-old)
        cap = self.nav()*self.fx_of(k)*self.rule.weight
        q = rounded(min(batch, cap/p-old), lot)
        if q < lot:
            return 0, "weight", floor, net
        while q >= lot:
            fee = self.charge(k, p, q)
            projected = ((test_price-self.cost[k])*old - (p-test_price)*q
                         - fee-self.charge(k, test_price, old+q))
            if projected+EPS < floor:
                reason = "protection"
            elif (old+q)*p > cap-self.rule.weight*(fee+.0005*p*q):
                reason = "weight"
            elif (q*p+1.31*(fee+.0005*p*q))/self.fx_of(k) > self.available(k):
                reason = "cash"
            else:
                return q, "", floor, projected
            q -= lot
        return 0, reason, floor, net

    def unwind(self, k):
        """探索组。优先卖出新增份额，若按现价连原保护额也达不到则全部退出。"""
        w = self.watches[k]
        price = self.px[k]
        if self.rule.split_exit and not w.core_only and w.extra < self.pos[k]:
            q = w.extra
            left = self.pos[k]-q
            realized = w.realized + ((price-self.cost[k])*q-self.charge(k, price, q) if q else 0.)
            minimum = 15 if k.endswith(".HK") else 1.
            rate = self.cfg.friction+self.cfg.extra_fee+self.rule.extra_slip
            limit = (self.cost[k]+(w.floor-realized+minimum)/left)/(1.-rate)
            if price > limit:
                if q:
                    self.reason = "reduce"
                    self.trade(k, -q, self.charge(k, price, q))
                    self.reason = ""
                w.breached = False
                w.core_only = True
                w.stop = max(0., limit)
                self.events["core_retained"] += 1
                return
        self.reason = "exit"
        self.trade(k, -self.pos[k], self.charge(k, price, self.pos[k]))
        self.events["exit"] += 1
        self.reason = ""

    def allow_profit(self, k, signal_day):
        """子类只筛选新增股份，保留同一保护跟踪和机会计次。"""
        return True

    def after_open(self, opened):
        for k in sorted(opened & self.watches.keys()):
            w = self.watches[k]
            if self.pos[k] and (w.breached or (self.rule.intraday and self.px[k] <= w.stop)):
                self.pending.pop(k, None)
                self.unwind(k)
        # 同时出现突破时按距均线的 ATR 倍数排序，优先没有过热的机会。
        for k in sorted(opened & self.pending.keys(), key=lambda k: (self.pending[k][3], k)):
            signal_day, stop, atr, stretch = self.pending.pop(k)
            if not self.pos[k] or self.original[k] <= 0 or self.targets.get(k, 0) > self.pos[k]:
                continue
            w = self.watches.get(k)
            if w and (w.core_only or w.count >= self.rule.max_adds or self.px[k] < w.last+atr):
                continue
            ratio = self.rule.fraction or (.75 if stretch > 2 else .5)
            q, why, floor, projected = self.size_add(k, stop, ratio, atr)
            lot = self.lots[k]
            self.attempts.append(dict(day=self.day, k=k, qty=q, why=why, stop=stop, price=self.px[k],
                                      ratio=ratio, floor=floor, lot=lot,
                                      weight=(self.pos[k]+lot)*self.px[k]/self.fx_of(k)/self.nav()*100))
            if not q:
                self.rejections.append((self.day, k, why))
                continue
            if not w:
                w = self.watches[k] = Watch(stop, self.pos[k], start=self.day)
            w.peak = max(w.peak, self.at_stop(k, stop))
            w.count += 1
            w.last = self.px[k]
            if self.rule.mode == "guard" or not self.allow_profit(k, signal_day):
                self.events["guard"] += 1
                continue
            w.floor = floor
            w.extra += q
            self.reason = "pyramid"
            before, cost = self.pos[k], self.cost[k]
            self.trade(k, q, self.charge(k, self.px[k], q))
            self.reason = ""
            self.targets.pop(k, None)
            self.reserve.pop(k, None)
            self.wait.pop(k, None)
            if (self.room() < -EPS or self.at_stop(k, stop)+EPS < floor
                    or self.pos[k]*self.px[k] > self.nav()*self.fx_of(k)*self.rule.weight+EPS):
                raise ValueError("加仓后未满足资金或保护约束")
            self.events["pyramid"] += 1
            self.actions.append(dict(k=k, signal=signal_day, day=self.day, before=before, cost=cost,
                                     price=self.px[k], qty=q, stop=stop, floor=floor, ratio=ratio,
                                     projected=projected, peak=w.peak))

    def before_close(self, market):
        """仅供对照。无逐笔行情，同日既有订单在先，低点触价只结算一次。"""
        if not self.rule.intraday:
            return
        for k in sorted(self.watches):
            if currency(k) != market or self.day not in self.m.bars[k]:
                continue
            low = self.m.bars[k][self.day]["low"]
            if low <= self.watches[k].stop:
                self.px[k] = self.watches[k].stop
                self.unwind(k)
                self.events["touch"] += 1

    def session(self, day, prev):
        for k in self.pending.keys() | self.watches.keys():
            f = self.m.split[k].get(day, 1.)
            if f != 1:
                if k in self.watches:
                    w = self.watches[k]
                    w.stop /= f
                    w.last /= f
                    w.original *= f
                    w.extra *= f
                if k in self.pending:
                    d, stop, atr, z = self.pending[k]
                    self.pending[k] = d, stop/f, atr/f, z
        super().session(day, prev)
        self.marks[day] = self.pos.copy()
        if self.rule.mode not in {"guard", "add"}:
            return
        for k in self.pos:
            if day not in self.m.bars[k] or not self.applies(k):
                continue
            w = self.watches.get(k)
            if w and self.px[k] <= w.stop:
                w.breached = True
                self.pending.pop(k, None)
                continue
            if w and w.core_only:
                structure = self.m.signal(k, day, True)
                if structure and not self.rule.fixed_core:
                    w.stop = max(w.stop, structure[1])
                continue
            data = self.features(k, day)
            if not data:
                continue
            close, atr, breakout, stretch = data
            stop = close-self.rule.trail*atr
            if w:
                w.stop = stop = max(stop, w.stop)
                w.peak = max(w.peak, self.at_stop(k, stop))
            if (breakout and stop > self.cost[k] and self.targets.get(k, 0) <= self.pos[k]
                    and self.original[k] > 0 and self.pos[k] >= self.lots[k]):
                self.pending[k] = day, stop, atr, stretch
