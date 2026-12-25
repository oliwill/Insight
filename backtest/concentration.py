"""用前一交易日信息安排持仓数量、低贡献复查与行业敞口。"""
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from math import ceil
from statistics import mean

from backtest.annual_simulation import EPS, Settings, currency
from backtest.breakout_replay import split_between
from backtest.entry_allocation import Allocation, AllocationBook


@dataclass(frozen=True)
class Limits:
    count: int | None = None
    sector: float | None = None
    minimum: float = 0.
    tiny: float = 0.
    age: int = 20
    premium_first: float | None = None
    switch: bool = False
    phase_in: bool = False
    drift: bool = True
    risk: float | None = None
    neutral: tuple = ()
    gap: int = 2
    cooldown: int = 5

    def __post_init__(self):
        if (self.count is not None and self.count < 1 or self.age < 1 or self.gap < 1
                or any(x is not None and not 0 < x <= 1 for x in (self.sector, self.premium_first, self.risk))
                or min(self.tiny, self.minimum, self.cooldown) < 0):
            raise ValueError("集中度参数不合法")


PRIOR = Allocation(premium=.005, protect_strong=True, allow_retest=True)
FULL = Limits(count=12, sector=.30, minimum=.025, tiny=.02, premium_first=.8, switch=True)


def exposures(values, mapping):
    amounts = Counter()
    for k, amount in values.items():
        item = mapping[k]
        if item["leverage"] <= 0 or not item["industry"]:
            raise ValueError("行业或杠杆缺失")
        amounts[item["industry"]] += abs(amount)*item["leverage"]
    return amounts


def concentration(values):
    """分母是证券总市值。纯现金日的三个指标都记 0。"""
    active = sorted((x for x in values.values() if x > 0), reverse=True)
    total = sum(active)
    if not total:
        return dict(count=0, effective=0., top5=0.)
    return dict(count=len(active), effective=total**2/sum(v*v for v in active),
                top5=100*sum(active[:5])/total)


def market_values(m, marks, day, fx):
    values = {}
    for k, q in marks.items():
        if q <= 0:
            continue
        i = bisect_right(m.days[k], day)-1
        if i < 0:
            raise ValueError("缺少估值行情")
        last = m.days[k][i]
        c = m.bars[k][last]["close"]/split_between(m.split[k], last, day)
        values[k] = c*q/(fx if currency(k)=="HKD" else 1.)
    return values


def evaluate(b, mapping, grades, *, details=False):
    """成交和持仓轨迹确定后才计算事后指标。重算持仓市值并对照回放引擎。"""
    m, fx = b.m, b.m.initial["fx"]
    rows = []
    for i, day in enumerate(m.dates[1:],1):
        fx = m.fx.get(day,fx)
        v = market_values(m,b.marks[day],day,fx)
        nav = b.wealth[i]
        if abs(sum(v.values())/nav-b.weights[i-1]) > 1e-6:
            raise ValueError("持仓估值不一致 "+day)
        weights = {k:100*x/nav for k,x in v.items()}
        groups = exposures(weights,mapping)
        key, peak = groups.most_common(1)[0] if groups else ("空仓",0.)
        tiny = [w for w in weights.values() if w < 1]
        gross = sum(weights.values())
        preferred = sum(w for k,w in weights.items() if grades(k,day).premium)
        point = dict(day=day, **concentration(weights), industry=key, peak=peak, gross=gross,
                     small=len(tiny), small_weight=sum(tiny), preferred=preferred,
                     preferred_share=100*preferred/gross if gross else 0.)
        if details:
            point.update(weights=weights, groups=dict(groups))
        rows.append(point)
    top = max(rows, key=lambda r:r["peak"])
    fields = ("count","effective","top5","small","small_weight","gross","preferred","preferred_share","peak")
    out = {k:mean(row[k] for row in rows) for k in fields}
    out.update(peak_group=top["industry"], peak_date=top["day"], maximum=top["peak"],
               maximum_count=max(r["count"] for r in rows), end_count=rows[-1]["count"],
               over30=sum(r["peak"]>30+EPS for r in rows))
    return out, rows


