"""持仓周期和底仓对照。保护线使用上一根当地收盘，开盘成交独立记账。"""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import isfinite
from statistics import median

from backtest.annual_simulation import EPS, Settings, rounded, currency
from backtest.breakout_replay import split_between
from backtest.utilization import GRAD, Use, UtilizationBook


@dataclass(frozen=True)
class Hold:
    arm: float = 2.
    fixed: float | None = None
    core: float | None = .5
    vol: float | None = .05
    floor: str = "adaptive"
    close_only: bool = False
    graded: bool = False
    soft: float = 2.
    confirm: bool = False
    protect_sale: bool = False
    intraday: bool = False
    buffer: float = 0.
    lock_at: float = 0.
    pooled: bool = False

    def __post_init__(self):
        if (self.arm is None or self.soft is None
                or self.intraday and (self.close_only or self.buffer>0 or self.confirm)
                or self.pooled and self.lock_at>0
                or any(v<0 or not isfinite(v) for v in (self.buffer,self.lock_at))
                or any(v is not None and (v<=0 or not isfinite(v))
                for v in (self.arm,self.fixed,self.vol,self.soft))
                or self.core is not None and not 0<=self.core<=1
                or self.floor not in ("off","adaptive","half","three_quarters")):
            raise ValueError("保护参数无效")


def single(n,arm=None):
    """上轮固定对照，没有第二条线和利润下限。"""
    return Hold(arm=n if arm is None else arm,fixed=n,core=None,floor="off")


def strength(s,old_ma):
    if s is None or old_ma is None:
        return "缺数据"
    if s.price>s.short>s.long and s.short>old_ma:
        return "强"
    if s.price<s.long or (s.price<s.short and s.short<=old_ma):
        return "弱"
    return "中"


def fraction(rule,level):
    if rule.graded:
        return {"强":.75,"中":.5,"弱":.25}.get(level,.5)
    return rule.core


def lines(rule,level,close,atr,cost,previous,partial,peak,locked):
    if close<=0 or atr<0 or cost<=0:
        raise ValueError("持仓价格无效")
    high = rule.vol is not None and atr>=rule.vol*close and level!="弱"
    width = rule.fixed or ({"强":3.,"弱":2.}.get(level,2.5)+.5*high)
    peak = max(peak,close)
    share = {"off":0.,"half":.5,"three_quarters":.75,
             "adaptive":.75 if level=="弱" else .5}[rule.floor]
    if share and peak>cost and (locked or peak-cost>=rule.lock_at*atr) and not rule.pooled:
        locked = max(locked,cost+share*(peak-cost))
    core = max(previous,close-width*atr,locked)
    if rule.core is not None:
        width1 = rule.soft-.5 if level=="弱" and rule.soft>.5 else rule.soft
        partial = max(partial,close-width1*atr)
    return dict(core=core,partial=partial,peak=peak,locked=locked,width=width,level=level,share=share,
                close=close,atr=atr,high=bool(high))


def age(m,k,start,end):
    days = m.days[k]
    return bisect_right(days,end)-bisect_right(days,start) + int(start>m.dates[0] and start in m.bars[k])


def cycles(b):
    """按连续持仓轮次，交易日首尾均算，当日清仓再买单列。跨年仓从观察窗初起计。"""
    live = {k:b.m.dates[0] for k in b.start_positions}
    closed = []
    for e in b.executions:
        k,d = e["k"],e["day"]
        if e["before"]<=EPS:
            live[k] = d
        if e["after"]<=EPS:
            start = live.pop(k)
            closed.append(dict(k=k,start=start,end=d,days=age(b.m,k,start,d),reason=e["reason"]))
    current = [dict(k=k,start=start,days=age(b.m,k,start,b.m.dates[-1])) for k,start in live.items()]
    return closed,current


class LogTrades:
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.executions = []
        self.start_positions = dict(self.pos)

    def trade(self,k,qty,fee):
        if abs(qty)<EPS:
            return super().trade(k,qty,fee)
        prior, cost = self.pos[k],self.cost.get(k,0.)
        why = getattr(self,"reason","") or getattr(self,"reasons",{}).get(k) or ("买入" if qty>0 else "卖出")
        if self.actual:
            why = "原买入" if qty>0 else "原卖出"
        super().trade(k,qty,fee)
        self.executions.append(dict(day=self.day,k=k,before=prior,after=self.pos[k],price=self.px[k],
                                    qty=qty,reason=why,fee=fee,fx=self.fx_of(k),cost=cost))


