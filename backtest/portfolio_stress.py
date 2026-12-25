"""用上一根完整日线分档；共同风险按直接邻居与业务冲击分别计算。"""
from bisect import bisect_left
from dataclasses import dataclass, replace
from functools import lru_cache
from math import ceil, sqrt
from statistics import mean

from backtest.annual_simulation import EPS
from backtest.dynamic_budget import BudgetBook
from backtest.breakout_replay import split_between


STATES = ("常态","谨慎","防守")
SEMI = frozenset(("半导体","光通信","算力与电子硬件"))
PROXIES = ("SPY.US","02800.HK","SOXX.US")


@dataclass(frozen=True)
class Stress:
    finance: bool = True
    industry: bool = True
    theme: bool = True
    rolling: bool = True
    trim: bool = True
    protect: bool = True
    window: int = 40
    threshold: float = .55
    cap: tuple = (.35,.25,.18)
    buckets: tuple = (.30,.22,.15)
    stocks: tuple = (1.30,.90,.70)
    fixed: int | None = None

    def __post_init__(self):
        if (self.fixed not in (0,1,2,None) or self.window<15 or not 0<self.threshold<=1 or
                any(len(line)!=3 or not 0<line[2]<=line[1]<=line[0]<=mx
                    for line,mx in ((self.cap,1),(self.buckets,.30),(self.stocks,1.30)))):
            raise ValueError("风险分档无效")


def proxy_vote(rows,day,splits=None):
    prior = [x for x in rows if x["date"]<day and x["close"]>0 and not x.get("suspended")]
    if len(prior)<50:
        return 1
    close = [r["close"]/split_between(splits or {},r["date"],prior[-1]["date"]) for r in prior[-50:]]
    return int(close[-1]<mean(close[-20:]))+int(close[-1]<mean(close))


def pearson(x,y,required):
    n = len(x)
    if n<required or n!=len(y):
        return None
    a,b = sum(x)/n,sum(y)/n
    denom = sum((v-a)**2 for v in x)*sum((v-b)**2 for v in y)
    if denom<=0:
        return None
    return sum((u-a)*(v-b) for u,v in zip(x,y))/sqrt(denom)


class Factors:
    def __init__(self,m,mapping,proxies,adjustments):
        self.mapping = mapping
        self.dates = m.dates
        self.proxy = {k:sorted(proxies[k],key=lambda x:x["date"]) for k in PROXIES}
        splits = {k:{a["date"]:a["after"]/a["before"] for a in adjustments[k]} for k in PROXIES}
        self.votes = {d:[proxy_vote(self.proxy[k],d,splits[k]) for k in PROXIES] for d in m.dates[1:]}
        self.state = {d:int(sum(v)>=2)+int(sum(v)>=4) for d,v in self.votes.items()}
        self.returns = {}
        for k,bars in m.bars.items():
            ret = self.returns[k] = {}
            days = sorted(bars)
            for a,b in zip(days,days[1:]):
                if any(bars[d]["close"]<=0 or bars[d].get("suspended") or bars[d].get("volume",1)<=0
                       for d in (a,b)):
                    continue
                ret[b] = bars[b]["close"]*split_between(m.split[k],a,b)/bars[a]["close"]-1
        self.calendar = sorted(set().union(*(set(r) for r in self.returns.values())))
        self.corr = lru_cache(maxsize=300000)(self._corr)

    def _corr(self,day,a,b,window):
        i = bisect_left(self.calendar,day)
        x,y = self.returns[a],self.returns[b]
        ds = [d for d in self.calendar[max(0,i-window):i] if d in x and d in y]
        return pearson([x[d] for d in ds],[y[d] for d in ds],ceil(window*.625))

    def groups(self,day,keys,rule):
        names = sorted(keys)
        groups = {}
        if rule.theme:
            hardware = tuple(k for k in names if self.mapping[k]["industry"] in SEMI)
            if hardware:
                groups[hardware] = "芯片、光通信与算力硬件"
        if rule.rolling:
            near = {k:[k] for k in names}
            for i,a in enumerate(names):
                for b in names[i+1:]:
                    rho = self.corr(day,a,b,rule.window)
                    if rho is not None and rho>=rule.threshold:
                        near[a].append(b)
                        near[b].append(a)
            for k,n in near.items():
                if len(n)>1:
                    groups.setdefault(tuple(sorted(n)),"联动："+k)
        return groups