class ConcentratedBook(AllocationBook):
    """优先在已有风险预算内重排机会，无法完整建仓则等待或放弃。"""
    def __init__(self, m, grades, mapping, limits=FULL, *, features=None, spec=PRIOR, config=Settings()):
        super().__init__(m, grades, spec, features=features, config=config)
        self.mapping, self.limits = mapping, limits
        self.opened_at = dict.fromkeys(self.pos, self.day)
        self.changes_by_rule, self.rejected = [], []
        self.reasons, self.cooled = {}, {}
        self.offer = None
        # 留出检验。期初按上年末同币种市值换为现金，仍消费原合约，避免改写交易序列。
        for k in limits.neutral:
            if k in self.pos:
                self.cash[currency(k)] += self.pos.pop(k)*self.px[k]
                self.attribution.pop(k, None)
                self.inherited.discard(k)
                self.opened_at.pop(k, None)
        if limits.neutral:
            self.opening_weight = self.stocks()/self.initial

    def buy(self, k, t, opened=None):
        if k not in self.limits.neutral:
            super().buy(k,t,opened)

    def opening_symbols(self):
        def available(k):
            row = self.m.bars[k].get(self.day)
            return row and not row.get("suspended") and (row.get("open") or 0)>0
        return {k for k in super().opening_symbols() if available(k)}

    def _value(self,k,q):
        return q*self.px[k]/self.fx_of(k)

    def _amount(self,k,q):
        return self._value(k,q)*self.mapping[k]["leverage"]

    def _industry(self,k):
        return self.mapping[k]["industry"]

    def _days(self, k, start):
        ds = self.m.days[k]
        return bisect_left(ds,self.day)-bisect_left(ds,start)

    def _weakness(self, k):
        g = self.quality(k)
        # 无信号不当作零分。相同质量优先退出最小仓位。
        return (g.rank if g.asof else 2, g.premium, self._value(k,self.pos[k]), k)

    def _stale(self,k):
        h = self.limits
        if (not h.tiny or k in self.plans or not self.quality(k).asof or self.quality(k).rank > 1
                or self._value(k,self.pos[k]) >= h.tiny*self.nav()
                or self._days(k,self.opened_at[k]) < h.age):
            return False
        days = self.m.days[k]
        i = bisect_left(days,self.day)-1
        if i < h.age:
            return False
        start, end = days[i-h.age], days[i]
        return (self.m.bars[k][end]["close"]*split_between(self.m.split[k],start,end)
                <= self.m.bars[k][start]["close"])

    def reductions(self):
        # 和上轮相同，先处理账户超限。附加指令冻结在当天第一个市场开盘以前。
        sales = super().reductions().copy()
        self.reasons = {}
        h = self.limits
        remain = {k:q-sales.get(k,0) for k,q in self.pos.items() if q>sales.get(k,0)+EPS}

        def cut(k, q, cause):
            sales[k] = sales.get(k,0)+q
            remain[k] -= q
            self.reasons[k] = cause
            if remain[k] <= EPS:
                del remain[k]

        for k in sorted(list(remain)):
            if self._stale(k):
                cut(k, remain[k], "复查退出")
        if h.sector and h.drift:
            groups = exposures({k:self._value(k,q) for k,q in remain.items()}, self.mapping)
            for sector, total in groups.items():
                excess = total-h.sector*self.nav()
                if excess <= EPS:
                    continue
                order = sorted([k for k in remain if self._industry(k)==sector],key=self._weakness)
                for k in order:
                    lot = self.lots[k]
                    q = min(remain[k],lot*ceil(excess/self._amount(k,lot)))
                    cut(k,q,"行业超限")
                    excess -= self._amount(k,q)
                    if excess <= EPS:
                        break
        if h.count and not h.phase_in:
            for k in sorted(remain,key=self._weakness)[:max(0,len(remain)-h.count)]:
                cut(k,remain[k],"数量超限")
        return sales

    def trade(self, k, qty, fee):
        old = self.pos[k]
        forced = qty<0 and k in self.reasons and self.reason==""
        cause = self.reasons.pop(k) if forced else self.reason
        if forced or cause=="替换":
            self.changes_by_rule.append(dict(day=self.day, k=k, reason=cause,
                qty=-qty, usd=self._value(k,-qty), rank=self.quality(k).rank, asof=self.quality(k).asof))
        super().trade(k,qty,fee)
        if self.pos[k] and not old:
            self.opened_at[k] = self.day
        elif not self.pos[k]:
            self.opened_at.pop(k,None)
            if forced or cause=="替换":
                self.cooled[k] = self.day

    def fill(self, t):
        # 真实合约卖单不能被记作模型的主动退出。
        if t["side"]=="SELL":
            self.reasons.pop(t["symbol"],None)
        super().fill(t)

    def _fits(self,k,qty,cost, *, remove=None):
        # 其他股票只计入同一行业；未用的计划按最高买入价占用额度。
        cap = self.limits.sector
        if not cap:
            return True
        gross = self._amount(k,qty)
        for t in self.pos:
            if t==k or t==remove or self._industry(k)!=self._industry(t):
                continue
            gross += self._amount(t,self.pos[t])
            if t in self.plans:
                plan = self.plans[t]
                gross += plan.extra*plan.ceiling/self.fx_of(t)*self.mapping[t]["leverage"]
        return gross <= cap*(self.nav()-cost)+EPS

    def _fits_entry(self,k,plan,remove=None):
        value = plan.qty*(plan.ceiling if plan.extra else plan.price)
        costs = (plan.first_fee + self._cost(k,plan.ceiling,plan.extra)+.0005*value)/self.fx_of(k)
        if remove:
            costs += (self.fee(remove,self.pos[remove])+.0005*self.pos[remove]*self.px[remove])/self.fx_of(remove)
        if value>self.cfg.max_weight*(self.nav()-costs)*self.fx_of(k)+EPS:
            return False
        return self._fits(k,value/self.px[k],costs,remove=remove)

    def _risk_room(self,k,plan,remove=None):
        if not self.limits.risk:
            return True
        total = plan.loss/self.fx_of(k)
        for t, q in self.pos.items():
            if t==remove:
                continue
            signal = self.m.signal(t,self.day)
            risk = self.px[t] if not signal else max(signal[2],self.px[t]-signal[1])
            total += q*risk/self.fx_of(t)
            if t in self.plans:
                p = self.plans[t]
                total += p.extra*(p.ceiling-p.stop)/self.fx_of(t)
        return total <= self.nav()*self.limits.risk+EPS

    def _deny(self,k,why):
        self.rejected.append((self.day,k,why))
        self.events[why] += 1
        return None

    def _prepare(self,k,t):
        old = self.spec
        g = self.quality(k)
        try:
            if g.premium and self.limits.premium_first:
                self.spec = replace(old,first=self.limits.premium_first)
            plan = super()._prepare(k,t)
        finally:
            self.spec = old
        if not plan:
            return None
        if k in self.cooled and self._days(k,self.cooled[k]) < self.limits.cooldown and not g.premium:
            return self._deny(k,"冷静期")
        weight = self._value(k,plan.qty)/self.nav()
        if not g.premium and weight < self.limits.minimum:
            return self._deny(k,"目标过小")
        self.offer = plan
        return plan

    def _finance(self,k,need,opened):
        h, plan = self.limits, self.offer
        full = h.count and len(self.pos)>=h.count
        sector_ok = self._fits_entry(k,plan)
        risk_ok = self._risk_room(k,plan)
        if not full and sector_ok and risk_ok:
            return super()._finance(k,need,opened)
        reason = "行业不足" if not sector_ok else "风险不足" if not risk_ok else "仓位已满"
        if (not (h.switch and opened is not None and self.quality(k).premium)
                or full and len(self.pos)>h.count):
            self._deny(k, reason)
            return False
        for other in sorted(self.pos.keys() & opened,key=self._weakness):
            if other==k or not self.quality(other).asof:
                continue
            q = self.pos[other]
            fee = self.fee(other,q)
            gap = h.gap+int(fee>.01*q*self.px[other])
            if (self.quality(k).rank-self.quality(other).rank < gap
                    or not self._fits_entry(k,plan,remove=other)
                    or not self._risk_room(k,plan,remove=other)):
                continue
            room = self.available(k)+self.reserve.get(other,0)+self._net(other,q)
            if room < need-EPS:
                continue
            self.reason = "替换"
            self.trade(other,-q,fee)
            self.reason = ""
            self.changes_by_rule[-1].update(incoming=k,new_rank=self.quality(k).rank)
            if self.available(k)<need-EPS:
                raise ValueError("替换后实际空间不足")
            return True
        self._deny(k, reason)
        return False

    def _complete(self,k,t=None):
        p = self.plans[k]
        cost = (self.fee(k,p.extra,t)+.0005*self.px[k]*p.extra)/self.fx_of(k)
        if not self._fits(k,self.pos[k]+p.extra,cost):
            return self._deny(k,"计划行业限制")
        super()._complete(k,t)

    def allow_profit(self,k,signal_day):
        q = self.attempts[-1]["qty"]
        cost = (self.charge(k,self.px[k],q)+.0005*self.px[k]*q)/self.fx_of(k)
        if not self._fits(k,self.pos[k]+q,cost):
            self._deny(k,"盈利行业限制")
            return False
        return True