class HoldingBook(LogTrades,UtilizationBook):
    def __init__(self,m,grades,mapping,signals,rule=Hold(),*,features=None,config=Settings(),limits=GRAD,
                 budget=.04,auto=False,correct=False):
        super().__init__(m,grades,mapping,Use(mode="guard",trail=rule.arm,budget=budget,
                                            auto=auto,correct=correct),
                         features=features,config=config,limits=limits)
        self.signals,self.policy = signals,rule
        self.active_line, self.trace = {},{}
        self.events_hold, self.decided, self.defended = [],set(),set()
        self.daily_lines = {}
        self.pending_soft = set()
        self.lock_exits = []
        self.campaigns, self.completed, self.breach_day = {},[],{}

    def _level(self,k,day):
        ds = self.m.days[k]
        i = bisect_left(ds,day)
        now = self.signals[k].get(day)
        then = self.signals[k].get(ds[i-5]) if i>=5 else None
        prior = then.short/split_between(self.m.split[k],ds[i-5],day) if then else None
        return strength(now,prior)

    def trade(self,k,qty,fee):
        v = self.active_line.get(k)
        cycle = self.campaigns.get(k)
        if cycle and qty<0:
            cycle["realized"] += (self.px[k]-self.cost[k])*(-qty)-fee
        if qty<-EPS and v and v["locked"]>0:
            self.lock_exits.append(dict(k=k,day=self.day,price=self.px[k],qty=-qty,
                level=v["level"],floor=v["locked"],peak=v["peak"],cost=self.cost[k],
                shortfall=max(0.,(v["locked"]-self.px[k])*(-qty)+fee)/self.fx_of(k)))
        super().trade(k,qty,fee)
        if not self.pos[k]:
            self.breach_day.pop(k,None)
            if cycle:
                cycle.update(end=self.day,exit=self.px[k],fx=self.fx_of(k),
                             reason=self.executions[-1]["reason"])
                self.completed.append(self.campaigns.pop(k))
            self.active_line.pop(k,None)
            self.decided.discard(k)
            self.defended.discard(k)
            self.pending_soft.discard(k)

    def _sell(self,k,q,why):
        self.reason = why
        self.trade(k,-q,self.fee(k,q))
        self.reason = ""

    def _record_event(self,k,why,qty,v,trigger=None):
        signal = self.breach_day.get(k,v["signal"]) if why=="收盘失守" else v["signal"]
        self.events_hold.append(dict(day=self.day,k=k,reason=why,before=self.pos[k],sale=qty,
                                     left=self.pos[k]-qty,price=self.px[k],cost=self.cost[k],
                                     signal=signal,line_day=v["signal"],trigger_day=trigger or signal,
                                     core=v["core"],partial=v["partial"],
                                     level=v["level"],peak=v["peak"],lot=self.lots[k],
                                     show_partial=k not in self.decided or why in
                                     ("分批减仓","不足一手保留","主动全保留")))

    def full_sale(self,k,qty):
        # 单独对照，只在上轮留仓条件同时成立时才覆盖原清仓；不干预强制降仓。
        if (not self.policy.protect_sale or not qty or k not in self.active_line
                or k in self.defended or k in self.stopping or k in self.reasons
                or self.debt()>EPS or not self.quality(k).premium):
            return qty
        v = self.active_line[k]
        if self.px[k]<=v["core"] or v["core"]<=self.cost[k] or v["level"]=="弱":
            return qty
        left = rounded(qty*.5,self.lots[k])
        if not left:
            return qty
        nav = self.nav()-self.fee(k,qty-left)/self.fx_of(k)
        if (self.risk()>self.use.budget*nav or self._value(k,left)>self.cfg.max_weight*nav
                or self.room()<sum(self.reserve.values()) or not self._fits(k,left,self.nav()-nav)):
            return qty
        self._record_event(k,"原清仓留底",qty-left,v)
        self.defended.add(k)
        return qty-left

    def _consider(self,k):
        signal = self._signal(k)
        if not signal or k in self.plans or k in self.stopping:
            return
        d,c,atr,_,_,eligible = signal
        rule = self.policy
        if eligible and c-rule.arm*atr>self.cost[k]:
            self.tracking.add(k)
        if k not in self.tracking:
            return
        v = self.active_line.get(k,{})
        level = self._level(k,d)
        prior = self.fences[k]
        line = lines(rule,level,c,atr,self.cost[k],prior,v.get("partial",0.),v.get("peak",0.),v.get("locked",0.))
        cycle = self.campaigns.setdefault(k,dict(k=k,start=self.day,signal=d,realized=0.,peak=0.))
        value = cycle["realized"]+self.at_stop(k,c)
        if value>cycle["peak"]:
            cycle.update(peak=value,peak_day=d)
        if rule.pooled and line["share"] and cycle["peak"]>0:
            # 从整段保护目标扣去已实现部分，再按剩余数量反解净卖价。
            fixed = 15. if k.endswith(".HK") else 1.
            minimum = cycle["peak"]*line["share"]-cycle["realized"]
            required = (self.cost[k]+(minimum+fixed)/self.pos[k])/(1-self.cfg.friction-self.cfg.extra_fee)
            line["locked"] = max(line["locked"],required)
            line["core"] = max(line["core"],line["locked"])
        line.update(signal=d,day=self.day,price=self.px[k],shares=self.pos[k],prior=prior,
                    cost=self.cost[k],first=not v)
        self.active_line[k] = line
        self.trace[k,self.day] = line.copy()
        self.fences[k] = line["core"]
        # 收盘触发不能在次开盘反弹时撤销。先处理底仓再处理首次减仓。
        threshold = max(line["locked"],line["core"]-rule.buffer*atr)
        if c<=line["core"] or (not rule.close_only and self.px[k]<=threshold):
            self._record_event(k,"底仓退出",self.pos[k],line,d if c<=line["core"] else self.day)
            self._sell(k,self.pos[k],"close_exit" if c<=line["core"] else "gap_exit")
            return
        if k in self.decided or rule.core is None:
            return
        if c>line["partial"] and (rule.close_only or self.px[k]>line["partial"]):
            self.pending_soft.discard(k)
            return
        if rule.confirm and k not in self.pending_soft:
            if c<=line["partial"]:
                self.pending_soft.add(k)
            return
        if rule.confirm and c>line["partial"]:
            self.pending_soft.discard(k)
            return
        self._scale_out(k,line,d if c<=line["partial"] else self.day)

    def _scale_out(self,k,line,trigger):
        self.decided.add(k)
        part = fraction(self.policy,line["level"])
        qty = rounded(self.pos[k]*(1.-part),self.lots[k])
        if part==0:
            qty = self.pos[k]
        why = "分批减仓" if qty else "主动全保留" if part==1 else "不足一手保留"
        self._record_event(k,why,qty,line,trigger)
        if qty:
            self._sell(k,qty,"trim_core")

    def before_queue(self,opened):
        for k in sorted(opened & self.stopping & self.active_line.keys()):
            self._record_event(k,"收盘失守",self.pos[k],self.active_line[k])
        super().before_queue(opened)

    def before_close(self,market):
        if not self.policy.intraday:
            return
        # 只有日线，按原合约在先、日内下穿在后近似。开盘跳空已在 _consider 处理。
        for k in sorted(self.active_line):
            v = self.active_line[k]
            if currency(k)!=market or v["day"]!=self.day:
                continue
            low = self.m.bars[k][self.day]["low"]
            if k not in self.decided and v["partial"]>v["core"] and low<=v["partial"]:
                self.px[k] = v["partial"]
                self._scale_out(k,v,self.day)
            if self.pos[k] and low<=v["core"]:
                self.px[k] = v["core"]
                self._record_event(k,"盘中退出",self.pos[k],v,self.day)
                self._sell(k,self.pos[k],"touch_exit")

    def session(self,day,prev):
        for k,v in self.active_line.items():
            f = self.m.split[k].get(day,1.)
            if f!=1.:
                for key in ("core","partial","peak","locked","cost","atr","close","price","prior"):
                    v[key] /= f
                v["shares"] *= f
        super().session(day,prev)
        for k in self.stopping:
            self.breach_day.setdefault(k,day)
        self.daily_lines[day] = {k:(v["core"],None if k in self.decided else v["partial"] or None)
                                 for k,v in self.active_line.items()}


def summary(b):
    closed,remaining = cycles(b)
    holds = getattr(b,"events_hold",[])
    partial = [e for e in holds if e["reason"]=="分批减仓" and e["left"]>EPS]
    lock = getattr(b,"lock_exits",[])
    dates = [e["days"] for e in closed]
    return dict(median=median(dates) if dates else None,closed=len(dates),remaining=len(remaining),
                trims=len(partial),kept=sum(x["left"]>EPS for x in holds),
                full=sum(x["reason"]=="原清仓留底" for x in holds),
                lot_kept=sum(x["reason"]=="不足一手保留" for x in holds),
                exits=len(lock),missed=sum(e["shortfall"]>EPS for e in lock),
                loss=sum(x["shortfall"] for x in lock),
                current_median=median(x["days"] for x in remaining) if remaining else None)