def shock(values,mapping,groups):
    """所有入参均为占净值比例。绝对冲击不以反向产品抵扣，另列同向市场下跌结果。"""
    gross = {k:v*mapping[k]["leverage"] for k,v in values.items()}
    baskets = dict(groups)
    sectors = {}
    for k in sorted(gross):
        sectors.setdefault(mapping[k]["industry"],[]).append(k)
    for name,keys in sectors.items():
        baskets.setdefault(tuple(keys),name)
    total = sum(gross.values())
    largest,keys = max(((sum(gross[k] for k in g),g) for g in baskets),default=(0.,()))
    signed = sum(v*mapping[k]["direction"] for k,v in gross.items())
    return dict(shock=.05*total,down=.05*signed,group=largest,sector_shock=.10*largest,
                combined=.03*total+.07*largest,label=baskets.get(keys,"空仓"),members=keys)


class StressBook(BudgetBook):
    def __init__(self,*args,factors,rules,**kwargs):
        super().__init__(*args,**kwargs)
        self.fact,self.overlay = factors,rules
        self.stock_config = self.cfg
        self.choices,self.daily_limits = [],[]
        self.denied = 0

    def _constraints(self,keys):
        rule,i = self.overlay,self.i
        for g,label in self.fact.groups(self.day,keys,rule).items():
            yield g,label,rule.cap[i]
        if rule.industry:
            for sector in sorted(set(self._industry(k) for k in keys)):
                yield tuple(k for k in sorted(keys) if self._industry(k)==sector),sector,rule.buckets[i]

    def _fits(self,k,qty,cost,*,remove=None):
        if not super()._fits(k,qty,cost,remove=remove):
            return False
        nav = self.nav()-cost
        amounts = {t:self._amount(t,q) for t,q in self.pos.items() if t not in (k,remove)}
        for t,plan in self.plans.items():
            if t in amounts:
                amounts[t] += plan.extra*plan.ceiling*self.mapping[t]["leverage"]/self.fx_of(t)
        amounts[k] = self._amount(k,qty)
        for keys,_,cap in self._constraints(amounts):
            if k in keys and sum(amounts[x] for x in keys)>cap*nav+EPS:
                self.denied += 1
                return False
        return True

    def reductions(self):
        sales = super().reductions()
        rule = self.overlay
        if not rule.trim:
            return sales
        qty = {k:q-sales.get(k,0.) for k,q in self.pos.items() if q>sales.get(k,0.)+EPS}
        # 盘前锁定同一组成员。已排队份额从所有重叠组扣除，不重复卖出。
        nav = self.nav()
        for group,label,cap in self._constraints(qty):
            def exposure(k):
                plan = self.plans.get(k)
                reserve = (plan.extra*plan.ceiling/self.fx_of(k)*self.mapping[k]["leverage"]
                           if plan and not sales.get(k) else 0.)
                return self._amount(k,qty[k])+reserve
            gap = sum(exposure(k) for k in group)-nav*cap
            if gap<=EPS:
                continue
            for k in sorted(group,key=self._weakness):
                if gap<=EPS:
                    break
                if k in self.plans and not sales.get(k):
                    gap -= exposure(k)-self._amount(k,qty[k])
                    self._release(k,"共同风险收回预留")
            while gap>EPS:
                pool = []
                for k in group:
                    if qty[k]<=EPS:
                        continue
                    core = min(qty[k],self._parts(k)[0])
                    score = (int(core>=qty[k]-EPS)*2+int(self.quality(k).premium)) if rule.protect else 0
                    pool.append((score,self._weakness(k),k,core))
                if not pool:
                    raise ValueError("组合减仓不足")
                _,_,k,core = min(pool)
                lot = self.lots[k]
                can = qty[k]
                if rule.protect and can-core>=lot:
                    can -= core
                q = min(can,lot*ceil(gap/self._amount(k,lot)))
                self.choices.append(dict(k=k,day=self.day,reason=label,members=group,core=core,
                                         qty=q,prior=qty[k],gap=gap,limit=nav*cap))
                sales[k] = sales.get(k,0)+q
                self.reasons[k] = "共同风险减仓"
                gap -= self._amount(k,q)
                qty[k] -= q
        return sales

    def session(self,day,prev):
        rule = self.overlay
        self.i = self.fact.state[day] if rule.fixed is None else rule.fixed
        stock = rule.stocks[self.i] if rule.finance else self.stock_config.stock_cap
        debt = min(self.stock_config.debt_cap,max(0.,stock-1.))
        self.cfg = replace(self.stock_config,stock_cap=stock,debt_cap=debt)
        self.daily_limits.append(dict(day=day,regime=STATES[self.i],stock=stock,debt=debt))
        super().session(day,prev)
