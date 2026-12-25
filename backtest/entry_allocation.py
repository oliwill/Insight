"""首仓、计划内加仓与资金轮动。所有金额在单股计划内使用报价币，组合用美元。"""
from bisect import bisect_left
from dataclasses import dataclass
from math import ceil, floor

from backtest.annual_simulation import EPS, Settings, currency
from backtest.profit_replay import ProfitBook, Rule


@dataclass(frozen=True)
class Allocation:
    first: float | None = None
    normal: float = .005
    premium: float = .01
    funding: str = "rotate"
    expiry: int = 10
    auto: bool = False
    stops: bool = False
    protect_strong: bool = False
    neutral: tuple = ()
    profit: str = "add"
    gap: int = 2
    padding: float = .5
    allow_retest: bool = False

    def __post_init__(self):
        if (self.first is not None and not 0 < self.first <= 1 or self.expiry < 1
                or self.padding < 0 or not 0 < self.normal <= self.premium < 1 or self.gap < 1
                or self.funding not in ("rotate", "release", "hold", "retry")):
            raise ValueError("无效的首仓试验参数")


@dataclass(frozen=True)
class Grade:
    rank: int = 0
    premium: bool = False
    asof: str = ""


def grade(ev, k, day):
    i = bisect_left(ev.m.days[k], day)
    if not i:
        return Grade()
    prior = ev.m.days[k][i-1]
    s = ev.signals[k].get(prior)
    if s is None:
        return Grade()
    r = ev.at(k, prior)
    aligned = s.price > s.short > s.long
    sector = r["industry"] is True
    earnings = r["fund"] is True and (r["operating"] or 0) > 0
    rank = sum((s.price > s.long, aligned, sector, earnings, s.state in {"突破", "修复"}))
    return Grade(rank, aligned and (sector or earnings), prior)


@dataclass
class Plan:
    price: float
    stop: float
    ceiling: float
    budget: float
    first: int
    extra: int
    debit: float
    reserve: float
    loss: float
    day: str
    premium: bool
    first_fee: float

    @property
    def qty(self):
        return self.first+self.extra

    def split(self, f):
        self.first *= f
        self.extra *= f
        self.price /= f
        self.stop /= f
        self.ceiling /= f


def parts(n, fraction):
    if fraction == 1 or n == 1:
        return n, 0
    first = max(1, min(n-1, floor(n*fraction+.5)))
    return first, n-first


def size_plan(day, nav, p, stop, atr, lot, premium, spec, fee, limit=.15, capacity=None):
    """从同一个风险上限反推两批手数。fee(price, qty) 涵盖每次的固定和可变成本。"""
    if not (nav > 0 and p > stop > 0 and lot >= 1 and atr > 0):
        return None
    ceiling = p+spec.padding*atr
    budget = nav*(spec.premium if premium else spec.normal)
    share = spec.first or (2/3 if premium else .5)
    bound = floor(min(limit*nav/p, budget/(p-stop))/lot)
    for n in range(bound, 0, -1):
        a, b = parts(n, share)
        a, b = a*lot, b*lot
        cost1, cost2 = fee(p, a), fee(ceiling, b) if b else 0
        out = fee(stop, a+b)
        loss = a*(p-stop)+b*(ceiling-stop)+cost1+cost2+out
        paid, reserve = p*a+cost1, ceiling*b+cost2
        if loss > budget+EPS or (a+b)*(ceiling if b else p) > limit*(nav-cost1-cost2):
            continue
        if capacity is not None and paid+reserve > capacity:
            return None
        return Plan(p, stop, ceiling, budget, a, b, paid, reserve, loss, day, premium, cost1)
    return None


