"""清仓后只用完成的当地日线恢复仓位，分别核算交易本身和账户变化。"""
from bisect import bisect_left
from dataclasses import dataclass
from math import isfinite

from backtest.annual_simulation import EPS, rounded
from backtest.breakout_replay import split_between
from backtest.holding_cycle import HoldingBook


@dataclass(frozen=True)
class Repair:
    signal: str = "confirm"
    cooling: int = 3
    horizon: int = 40
    fraction: float = .5
    tries: int = 1
    gate: str = "veto"
    lookback: int = 5
    gap: float = 1.
    max_stretch: float = 2.
    manual: bool = False
    staged: bool = False
    tracked: bool = False
    one_lot: bool = False
    cash: bool = True
    repeat_cap: bool = False
    fresh: bool = False
    blocked: tuple = ()

    def __post_init__(self):
        if (self.signal not in ("fast","confirm","break","retest","either","pivot")
                or self.gate not in ("off","veto","fund","industry","both","one","known")
                or not 0 < self.fraction <= 1 or self.cooling < 0 or self.horizon <= self.cooling
                or self.tries < 1 or self.lookback not in (2,5,10,20)
                or not all(isfinite(x) and x>0 for x in (self.gap,self.max_stretch))):
            raise ValueError("买回参数无效")


FAST = Repair(signal="fast",cooling=0,tries=3,max_stretch=100,gap=100)
EXITS = {"structure","gap_exit","close_exit"}


def deterioration(rows,day):
    """保留不同报告期，严格晚于披露日才可用。缺数无法证明恶化。"""
    periods = {}
    for row in sorted(rows,key=lambda t:t["published"]):
        if row["period_end"] < row["published"] < day:
            periods[row["period_end"]] = row
    pair = [periods[p] for p in sorted(periods,reverse=True)[:2]]
    if not pair:
        return None
    def worse(row):
        a,b = row.get("profit"), row.get("profit_prior")
        return (row.get("revenue_yoy") or 0) < 0 and None not in (a,b) and a<b
    last = pair[0]
    if (last.get("revenue_yoy") or 0)<0 and (last.get("profit") or 0)<0:
        return True
    if len(pair)==2 and all(worse(row) for row in pair):
        return True
    return None if None in (last.get("revenue_yoy"),last.get("profit")) else False


def allowed(info,gate):
    if gate=="off":
        return True
    if info["bad"] is True:
        return False
    earnings = info["fund"] is True and (info["operating"] or 0)>0
    industry = info["industry"] is True
    return {"veto":True,"known":info["bad"] is not None,"industry":industry,
            "fund":earnings,"both":earnings and industry,"one":earnings or industry}[gate]


def technical(row,rule):
    if not row["above"] or row["stretch"]>rule.max_stretch:
        return False
    if rule.signal=="fast":
        return True
    ok = row["over50"] and row["rising"]
    confirmed = ok and row["twice"]
    breakout = row["breakout"] and row["over50"]
    return {"break":breakout,"either":confirmed or breakout,
            "confirm":confirmed,"retest":confirmed and row["test"],
            "pivot":confirmed and row["reclaimed"]}[rule.signal]


def snapshot(ev,k,day):
    """day 是可交易日。信号、财报与量价截至前日，价格缩放到 day 股本口径。"""
    m = ev.m
    ds = m.days[k]
    j = bisect_left(ds,day)
    if j<21:
        return None
    d = ds[j-1]
    s,prev,old = (ev.signals[k].get(ds[j-n]) for n in (1,2,6))
    if not s or not old or not prev or s.atr<=0 or not m.bars[k][d].get("volume"):
        return None
    def adjust(x):
        return split_between(m.split[k],x,day)
    f = adjust(d)
    lows = [m.bars[k][x]["low"]/adjust(x) for x in ds[j-20:j]]
    high = max(m.bars[k][x]["high"]/adjust(x) for x in ds[j-11:j-1])
    e = ev.at(k,d)
    values = {key:e[key] for key in ("fund","period","published","growth","operating",
              "profit","prior","industry","proxy","benchmark","sector","market","ratio")}
    return dict(signal=d,close=s.price/f,ma=s.short/f,ma50=s.long/f,atr=s.atr/f,
                rising=s.short/f>old.short/adjust(ds[j-6]),above=s.price>s.short,
                twice=prev.price>prev.short and s.price>s.short,over50=s.price>s.long,
                test=lows[-1]<=(s.short+.5*s.atr)/f and s.price/f>prev.price/adjust(ds[j-2]),
                stretch=(s.price-s.short)/s.atr,high=high,
                breakout=s.price/f>high and s.volume_ratio>=1.3,
                lows={n:min(lows[-n:]) for n in (2,5,10,20)},
                bad=deterioration(ev.statements.get(k,[]),d),**values)


@dataclass
class Window:
    origin: str
    sold: str
    prior: float
    price: float
    qty: float
    attempt: int = 0
    spent: float = 0.
    budget: float = 0.
    expired_signal: bool = False


