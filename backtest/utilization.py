"""同一账户准入预算下拆开保护位上移、计划补仓和盈利增配。"""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, replace
from math import isfinite

from backtest.annual_simulation import EPS, Settings, rounded
from backtest.concentration import ConcentratedBook, FULL, PRIOR
from backtest.breakout_replay import split_between


GRAD = replace(FULL,count=10,tiny=0,phase_in=True)


@dataclass(frozen=True)
class Use:
    mode: str = "release"
    budget: float = .04
    trail: float = 2.
    gap: float = .5
    floor: float | None = None
    breakout: bool = False
    auto: bool = False
    exclude: tuple = ()
    step: float = 1.
    attempts: int = 2
    observed_lot: bool = False
    support: int = 20
    protect_at_stop: bool = False
    retain: bool = False
    tilt: bool = False
    correct: bool = False

    def __post_init__(self):
        if (self.mode not in ("guard","release","room") or not 0<self.budget<=1 or self.support not in (5,10,20)
                or self.floor is not None and not .5<=self.floor<=.75 or self.attempts<1
                or min(self.step,self.gap)<0 or self.trail<=0
                or not all(map(isfinite,(self.trail,self.gap,self.step)))):
            raise ValueError("增配参数无效")


def idle(nav, securities, reserved):
    """现金等价物先抵消借款，再扣所有已锁定的买入计划。"""
    return max(0.,nav-securities-reserved)


