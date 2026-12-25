"""以美元估算各仓从当前价格到保护成交价的损失，新增买入另记流量。"""
from dataclasses import dataclass, replace
from math import isfinite, ceil

from backtest.annual_simulation import EPS
from backtest.entry_allocation import parts
from backtest.sleeves import SleeveBook


@dataclass(frozen=True)
class Budget:
    mode: str = "dynamic"
    weight: float = .50
    confirm: int = 2
    hard: float = .08
    capital: float = .04
    soft: float = .04
    start: str = ""
    protect: bool = True
    drawdown: float = 0.
    release: bool = True
    buffered: bool = False
    order: str = "quality"
    until: str = ""
    transition: int = 0
    trend: str = ""
    resize: bool = False

    def __post_init__(self):
        if (self.mode not in {"gate", "legacy", "dynamic"} or not 0 <= self.weight <= 1
                or not 0 < self.capital <= self.hard <= 1 or not 0 < self.soft <= self.hard
                or self.confirm < 0 or not 0 <= self.drawdown <= 1 or self.transition < 0
                or self.order not in {"quality","last","largest","balanced"}
                or self.trend not in {"","last","weak","premium"}):
            raise ValueError("风险参数不合法")


def split_loss(loss, profit):
    """浮盈不跨仓抵扣。已发生的浮亏不再计到将来。"""
    if not isfinite(loss) or not isfinite(profit) or loss < 0:
        raise ValueError("风险或浮盈无效")
    giveback = min(loss, max(0., profit))
    return loss-giveback, giveback


@dataclass(frozen=True)
class Exposure:
    principal: float = 0.
    giveback: float = 0.
    reserved: float = 0.

    def weighted(self, weight):
        return self.principal+self.reserved+weight*self.giveback

    def __add__(self, other):
        return Exposure(self.principal+other.principal, self.giveback+other.giveback,
                        self.reserved+other.reserved)

    def __sub__(self, other):
        return Exposure(self.principal-other.principal, self.giveback-other.giveback,
                        self.reserved-other.reserved)


def limits(rule, history, dd):
    """本金额度和全部风险红线随时检查。中间档仅在此前完整收盘连续确认后启用。"""
    checks = [(0., rule.capital, "本金"), (1., rule.hard, "总风险")]
    n = rule.confirm
    if len(history) >= n and (not n or all(
            x["principal"]+x["reserved"]+rule.weight*x["giveback"] > rule.soft*x["nav"]+EPS
            for x in history[-n:])):
        checks.append((rule.weight, rule.soft, "持续"))
    if rule.drawdown and dd >= rule.drawdown:
        checks.append((1., rule.soft, "净值回撤"))
    return checks


def excess(value, checks, nav):
    return max((value.weighted(w)-p*nav, w, why) for w,p,why in checks)