def trigger(row,rule,window,ds,day,actions):
    """以卖出后的完整交易日计冷却，开盘尚未知的最高、最低、收盘均不使用。"""
    elapsed = bisect_left(ds,day)-bisect_left(ds,window.origin)
    since = bisect_left(ds,day)-bisect_left(ds,window.sold)
    if elapsed>rule.horizon:
        return "到期"
    if since<=rule.cooling or not row or row["signal"]<window.sold:
        return "等待"
    if rule.signal!="fast" and since<2:
        return "等待"
    info = dict(row,reclaimed=row["close"]>window.prior/split_between(actions,window.origin,day))
    if not technical(info,rule):
        return "等待"
    return "信号" if allowed(info,rule.gate) else "经营或行业"


def entry_stop(r,price,n):
    return max(0.,min(price-r["atr"],r["lows"][n]-.25*r["atr"]))


def target(window,rule,lot,factor):
    raw = window.qty*factor
    cap = rounded(raw*rule.fraction,lot)
    if rule.one_lot and cap==0 and raw>=lot:
        cap = lot
    return cap


class RepairBook(HoldingBook):
    def __init__(self,*args,repair=Repair(),snap,**kwargs):
        super().__init__(*args,**kwargs)
        self.snap,self.repair = snap,repair
        self.pool,self.live = {},{}
        self.runs,self.checks_repair,self.windows = [],[],[]
        self.orig_sale = False

    def opening_symbols(self):
        keys = super().opening_symbols()
        return keys | {k for k in self.pool if self.m.bars[k].get(self.day,{}).get("open",0)>0
                       and not self.m.bars[k][self.day].get("suspended")}

    def fill(self,t):
        k = t["symbol"]
        self.orig_sale = t["side"]=="SELL"
        try:
            super().fill(t)
        finally:
            self.orig_sale = False
        if self.original[k]<=EPS and not self.repair.manual:
            self.pool.pop(k,None)

    def _signal(self,k):
        result = super()._signal(k)
        # 宽口径下原账户已离场，独立买回仓在盈利后也要启动跟踪。
        if result and k in self.live and self.original[k]<=EPS:
            d,c,atr,br,stretch,_ = result
            return d,c,atr,br,stretch,(self.opened_at[k]<self.day and self.quality(k).premium
                                       and (br or 0<stretch<=2))
        return result

    def trade(self,k,qty,fee):
        if abs(qty)<EPS:
            return super().trade(k,qty,fee)
        old,px,fx = self.pos[k],self.px[k],self.fx_of(k)
        active = self.live.get(k)
        why,tracked = self.reason,k in self.tracking
        prior = self.fences.get(k,px)
        super().trade(k,qty,fee)
        if qty>0 and not old:
            self.pool.pop(k,None)
        if active:
            if qty>0 and why!="repair_add":
                raise ValueError("买回期间意外追加")
            active["flow"] -= (px*qty+fee)/fx
            active["fees"] += fee/fx
            if qty<0:
                active["trimmed"] = True
        if qty>0 or self.pos[k]:
            return
        if active:
            active.update(end=self.day,exit=px,why=why or self.executions[-1]["reason"])
            self.live.pop(k)
        rule = self.repair
        manual = self.orig_sale and self.original[k]<=EPS
        if (k in rule.blocked or (rule.tracked and not tracked and not active)
                or not (why in EXITS or (rule.manual and manual))):
            return
        if active:
            win = active["window"]
            win.spent += max(0.,-active["flow"])
            if win.attempt>=rule.tries or self._days(k,win.origin)>=rule.horizon:
                return
            win.sold = self.day
            win.expired_signal = False
        else:
            win = Window(self.day,self.day,prior,px,old,budget=self.nav()*self.cfg.risk)
            self.windows.append(dict(k=k,sold=self.day,qty=old,price=px,prior=prior,
                                     reason=why or "原清仓",tracked=tracked))
        self.pool[k] = win

    def _try(self,k,win,add=False):
        day,rule = self.day,self.repair
        row = self.snap(k,day)
        ds,actions = self.m.days[k],self.m.split[k]
        result = trigger(row,rule,win,ds,day,actions)
        if result=="到期" or win.attempt>=rule.tries and not add:
            self.pool.pop(k,None)
            return
        if result=="等待":
            return
        if not add and rule.fresh:
            if win.expired_signal and not row["breakout"]:
                return
            win.expired_signal = True
        p,fx,lot,nav = self.px[k],self.fx_of(k),self.lots[k],self.nav()
        factor = split_between(actions,win.origin,day)
        old = self.pos[k]
        stop = entry_stop(row,p,rule.lookback)
        if add:
            live = self.live[k]
            if live["added"] or live["trimmed"] or live["start"]==day or not row["breakout"]:
                return
            if row["close"]<self.cost[k]+row["atr"] or p<=self.cost[k]:
                return
            stop = max(stop,self.fences[k])
        cap = (rounded(win.qty*factor,lot)-old if add else target(win,rule,lot,factor))
        record = dict(k=k,origin=win.origin,sold=win.sold,day=day,attempt=win.attempt+int(not add),
                      add=add,price=p,lot=lot,stop=stop,cap=cap,nav=nav,before=self.risk(),
                      fx=fx,old=old,**row)
        if "ratio" in record:
            record["volume_ratio"] = record.pop("ratio")
        self.checks_repair.append(record)
        def deny(code):
            record.update(result=code)
        if result!="信号":
            return deny(result)
        if p<=row["ma"] or p>row["close"]+rule.gap*row["atr"] or not 0<stop<p:
            return deny("开盘失效")
        if cap<lot:
            return deny("比例不足一手")
        if not old and len(self.pos)>=self.limits.count:
            return deny("数量")
        free = min(self.available(k),nav-self.stocks()-sum(self.reserve.values())) if rule.cash else self.available(k)
        existing = self.risk(skip=k)
        budget = min(nav*self.cfg.risk,win.budget-win.spent) if rule.repeat_cap else nav*self.cfg.risk
        if add:
            budget = min(budget,self.live[k]["budget"])
        record.update(free=free,budget=budget)

        def test(q):
            fee = self.fee(k,q)
            expense = self._expense(p*q,fee)/fx
            needed = self._usd(k,p*q,fee)
            loss = self._downside(k,q+old,p,stop)+expense
            if add:
                loss = max(loss,loss+old*(self.cost[k]-p)/fx)
            risk = existing+loss
            if loss>budget+EPS:
                return "单笔风险"
            if risk>self.use.budget*(nav-expense)+EPS:
                return "组合风险"
            if self._value(k,q+old)>self.cfg.max_weight*(nav-expense)+EPS:
                return "单股"
            if not self._fits(k,q+old,expense):
                return "行业"
            if needed>free+EPS:
                return "现金"
            return None
        record["one_risk"] = self._downside(k,lot+old,p,stop)+self._expense(p*lot,self.fee(k,lot))/fx
        blocked = test(lot)
        if blocked:
            return deny(blocked)
        lo,hi = 1,int(cap//lot)
        while lo<hi:
            mid = (lo+hi+1)//2
            if test(mid*lot):
                hi = mid-1
            else:
                lo = mid
        q = lo*lot
        fee = self.fee(k,q)
        charge = self._expense(p*q,fee)/fx
        initial = self._downside(k,q+old,p,stop)+charge
        if test(q):
            raise ValueError("买回审核不一致")
        self.reason = "repair_add" if add else "repair"
        self.wait.pop(k,None)
        self.trade(k,q,fee)
        self.reason = ""
        self.fences[k],self.budgets[k] = stop,budget*fx
        self._record(k,"买回补齐" if add else "主动买回")
        self.entries.append(dict(day=day,k=k,asof=row["signal"],risk=budget*fx,loss=initial*fx,
                                 first=q,extra=0,p=p,stop=stop,repair=True))
        if (self.room()+EPS<sum(self.reserve.values()) or self._value(k,q+old)>self.cfg.max_weight*self.nav()+EPS
                or not self._fits(k,q+old,0) or self.risk()+charge>self.use.budget*(nav-charge)+EPS):
            raise ValueError("买回后超出约束")
        if old:
            self.live[k]["added"] = True
        else:
            win.attempt += 1
            cycle = dict(k=k,origin=win.origin,sold=win.sold,start=day,signal=row["signal"],
                         attempt=win.attempt,qty=q,price=p,stop=stop,budget=budget,window=win,
                         fees=fee/fx,flow=-(p*q+fee)/fx,trimmed=False,added=False)
            self.runs.append(cycle)
            self.live[k] = cycle
        record.update(result="成交",qty=q,risk=self.risk(),limit=self.nav()*self.use.budget,
                      expense=charge,loss=initial,fee=fee/fx,ratio=(old+q)/(win.qty*factor))

    def after_open(self,opened):
        super().after_open(opened)
        keys = self.pool.keys() | (self.live.keys() if self.repair.staged else set())
        for k in sorted(opened & keys,key=self.queue_key):
            if k in self.live:
                self._try(k,self.live[k]["window"],True)
            elif k in self.pool and not self.pos[k] and self.pool[k].sold<self.day:
                self._try(k,self.pool[k])

    def trips(self):
        result = []
        for run in self.runs:
            t = {k:v for k,v in run.items() if k!="window"}
            k = t["k"]
            end = t.get("end")
            mark = 0 if end else self._value(k,self.pos[k])
            t.update(net=t["flow"]+mark,mark=mark,
                     days=bisect_left(self.m.days[k],end or self.m.dates[-1])-bisect_left(self.m.days[k],t["start"])+1)
            result.append(t)
        return result