class AllocationBook(ProfitBook):
    def __init__(self, m, grades, spec=Allocation(), *, features=None, config=Settings()):
        super().__init__(m, Rule(mode=spec.profit), features=features, config=config)
        self.grades, self.spec = grades, spec
        self.plans, self.fences = {}, {}
        self.entries, self.additions, self.releases, self.moves, self.blocks = [], [], [], [], []
        self.daily_reserved, self.trims = [], []
        self.stopping = set()

    def quality(self, k):
        return self.grades(k, self.day)

    def _cost(self, k, p, q):
        base = 15 if currency(k) == "HKD" else 1
        return base + (self.cfg.friction+self.cfg.extra_fee)*q*p if q else 0.

    def _usd(self, k, amount, fee):
        return (amount+1.31*(fee+.0005*amount))/self.fx_of(k)

    def _held(self, k, plan):
        value = plan.extra*plan.ceiling
        return self._usd(k, value, plan.reserve-value)

    def _release(self, k, why):
        if k in self.plans:
            self.releases.append(dict(day=self.day, k=k, why=why, usd=self.reserve.get(k, 0.)))
            del self.plans[k]
        self.reserve.pop(k, None)
        self.targets.pop(k, None)

    def _balance(self):
        if sum(self.reserve.values()) > max(0., self.room())+EPS:
            for k in sorted(self.plans, key=lambda t:(self.quality(t).rank, t)):
                self._release(k, "余额收缩")
                if sum(self.reserve.values()) <= max(0., self.room())+EPS:
                    break

    def fill(self, t):
        # 原卖出信号即取消计划，即使模拟减仓取整到零股。
        if t["side"] == "SELL":
            self._release(t["symbol"], "减持")
        super().fill(t)

    def trade(self, k, qty, fee):
        if qty < 0:
            self._release(k, "减持")
        super().trade(k, qty, fee)
        if not self.pos[k]:
            self.stopping.discard(k)
            self.fences.pop(k, None)

    def reductions(self):
        if not self.spec.protect_strong:
            return super().reductions()
        gap = -self.room()
        if gap <= EPS:
            return {}
        # 单股敏感性重放时，先给指定标的分配原比例减仓数量。
        original = super().reductions() if self.spec.neutral else {}
        sales = {k:original[k] for k in self.spec.neutral if k in original}
        gap -= sum(self._net(k,q) for k,q in sales.items())
        pool = [k for k in self.pos if k not in self.spec.neutral]
        for k in sorted(pool, key=lambda t:(self.quality(t).rank, -self.pos[t]*self.px[t]/self.fx_of(t), t)):
            if gap <= EPS:
                break
            qty = self._sell_qty(k, gap)
            sales[k] = qty
            gap -= self._net(k, qty)
            if gap <= EPS:
                break
        if gap > EPS and self.spec.neutral:
            return original
        self.trims.append((self.day, sales))
        return sales

    def _net(self, k, q):
        return (q*self.px[k]-1.31*(self.fee(k, q)+q*self.px[k]*.0005))/self.fx_of(k)

    def _sell_qty(self, k, gap):
        lot = self.lots[k]
        q = min(self.pos[k], max(1, ceil(gap*self.fx_of(k)/self.px[k]/lot))*lot)
        while q < self.pos[k] and self._net(k, q) < gap:
            q = min(q+lot, self.pos[k])
        return q

    def _finance(self, k, need, opened):
        before = self.available(k)
        gap = need-before
        if gap <= EPS:
            return True
        target = self.quality(k)
        if self.spec.funding == "hold" or not target.premium:
            return False
        unlock, sales = [], []
        for t in sorted(self.plans, key=lambda name:(self.quality(name).rank, name)):
            if self.quality(t).asof and self.quality(t).rank < target.rank:
                unlock.append(t)
                gap -= self.reserve[t]
                if gap <= EPS:
                    break
        if gap > EPS and self.spec.funding == "rotate" and opened is not None:
            for t in sorted(self.pos.keys() & opened, key=lambda name:(self.quality(name).rank, name)):
                if t == k or t in self.stopping or self.quality(t).asof == "":
                    continue
                q = self._sell_qty(t, gap)
                fee = self.fee(t, q)
                hurdle = self.spec.gap+int(fee > .01*q*self.px[t])
                if target.rank-self.quality(t).rank < hurdle or self._net(t, q) <= 0:
                    continue
                sales.append((t, q, self.px[t], fee, self.quality(t).rank))
                gap -= self._net(t, q)
                if gap <= EPS:
                    break
        if gap > EPS:
            return False
        # 整套方案足额才动用预留或减持。先卖出并校验可用额度，后买入。
        released = {t:self.reserve[t] for t in unlock}
        for t in unlock:
            self._release(t, "让给高分机会")
        for t, q, _, fee, _ in sales:
            self.reason = "rotate"
            self.trade(t, -q, fee)
            self.reason = ""
        if need > self.available(k)+EPS:
            raise ValueError("卖出后仍未筹足资金")
        self.moves.append(dict(day=self.day, k=k, need=need, before=before, freed=released,
                               sales=sales, score=target.rank, after=self.available(k)))
        return True

    def _entry_stop(self, k, p, low, atr):
        return min(low,p-atr)

    def _prepare(self, k, t):
        signal = self.m.signal(k, self.day)
        if not signal:
            return None
        _, low, atr = signal
        p = self.px[k]
        if p <= low:
            return None

        def fee(price, q):
            standard = self._cost(k, price, q)
            return max(standard, self.fee(k, q, t)) if price == p and t else standard

        return size_plan(self.day, self.nav()*self.fx_of(k), p, self._entry_stop(k,p,low,atr), atr,
                         self.lots[k], self.quality(k).premium, self.spec, fee, self.cfg.max_weight)

    def buy(self, k, t, opened=None):
        self._balance()
        if self.pos[k]:
            if k in self.plans and opened is None:
                self._complete(k, t)
            return
        quality = self.quality(k)
        if opened is not None and not quality.premium:
            self.events["downgrade"] += 1
            return
        plan = self._prepare(k, t)
        if not plan:
            self.events["no_size"] += 1
            self.wait.pop(k, None)
            return
        need = self._usd(k, plan.first*plan.price, plan.first_fee)+self._held(k, plan)
        if not self._finance(k, need, opened):
            self.events["no_room"] += 1
            self.blocks.append((self.day, k, need, self.available(k), quality.rank, opened is not None))
            if quality.premium and self.spec.funding in ("rotate", "retry") and opened is None:
                self.wait[k] = self.day
            return
        self.wait.pop(k, None)
        if not self.first_entry:
            self.first_entry = self.day
        q = plan.first
        actual_fee = self.fee(k, q, t)
        nav = self.nav()
        self.trade(k, q, actual_fee)
        plan.first_fee = actual_fee
        self.events["entry"] += 1
        self.budgets[k] = plan.budget
        self.fences[k] = plan.stop
        if plan.extra:
            self.targets[k] = plan.qty
            self.plans[k] = plan
            self.reserve[k] = self._held(k, plan)
        self.entries.append(dict(day=self.day, k=k, nav=nav, first=q, extra=plan.extra, p=plan.price,
                                 stop=plan.stop, ceiling=plan.ceiling, risk=plan.budget, loss=plan.loss,
                                 rank=quality.rank, asof=quality.asof, premium=quality.premium,
                                 paid=q*plan.price+actual_fee, fx=self.fx_of(k), reserve=plan.reserve,
                                 deferred=opened is not None))
        self._check(k)

    def _check(self, k):
        if (self.room()+EPS < sum(self.reserve.values())
                or self.px[k]*self.pos[k] > self.nav()*self.fx_of(k)*self.cfg.max_weight+EPS):
            raise ValueError("买入后超出仓位上限或预留不足")

    def _complete(self, k, t=None):
        plan = self.plans[k]
        q, p = plan.extra, self.px[k]
        minimum = plan.stop+EPS if self.spec.allow_retest else plan.price
        if (plan.day >= self.day or not minimum <= p <= plan.ceiling
                or abs(q/self.lots[k]-round(q/self.lots[k])) > EPS):
            return
        fee = self.fee(k, q, t)
        fx = self.fx_of(k)
        loss = (self.pos[k]*(plan.price-plan.stop)+plan.first_fee+q*(p-plan.stop)+fee
                +self._cost(k, plan.stop, self.pos[k]+q))
        if (loss > plan.budget+EPS or self._usd(k, p*q, fee) > self.available(k)+EPS
                or (self.pos[k]+q)*p > self.cfg.max_weight*(self.nav()*fx-fee-.0005*p*q)):
            return
        self._release(k, "执行计划")
        self.reason = "planned"
        self.trade(k, q, fee)
        self.reason = ""
        self.events["planned"] += 1
        self.additions.append(dict(day=self.day, k=k, start=plan.day, qty=q, price=p, risk=loss,
                                   budget=plan.budget, auto=t is None))
        self._check(k)

    def queue_key(self, k):
        return -self.quality(k).rank, k

    def before_queue(self, opened):
        for k in sorted(opened & self.stopping):
            if self.pos[k]:
                self.reason = "structure"
                self.trade(k, -self.pos[k], self.fee(k, self.pos[k]))
                self.reason = ""
                self.events["structure"] += 1
        for k in sorted(opened & self.watches.keys()):
            if self.watches[k].breached:
                self.pending.pop(k, None)
                self.unwind(k)
        self._balance()

    def after_open(self, opened):
        self._balance()
        if self.spec.auto:
            for k in sorted(opened & self.plans.keys()):
                plan = self.plans[k]
                prev = self.quality(k)
                factor = self.m.split[k].get(self.day, 1.)
                if (prev.premium and prev.asof >= plan.day
                        and self.m.bars[k][prev.asof]["close"]/factor >= plan.price):
                    self._complete(k)
        super().after_open(opened)

    def session(self, day, prev):
        self.day = day
        for k in list(self.fences):
            factor = self.m.split[k].get(day, 1.)
            self.fences[k] /= factor
            if k not in self.plans:
                continue
            plan = self.plans[k]
            plan.split(factor)
            days = self.m.days[k]
            if bisect_left(days, day)-bisect_left(days, plan.day) > self.spec.expiry:
                self._release(k, "到期")
        super().session(day, prev)
        for k in self.fences:
            if day in self.m.bars[k] and self.px[k] <= self.fences[k]:
                self._release(k, "结构失效")
                if self.spec.stops:
                    self.stopping.add(k)
        for k, plan in self.plans.items():
            self.reserve[k] = self._held(k, plan)
        self._balance()
        self.daily_reserved.append(sum(self.reserve.values()))
        if set(self.plans) != set(self.reserve) or sum(self.reserve.values()) > max(0., self.room())+EPS:
            raise ValueError("预留账与可用资金不符")