class BudgetBook(SleeveBook):
    def __init__(self, *args, policy, **kwargs):
        super().__init__(*args, correct=policy.mode=="legacy", **kwargs)
        self.rule_b = policy
        self.daily_budget, self.actions, self.flows_b, self.proposals_b = [], [], [], []
        self.legs, self.start_risk = {}, None

    def _reserved(self,k):
        v = self.plans.get(k)
        if not v:
            return 0.
        fee = self._cost(k,v.ceiling,v.extra)
        return (self._downside(k,v.extra,v.ceiling,v.stop)
                +self._expense(v.extra*v.ceiling,fee)/self.fx_of(k))

    def _held_loss(self,k,qty,record=None):
        # 部分主动减持一定先扣交易仓，不能用两条保护位里较低的一条计算两仓。
        if qty<=EPS:
            return Exposure()
        v = self.active.get(k)
        core = min(qty,v.core) if v else 0.
        held = Exposure()
        for part,q,stop,cost in (
            ("核心",core,v.hard if v else 0.,v.cost if v else 0.),
            ("交易",qty-core,v.stop if v else self.fences[k],v.trading_cost if v else self.cost[k])
        ):
            if q<=EPS:
                continue
            gross = (self.px[k]-cost)*q/self.fx_of(k)
            loss = self._downside(k,q,self.px[k],stop)
            principal,giveback = split_loss(loss,gross)
            held += Exposure(principal,giveback)
            if record is not None:
                record.append(dict(k=k,part=part,qty=q,cost=cost,price=self.px[k],stop=stop,
                                   atr=self._atr(k),fx=self.fx_of(k),profit=gross,
                                   principal=principal,giveback=giveback))
        return held

    def _inventory(self,sales,record=None):
        return {k:self._held_loss(k,q-sales.get(k,0.),record)
                +Exposure(reserved=0. if sales.get(k) else self._reserved(k))
                for k,q in self.pos.items()}

    def _risk_room(self,k,plan,remove=None):
        if (self.rule_b.buffered or self.rule_b.resize) and self._planned_loss(k,plan)>plan.budget+EPS:
            return False
        return super()._risk_room(k,plan,remove)

    def _planned_loss(self,k,plan):
        total = 0.
        for q,price,fee in ((plan.first,plan.price,plan.first_fee),
                            (plan.extra,plan.ceiling,self._cost(k,plan.ceiling,plan.extra))):
            if q:
                total += (self._downside(k,q,price,plan.stop)*self.fx_of(k)
                          +self._expense(q*price,fee))
        return total

    def _prepare(self,k,t):
        plan = super()._prepare(k,t)
        if not self.rule_b.resize or not plan or self._planned_loss(k,plan)<=plan.budget+EPS:
            return plan
        # 保护线不变。只减整手，用与原计划一致的分批比例重算两批。
        lot = self.lots[k]
        share = (self.limits.premium_first or self.spec.first or 2/3) if plan.premium else self.spec.first or .5
        for n in range(int(plan.qty//lot)-1,0,-1):
            a,b = (v*lot for v in parts(n,share))
            p,c = plan.price,plan.ceiling
            fee = max(self._cost(k,p,a),self.fee(k,a,t))
            extra_fee = self._cost(k,c,b)
            loss = a*(p-plan.stop)+b*(c-plan.stop)+fee+extra_fee+self._cost(k,plan.stop,a+b)
            candidate = replace(plan,first=a,extra=b,first_fee=fee,loss=loss,
                                debit=a*p+fee,reserve=b*c+extra_fee)
            if self._planned_loss(k,candidate)>plan.budget+EPS or loss>plan.budget+EPS:
                continue
            if not plan.premium and self._value(k,candidate.qty)<self.limits.minimum*self.nav():
                break
            self.offer = candidate
            return candidate
        return self._deny(k,"缓冲后不足")

    def _record(self,k,reason):
        super()._record(k,reason)
        order = self.executions[-1]
        q = order["qty"]
        if order["k"]!=k or order["day"]!=self.day or q<=0:
            raise ValueError("买入流水不一致")
        v = self.active.get(k)
        line = (v.hard if reason=="核心加仓" else v.stop) if v else self.fences[k]
        p = self.px[k]
        loss = self._downside(k,q,p,line)+self._expense(q*p,order["fee"])/self.fx_of(k)
        self.flows_b.append(dict(day=self.day,k=k,kind=reason,qty=q,price=p,stop=line,
                                 loss=loss,fx=self.fx_of(k),nav=self.nav(),after=self.risk(),
                                 reserve=self._reserved(k)))

    def reductions(self):
        sales = super().reductions()
        if self.start_risk is None:
            self.start_risk = dict(day=self.day,nav=self.nav(),gross=self.risk(),
                                   stock=self.stocks(),debt=self.debt())
        rule = self.rule_b
        if rule.mode!="dynamic" or self.day<rule.start or rule.until and self.day>rule.until:
            return sales
        nav = self.nav()
        checks = limits(rule,self.daily_budget,1-self.wealth[-1]/max(self.wealth))
        if len(self.daily_budget)<rule.transition:
            # 仅存量的过渡试验。杠杆指令和买入准入与原组一致。
            ratio = (len(self.daily_budget)+1)/rule.transition
            initial = self.start_risk["gross"]/self.start_risk["nav"]
            checks = [(w,p+max(0.,initial-p)*(1-ratio),why) for w,p,why in checks]
        items = self._inventory(sales)
        total = sum(items.values(),Exposure())
        gap,weight,trigger = excess(total,checks,nav)
        if gap<=EPS:
            return sales
        row = dict(day=self.day,nav=nav,trigger=trigger,before=vars(total),release=[],orders=[])
        self.proposals_b.append(row)
        if rule.release:
            for k in sorted(list(self.plans),key=self._weakness):
                if gap<=EPS:
                    break
                part = Exposure(reserved=items[k].reserved)
                if not part.reserved:
                    continue
                self._release(k,"风险收回预留")
                row["release"].append(dict(k=k,loss=part.reserved))
                items[k] -= part
                total -= part
                gap,weight,trigger = excess(total,checks,nav)
        # 全局汇总一次冻结。仅在确实减少当前超额时卖出，逐仓重估剩余份额。
        while gap>EPS:
            # 硬线优先，软线仅在没有硬线超额时才允许因趋势延后。
            if rule.trend:
                hard = excess(total,[x for x in checks if x[2]!="持续"],nav)
                if hard[0]>EPS:
                    gap,weight,trigger = hard
            pool = []
            for k,x in items.items():
                q = self.pos[k]-sales.get(k,0.)
                if q<=EPS or x.weighted(weight)<=EPS:
                    continue
                v = self.active.get(k)
                core = min(q,v.core) if v else 0.
                grade = self.quality(k)
                if rule.trend and trigger=="持续":
                    if rule.trend=="premium" and grade.premium:
                        continue
                    level = self._level(k,grade.asof) if grade.asof else "缺数据"
                    if rule.trend=="weak" and level!="弱":
                        continue
                    if rule.trend=="last" and level=="强" and q<2*self.lots[k]:
                        continue
                tier = (int(core>=q-EPS)+int(grade.premium)) if rule.protect else 0
                rank,good,value,_ = self._weakness(k)
                lot = self.lots[k]
                tail = rule.order=="last" and good and q<=lot+EPS
                if rule.order in ("largest","balanced"):
                    value = -x.weighted(weight)
                pool.append((tier+int(tail), (rank,good,value,k), k,q,core))
            if not pool:
                if rule.trend and trigger=="持续":
                    row["deferred"] = gap
                    gap = 0.
                break
            _,_,k,q,core = min(pool)
            lot = self.lots[k]
            old = items[k]
            # 优先只卖交易仓。该部分若无法缓解当前风险，检查卖到核心仓才有用的情况。
            cap = q
            trade_qty = q-core
            if (rule.protect and core>EPS and trade_qty>=lot
                    and (old-self._held_loss(k,core)).weighted(weight)>EPS):
                cap = trade_qty
            if rule.order=="last" and self.quality(k).premium and q>=lot*2:
                cap = min(cap,q-lot)
            if rule.order=="balanced" and self.quality(k).premium:
                cap = min(cap,lot)
            if rule.trend=="last" and trigger=="持续":
                asof = self.quality(k).asof
                if asof and self._level(k,asof)=="强":
                    cap = min(cap,q-lot)
            lo,hi = 1,ceil((cap-EPS)/lot)
            while lo<hi:
                mid = (lo+hi)//2
                delta = old-self._held_loss(k,q-mid*lot)
                if delta.weighted(weight)+EPS>=gap:
                    hi = mid
                else:
                    lo = mid+1
            sold = min(cap,lo*lot)
            after = self._held_loss(k,q-sold)
            if sold<=EPS or (old-after).weighted(weight)<=EPS:
                raise ValueError("减持未降低风险")
            sales[k] = sales.get(k,0.)+sold
            self.reasons[k] = "预算降仓"
            row["orders"].append(dict(k=k,qty=sold,before=q,core=core,weight=weight,
                                      trigger=trigger,relief=(old-after).weighted(weight)))
            total += after-old
            items[k] = after
            gap,weight,trigger = excess(total,checks,nav)
        row.update(after=vars(total),gap=max(0.,gap))
        return sales

    def session(self,day,prev):
        f,e = len(self.flows_b),len(self.executions)
        super().session(day,prev)
        legs = self.legs[day] = []
        parts = sum(self._inventory({},legs).values(),Exposure())
        if abs(parts.weighted(1.)-self.history[-1]["risk"])>1e-5:
            raise ValueError("三项存量未对平")
        cuts = [x for x in self.executions[e:] if x["reason"] in ("风险超限","预算降仓") and x["qty"]<0]
        self.actions.extend(cuts)
        new = sum(x["loss"] for x in self.flows_b[f:])
        self.daily_budget.append(dict(day=day,nav=self.nav(),**vars(parts),new=new,cuts=len(cuts)))