class UtilizationBook(ConcentratedBook):
    def __init__(self,m,grades,mapping,use=Use(),*,features=None,config=Settings(),limits=GRAD):
        # 关闭旧盈利模块，实验与对照完全共用上移保护和退出。
        super().__init__(m,grades,mapping,limits,features=features,
                         spec=replace(PRIOR,profit="off",stops=True,auto=use.auto,
                                      normal=.0025 if use.tilt else .005,
                                      premium=.0075 if use.tilt else .005),config=config)
        self.use = use
        self.boosts, self.checks, self.history, self.buys = [], [], [], []
        self.rounds, self.last_add = Counter(), {}
        self.tracking = set()
        self.first_qty = {}
        self.atr_cache = {}
        self.retained = []
        for k in self.pos:
            # 年初为上年收盘，首日拆股由父类处理，避免重复折算。
            f = self.m.split[k].get(m.dates[1],1.)
            sig = m.signal(k,m.dates[1])
            self.fences[k] = max(0.,min(sig[1]*f,self.px[k]-sig[2]*f)) if sig else 0.

    def _atr(self,k):
        key = (k,self.day)
        if key not in self.atr_cache:
            sig = self.m.signal(k,self.day)
            self.atr_cache[key] = sig[2] if sig and sig[2]>0 else self.px[k]
        return self.atr_cache[key]

    def _downside(self,k,q,p,stop):
        if q<=0:
            return 0.
        exit_p = min(p,max(0.,stop-self.use.gap*self._atr(k)))
        return ((p-exit_p)*q+self.charge(k,exit_p,q))/self.fx_of(k)

    def _entry_stop(self,k,p,low,atr):
        if self.use.support<20 and self.quality(k).premium:
            ds = self.m.days[k]
            i = bisect_left(ds,self.day)
            lows = [self.m.bars[k][d]["low"]/split_between(self.m.split[k],d,self.day)
                    for d in ds[max(0,i-self.use.support):i]]
            if lows and min(lows)<p:
                low = max(low,min(lows)-.25*atr)
        return min(low,p-atr)

    def full_sale(self,k,qty):
        # 主动清仓的对照。最多保留一半老仓，风险未超额且有确认的保护位才允许。
        if (not self.use.retain or not qty or k not in self.tracking or k in self.stopping
                or k in self.reasons or not self.quality(k).premium or self.debt()>EPS):
            return qty
        left = rounded(qty/2,self.lots[k])
        if not left or self.px[k]<=self.fences[k] or self.fences[k]<=self.cost[k]:
            return qty
        nav, fee = self.nav(), self.fee(k,qty-left)/self.fx_of(k)
        if (self.risk()+fee>self.use.budget*(nav-fee) or self.room()<sum(self.reserve.values())
                or self._value(k,left)>self.cfg.max_weight*(nav-fee)
                or not self._fits(k,left,fee)):
            return qty
        self.retained.append(dict(k=k,day=self.day,qty=left,price=self.px[k],stop=self.fences[k]))
        return qty-left

    @staticmethod
    def _expense(amount,fee):
        return fee+(amount+fee)*.0005/.9995

    def risk(self,skip=None):
        total = 0.
        for k,q in self.pos.items():
            if k==skip:
                continue
            total += self._downside(k,q,self.px[k],self.fences.get(k,0.))
            if k in self.plans:
                plan = self.plans[k]
                total += self._downside(k,plan.extra,plan.ceiling,plan.stop)
                total += self._expense(plan.extra*plan.ceiling,self._cost(k,plan.ceiling,plan.extra))/self.fx_of(k)
        return total

    def _risk_room(self,k,plan,remove=None):
        # 整笔计划以最不利的第二批价格占额。先把两批的手续费和换汇计提。
        fee = self._expense(plan.price*plan.first,plan.first_fee)/self.fx_of(k)
        if remove:
            fee += (self.fee(remove,self.pos[remove])+.0005*self.pos[remove]*self.px[remove])/self.fx_of(remove)
        risk = self.risk(skip=remove)+self._downside(k,plan.first,plan.price,plan.stop)
        if plan.extra:
            fee += self._expense(plan.extra*plan.ceiling,self._cost(k,plan.ceiling,plan.extra))/self.fx_of(k)
            risk += self._downside(k,plan.extra,plan.ceiling,plan.stop)
        return risk+fee<=self.use.budget*(self.nav()-fee)+EPS

    def reductions(self):
        sales = super().reductions()
        if not self.use.correct:
            return sales
        # 以开盘前可见价格估算，实际成交仍服从当地开市和停牌情况。
        cap = self.use.budget*self.nav()
        if self.risk()<=cap+EPS:
            return sales
        for k in sorted(list(self.plans),key=self._weakness):
            self._release(k,"超预算收回预留")
            if self.risk()<=cap+EPS:
                return sales
        remain = {k:q-sales.get(k,0) for k,q in self.pos.items() if q>sales.get(k,0)+EPS}
        excess = sum(self._downside(k,q,self.px[k],self.fences[k]) for k,q in remain.items())-cap
        for k in sorted(remain,key=self._weakness):
            if excess<=EPS:
                break
            p,q,lot = self.px[k],remain[k],self.lots[k]
            risk = self._downside(k,q,p,self.fences[k])
            qty = q
            if risk>excess:
                lo,hi = 1,int(q//lot)
                while lo<=hi:
                    mid = (lo+hi)//2
                    if risk-self._downside(k,q-mid*lot,p,self.fences[k])>=excess:
                        qty,hi = mid*lot,mid-1
                    else:
                        lo = mid+1
            sales[k] = sales.get(k,0)+qty
            self.reasons[k] = "风险超限"
            excess -= risk-self._downside(k,q-qty,p,self.fences[k])
        return sales

    def _record(self,k,reason):
        r,nav = self.risk(),self.nav()
        if r>nav*self.use.budget+1e-6:
            raise ValueError(f"{self.day} {k} {reason} 买后组合风险超额")
        self.buys.append(dict(day=self.day,k=k,reason=reason,risk=r,nav=nav,limit=nav*self.use.budget))

    def _check(self,k):
        super()._check(k)
        self._record(k,"计划补仓" if self.additions and self.additions[-1]["k"]==k
                     and self.additions[-1]["day"]==self.day and self.opened_at[k]!=self.day else "首仓")

    def _complete(self,k,t=None):
        p,plan = self.px[k],self.plans[k]
        fee = self._expense(p*plan.extra,self.fee(k,plan.extra,t))/self.fx_of(k)
        risk = self.risk(skip=k)+self._downside(k,self.pos[k]+plan.extra,p,self.fences[k])
        if risk+fee>self.use.budget*(self.nav()-fee)+EPS:
            return self._deny(k,"计划风险不足")
        super()._complete(k,t)

    def trade(self,k,qty,fee):
        super().trade(k,qty,fee)
        if not self.pos[k]:
            self.tracking.discard(k)
            self.first_qty.pop(k,None)
            self.last_add.pop(k,None)
            self.rounds.pop(k,None)

    def _signal(self,k):
        """严格早于今天的最后一根完整日线，停牌和拆合股均按本市场处理。"""
        ds = self.m.days[k]
        i = bisect_left(ds,self.day)
        if not i:
            return None
        d = ds[i-1]
        features = self.features(k,d)
        if not features:
            return None
        close,atr,breakout,stretch = features
        factor = self.m.split[k].get(self.day,1.)
        close, atr = close/factor,atr/factor
        grade = self.quality(k)
        steady = (not self.use.breakout and i>=3 and 0<stretch<=2
                  and all(self.grades(k,x).premium for x in ds[i-2:i]))
        eligible = (grade.asof==d and grade.premium and (breakout or steady)
                    and self.opened_at[k]<self.day and close>self.cost[k] and self.original[k]>0)
        return d,close,atr,stretch,breakout,eligible

    def _consider(self,k):
        signal = self._signal(k)
        if not signal or k in self.plans or k in self.stopping:
            return
        day,close,atr,z,breakout,eligible = signal
        price, old, cost = self.px[k],self.pos[k],self.cost[k]
        prev = self.fences[k]
        if eligible and close-self.use.trail*atr>cost:
            self.tracking.add(k)
        if k not in self.tracking:
            return
        before = self.risk()
        stop = max(prev,close-self.use.trail*atr)
        self.fences[k] = stop
        if price<=stop:
            self.reason = "gap_exit"
            self.trade(k,-old,self.fee(k,old))
            self.reason = ""
            return
        if not eligible or k in self.use.exclude:
            return
        ratio = self.use.floor or (.75 if z>2 else .50)
        lot = self.lots[k] if self.use.observed_lot else self.m.lots[k]
        fx, nav = self.fx_of(k),self.nav()
        free = idle(nav,self.stocks(),sum(self.reserve.values()))
        new = self.risk()
        floating = self.at_stop(k,price)
        floor = max(0.,floating)*ratio
        group = sum(self._amount(t,q) for t,q in self.pos.items() if self._industry(t)==self._industry(k))
        row = dict(k=k,day=self.day,signal=day,breakout=bool(breakout),price=price,
                   shares=old,cost=cost,stop=stop,previous=prev,atr=atr,lot=lot,nav=nav,
                   prior=before,raised=new,free=free,sector=group,fx=fx,ratio=ratio,
                   floating=floating,floor=floor,qty=0,reason="")
        self.checks.append(row)
        if self.rounds[k]>=self.use.attempts or (k in self.last_add and price<self.last_add[k]+atr*self.use.step):
            row["reason"] = "次数或间距"
            return
        if floating<=0:
            row["reason"] = "未盈利"
            return
        # 约束并列记录，避免把第一条失败原因误读成唯一阻力。
        release = max(0.,before-new)
        bound = min(before,nav*self.use.budget) if self.use.mode!="room" else nav*self.use.budget
        price_exit = max(0.,stop-self.use.gap*atr)
        if self.use.protect_at_stop:
            row["floor"] = floor = max(0.,self.at_stop(k,stop))*ratio
        limit = self.cfg.max_weight
        def test(q):
            fee = self.charge(k,price,q)
            expense = self._expense(q*price,fee)/fx
            loss = (new-self._downside(k,old,price,stop)
                    +self._downside(k,old+q,price,stop)+expense)
            projected = ((price_exit-cost)*old-(price-price_exit)*q
                         -self.charge(k,price_exit,old+q)-expense*fx)
            needed = price*q/fx+expense
            reasons = []
            if (old+q)*price/fx>limit*(nav-expense)+EPS:
                reasons.append("单股")
            if not self._fits(k,old+q,expense):
                reasons.append("行业")
            if needed>free+EPS or needed+.31*expense>self.available(k)+EPS:
                reasons.append("现金")
            if projected+EPS<floor:
                reasons.append("利润保护")
            if loss>self.use.budget*(nav-expense)+EPS:
                reasons.append("账户预算")
            if self.use.mode!="room" and loss>before+EPS:
                reasons.append("释放不足")
            return reasons,projected,loss,needed

        failed,projected,loss,needed = test(lot)
        row.update(failed=failed,one_profit=projected,one_risk=loss,one_cash=needed,released=release)
        if failed:
            row["reason"] = failed[0]
            return
        first = self.first_qty.get(k,old)
        maximum = min(first*2-old,max(lot,old/2),limit*nav*fx/price-old)
        lo,hi = 0,int(rounded(maximum,lot)/lot)
        while lo<hi:
            mid = (lo+hi+1)//2
            if test(mid*lot)[0]:
                hi = mid-1
            else:
                lo = mid
        q = lo*lot
        if not q:
            row["reason"] = "批次上限"
            return
        failed,projected,loss,needed = test(q)
        if failed or loss>bound+EPS:
            raise ValueError("再分配约束不一致")
        if self.use.mode=="guard":
            row.update(reason="仅保护",possible=q)
            return
        debt = self.debt()
        self.first_qty.setdefault(k,old)
        self.rounds[k] += 1
        self.last_add[k] = price
        self.reason = "boost"
        self.trade(k,q,self.charge(k,price,q))
        self.reason = ""
        self._record(k,"盈利增配")
        if (self.risk()+nav-self.nav()>loss+1e-6 or self.debt()>debt+1e-6
                or self.room()+EPS<sum(self.reserve.values())
                or self.at_stop(k,price_exit)<floor-EPS):
            raise ValueError("增配后现金、风险或预计利润不符")
        row.update(reason="成交",qty=q,protected=projected,committed=loss,paid=needed,
                   after=self.risk(),after_nav=self.nav(),after_weight=self._value(k,self.pos[k])/self.nav())
        self.boosts.append(row)

    def after_open(self,opened):
        super().after_open(opened)
        for k in sorted(opened & self.pos.keys(),key=self.queue_key):
            self._consider(k)

    def session(self,day,prev):
        for k in self.last_add:
            f = self.m.split[k].get(day,1.)
            self.last_add[k] /= f
            self.first_qty[k] *= f
        super().session(day,prev)
        nav = self.nav()
        reserve = sum(self.reserve.values())
        free = idle(nav,self.stocks(),reserve)
        priority = sum(self._value(k,q) for k,q in self.pos.items() if self.quality(k).premium)
        self.history.append(dict(day=day,nav=nav,stock=self.stocks(),reserve=reserve,free=free,
                                 risk=self.risk(),priority=priority,debt=self.debt(),
                                 inventory=dict(self.pos)))
