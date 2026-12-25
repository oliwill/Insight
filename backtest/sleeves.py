"""在同一证券持仓下分开日线交易和周线核心仓，资金与委托仍由同一账户处理。"""
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from statistics import mean

from backtest.annual_simulation import EPS, rounded
from backtest.breakout_replay import split_between
from backtest.holding_cycle import HoldingBook, lines
from backtest.reentry import entry_stop


@dataclass(frozen=True)
class Sleeves:
    fixed: float | None = None
    grade: str = "ladder"
    period: int = 10
    weeks: int = 2
    promote: bool = False
    add: str = "both"
    size: float = .25
    restore: bool = False
    core_signal: str = "new"
    daily_signal: str = "break"
    shield: float = 0.
    raise_only: bool = False
    respect: bool = True
    skip: tuple = ()
    need_week: bool = True
    reserve_last: bool = False
    trail: float = 0.
    lock_at: float = 0.
    wait_budget: bool = False
    add_lot: bool = False
    only: tuple = ()
    no_add: tuple = ()
    fallback: bool = False

    def __post_init__(self):
        if (self.fixed is not None and not 0<=self.fixed<=1 or self.period<2 or self.weeks<1
                or not 0<self.size<=1 or not 0<=self.shield<=1
                or not 0<=self.trail<=50 or not 0<=self.lock_at<=50
                or self.daily_signal not in ("break","recover","either")
                or self.core_signal not in ("new","weekly","either")
                or self.grade not in ("ladder","strong","both","trend")
                or self.add not in ("none","both","core","daily")):
            raise ValueError("分仓参数无效")


@lru_cache(None)
def week(d):
    return date.fromisoformat(d).isocalendar()[:2]


def weekly(m,k,day,n):
    """只看严格早于本周的完整自然周，周末停市时沿用该周最后成交日。"""
    ds = m.days[k]
    last = week(day)
    completed = []
    for i in range(bisect_left(ds,day)-1,-1,-1):
        d = ds[i]
        if week(d)==last:
            continue
        bar = m.bars[k][d]
        if bar.get("suspended") or not bar.get("volume") or bar["close"]<=0:
            continue
        completed.append((d,bar["close"]/split_between(m.split[k],d,day)))
        last = week(d)
        if len(completed)==n+1:
            break
    if len(completed)<n:
        return None
    closes = [x[1] for x in completed]
    avg = mean(closes[:n])
    return dict(end=completed[0][0],avg=avg,close=closes[0],up=closes[0]>avg,
                rising=len(closes)>n and avg>mean(closes[1:n+1]))


def strong(r):
    return r["fund"] is True and (r["operating"] or 0)>0


def ratio(rule,r,w):
    if not r or not w or r["bad"] is True or not r["over50"]:
        return 0.
    if rule.need_week and not (w["up"] and w["rising"]):
        return 0.
    high = strong(r)
    sector = r["industry"] is True
    positive = all((r[x] or 0)>0 for x in ("growth","profit","operating"))
    if rule.grade=="trend":
        pct = .5
    elif high and sector:
        pct = .75
    elif high and rule.grade!="both":
        pct = .50
    elif positive and sector and rule.grade=="ladder":
        pct = .25
    else:
        return 0.
    return pct if rule.fixed is None else rule.fixed


def sizes(q,lot,pct,promote=False,reserve_last=False):
    core = rounded(q*pct,lot)
    if promote and pct and not core and q>=lot:
        core = lot
    if reserve_last and core>=q and q>=lot:
        core -= lot
    return core,q-core


@dataclass
class Slice:
    start: str
    initial: float
    core: float
    hard: float
    stop: float
    high: float
    cost: float
    disclosure: str | None
    last_week: str
    below: int = 0
    half: bool = False
    armed: bool = False
    peak: float = 0.
    partial: float = 0.
    lock: float = 0.
    plus_core: bool = False
    plus_daily: bool = False
    daily_sold: float = 0.
    core_sold: float = 0.
    last_sale: str = ""
    trading_cost: float = 0.
    protected: bool = False

    def split(self,f):
        self.initial *= f
        self.core *= f
        self.daily_sold *= f
        self.core_sold *= f
        for key in ("hard","stop","high","cost","trading_cost","peak","partial","lock"):
            setattr(self,key,getattr(self,key)/f)


class SleeveBook(HoldingBook):
    def __init__(self,*args,snap,weeks,rule_set=Sleeves(),**kwargs):
        super().__init__(*args,**kwargs)
        self.snap,self.weeks,self.cfg_s = snap,weeks,rule_set
        self.active,self.pieces,self.pending_daily = {},{},set()
        self.decisions,self.orders_s,self.probes,self.adds_s = [],[],[],[]
        self.scanned = set()
        self.prior_risk = {}

    def _parts(self,k):
        q = self.pos[k]
        core = self.active[k].core if k in self.active else 0
        return core,q-core

    def _risk(self,k,core,daily,hard,stop):
        return (self._downside(k,core,self.px[k],hard)+self._downside(k,daily,self.px[k],stop))

    def risk(self,skip=None):
        loss = super().risk(skip)
        for k,v in self.active.items():
            if k!=skip:
                loss -= self._downside(k,self.pos[k],self.px[k],self.fences[k])
                loss += self._risk(k,*self._parts(k),v.hard,v.stop)
        return loss

    def _sync(self,k):
        v = self.active[k]
        core,daily = self._parts(k)
        if core<-EPS or daily<-EPS or k in self.plans:
            raise ValueError("两仓对账失败")
        self.fences[k] = min(v.hard,v.stop) if core and daily else v.hard if core else v.stop

    def trade(self,k,qty,fee):
        v = self.active.get(k)
        if v is None or abs(qty)<EPS:
            return super().trade(k,qty,fee)
        core,daily = self._parts(k)
        why = self.reason or self.reasons.get(k) or "原卖单或账户减仓"
        if qty>0:
            if why not in ("核心加仓","交易加仓"):
                raise ValueError("未归类的新增仓位")
            dc = qty if why=="核心加仓" else 0
        elif why.startswith("核心"):
            dc = -min(core,-qty)
        else:
            dc = -max(0.,-qty-daily)
        dt = qty-dc
        if dc>0:
            v.cost = (core*v.cost+dc*self.px[k]+fee)/(core+dc)
        if dt>0:
            v.trading_cost = (daily*v.trading_cost+dt*self.px[k]+fee)/(daily+dt)
        self.orders_s.append(dict(k=k,day=self.day,why=why,price=self.px[k],before=core,daily=daily,
                                  dc=dc,dt=dt,fx=self.fx_of(k),fee=fee,hard=v.hard,stop=v.stop))
        v.core += dc
        if qty<0:
            v.daily_sold -= dt
            v.core_sold -= dc
            v.last_sale = self.day
        super().trade(k,qty,fee)
        if self.pos[k]:
            self._sync(k)
        else:
            self.active.pop(k)
            self.pending_daily.discard(k)

    def full_sale(self,k,qty):
        v = self.active.get(k)
        if (self.cfg_s.respect or not v or not v.core or self.day==v.start
                or self.px[k]<=v.hard or self.risk()>self.nav()*self.use.budget or self.debt()>EPS):
            return super().full_sale(k,qty)
        return qty-v.core

    def _allocate(self,k,r,w):
        cfg = self.cfg_s
        if (k in cfg.skip or cfg.only and k not in cfg.only or k in self.plans
                or self.opened_at[k]>=self.day or not self.pos[k]):
            return
        pct = ratio(cfg,r,w)
        if not pct or self.px[k]<=self.fences.get(k,0.):
            return
        q = self.pos[k]
        lot = self.lots[k]
        core,daily = sizes(q,lot,pct,cfg.promote,cfg.reserve_last)
        if cfg.wait_budget and (self.risk(skip=k)+self._risk(k,core,daily,self.fences[k],self.fences[k])
                                >self.use.budget*self.nav()+EPS):
            return
        index = (k,self.opened_at[k],pct,q,lot)
        if index not in self.scanned:
            self.scanned.add(index)
            self.decisions.append(dict(k=k,day=self.day,qty=q,lot=lot,pct=pct,core=core,daily=daily,
                                       weekly=w,signal=r["signal"],published=r["published"],fund=strong(r),
                                       sector=r["industry"],start_stop=self.fences[k],price=self.px[k],
                                       nav=self.nav(),fx=self.fx_of(k)))
        if not core:
            return
        old = self.active_line.pop(k,{})
        self.active[k] = Slice(self.day,q,core,self.fences[k],self.fences[k],r["close"],self.cost[k],
                                r["published"],w["end"],armed=k in self.tracking,half=k in self.decided,
                                peak=old.get("peak",0.),partial=old.get("partial",0.),lock=old.get("locked",0.),
                                trading_cost=self.cost[k])
        self._sync(k)

    def before_queue(self,opened):
        # 隔夜信号不得被开盘反弹撤销。原有强制卖单在此之前优先执行。
        for k in sorted(opened & self.active.keys()):
            v = self.active[k]
            core,daily = self._parts(k)
            if core and k in self.stopping:
                self._sell(k,core,"核心保护退出")
            if self.pos[k] and daily and k in self.pending_daily:
                self._sell(k,daily,"交易收盘破位")
            self.stopping.discard(k)
            self.pending_daily.discard(k)
        super().before_queue(opened)

    def _consider(self,k):
        r = self.snap(k,self.day)
        w = self.weeks(k,self.day,self.cfg_s.period)
        if k not in self.active:
            self._allocate(k,r,w)
        if k not in self.active:
            return super()._consider(k)
        v = self.active[k]
        if not r:
            # 复牌前一日可能没有有效成交，既有保护位仍有效。
            core,daily = self._parts(k)
            if core and self.px[k]<=v.hard:
                self._sell(k,core,"核心保护退出")
            if daily and self.px[k]<=v.stop:
                self._sell(k,daily,"交易保护退出")
            return
        self.prior_risk[k] = self._risk(k,*self._parts(k),v.hard,v.stop)
        if r["bad"] is True:
            self._sell(k,self.pos[k],"经营失效清仓")
            return
        fresh = w and w["end"]>v.last_week
        if fresh:
            v.last_week = w["end"]
            v.below = v.below+1 if not w["up"] else 0
        v.high = max(v.high,r["close"])
        if self.cfg_s.trail:
            v.hard = max(v.hard,r["close"]-self.cfg_s.trail*r["atr"])
        if self.cfg_s.shield and v.high>v.cost and (v.protected or
                v.high-v.cost>=self.cfg_s.lock_at*r["atr"]):
            v.protected = True
            v.hard = max(v.hard,v.cost+self.cfg_s.shield*(v.high-v.cost))
        core,daily = self._parts(k)
        if core:
            if min(r["close"],self.px[k])<=v.hard:
                self._sell(k,core,"核心保护退出")
            elif fresh and v.below>=self.cfg_s.weeks:
                self._sell(k,core,"核心周线清仓")
            elif fresh and v.below==1 and (q:=rounded(core/2,self.lots[k])):
                self._sell(k,q,"核心周线减半")
        if not self.pos[k]:
            return
        if daily:
            prev = self._signal(k)
            if prev and prev[-1] and r["close"]-self.policy.arm*r["atr"]>v.trading_cost:
                v.armed = True
            if v.armed:
                line = lines(self.policy,self._level(k,r["signal"]),r["close"],r["atr"],
                             v.trading_cost,v.stop,v.partial,v.peak,v.lock)
                v.stop,v.partial,v.peak,v.lock = (line[x] for x in ("core","partial","peak","locked"))
            price = min(self.px[k],r["close"])
            if price<=v.stop:
                self._sell(k,daily,"交易保护退出")
            elif v.armed and not v.half and price<=v.partial:
                v.half = True
                if (q:=rounded(daily*.5,self.lots[k])):
                    self._sell(k,q,"交易首次减半")
        if self.pos[k]:
            self._sync(k)

    def _add(self,k,daily_only=False):
        cfg,v = self.cfg_s,self.active[k]
        if cfg.add=="none" or v.start==self.day or v.last_sale==self.day or k in self.plans or k in cfg.no_add:
            return
        w = self.weeks(k,self.day,cfg.period)
        r = self.snap(k,self.day)
        if not w or not r or r["bad"] or not r["above"] or not r["over50"] or not r["rising"]:
            return
        p,fx,lot,nav = self.px[k],self.fx_of(k),self.lots[k],self.nav()
        if not max(r["ma"],self.cost[k])<p<=r["close"]+r["atr"]:
            return
        core,daily = self._parts(k)
        advanced = r["published"] and r["published"]>(v.disclosure or "")
        week_high = w["close"]>w["avg"] and w["rising"] and r["breakout"]
        allow_c = (not daily_only and cfg.add in ("both","core") and not v.plus_core and core and strong(r)
                   and w["up"] and w["rising"] and r["industry"] is True and
                   ({"new":advanced,"weekly":week_high,"either":advanced or week_high}[cfg.core_signal]))
        repair = r["twice"] and r["test"] and v.daily_sold>0
        allow_t = (cfg.add in ("both","daily") and not v.plus_daily and core and
                   {"break":r["breakout"],"recover":repair,"either":r["breakout"] or repair}[cfg.daily_signal])
        if cfg.restore:
            allow_c = allow_c and v.core_sold>=lot
            allow_t = allow_t and v.daily_sold>=lot
        if not (allow_c or allow_t):
            return
        reason = "核心加仓" if allow_c else "交易加仓"
        cap = rounded(v.initial*cfg.size,lot)
        if cfg.promote or cfg.add_lot:
            cap = max(cap,lot)
        if cfg.restore:
            cap = min(cap,rounded(v.core_sold if allow_c else v.daily_sold,lot))
        row = dict(k=k,day=self.day,reason=reason,signal=r["signal"],week=w["end"],published=r["published"],
                   price=p,lot=lot,nav=nav,cap=cap,before=self.risk(),core=core,daily=daily,qty=0)
        self.probes.append(row)
        if not cap:
            row["result"] = "不足一手或无可恢复股数"
            if cfg.fallback and allow_c and allow_t:
                return self._add(k,True)
            return
        # 加仓前先上移同一部分的结构保护，不能放低原线。以当下全部股份计新增风险。
        support = entry_stop(r,p,20 if allow_c else 5)
        hard = max(v.hard,support) if allow_c else v.hard
        stop = v.stop if allow_c else max(v.stop if daily else 0.,support)
        line = hard if allow_c else stop
        if not 0<line<p:
            row["result"] = "价格不符"
            if cfg.fallback and allow_c and allow_t:
                return self._add(k,True)
            return
        existing = self.risk(skip=k)
        free = min(self.available(k),nav-self.stocks()-sum(self.reserve.values()))
        limit = nav*self.cfg.risk
        row.update(hard=hard,stop=stop,free=free,limit=limit,prior_risk=self.prior_risk[k])

        def valid(n):
            a,b = core+n if allow_c else core,daily if allow_c else daily+n
            fee = self.fee(k,n)
            expense = self._expense(n*p,fee)/fx
            need = self._usd(k,n*p,fee)
            loss = self._downside(k,n,p,line)+expense
            joint = self._risk(k,a,b,hard,stop)+expense
            row.update(loss=loss,joint=joint,needed=need,estimated=existing+joint)
            if loss>limit+EPS:
                return "单笔"
            if existing+joint>self.use.budget*(nav-expense)+EPS:
                return "组合"
            if cfg.raise_only and joint>self.prior_risk[k]+EPS:
                return "未释放风险"
            if self._value(k,a+b)>self.cfg.max_weight*(nav-expense)+EPS:
                return "单股"
            if not self._fits(k,a+b,expense):
                return "行业"
            if need>free+EPS:
                return "现金"
            return None

        failure = valid(lot)
        if failure:
            row["result"] = failure
            if cfg.fallback and allow_c and allow_t:
                return self._add(k,True)
            return
        lo,hi = 1,int(cap//lot)
        while lo<hi:
            mid = (lo+hi+1)//2
            if valid(mid*lot):
                hi = mid-1
            else:
                lo = mid
        q = lo*lot
        if valid(q):
            raise ValueError("加仓复核不通过")
        self.reason = reason
        self.trade(k,q,self.fee(k,q))
        self.reason = ""
        v.hard,v.stop = hard,stop
        if allow_c:
            v.plus_core = True
        else:
            v.plus_daily = True
            if not daily:
                v.half,v.armed,v.peak,v.partial,v.lock = False,False,0.,0.,0.
        self._sync(k)
        self._record(k,reason)
        if (not self._fits(k,self.pos[k],0.) or self.room()+EPS<sum(self.reserve.values())
                or self._value(k,self.pos[k])>self.cfg.max_weight*self.nav()+EPS):
            raise ValueError("新增仓位超限")
        row.update(result="成交",qty=q,after=self.risk(),post=self.nav())
        self.adds_s.append(row)
        self.entries.append(dict(k=k,day=self.day,asof=r["signal"],risk=limit*fx,loss=row["loss"]*fx))

    def after_open(self,opened):
        super().after_open(opened)
        for k in sorted(opened & self.active.keys(),key=self.queue_key):
            self._add(k)

    def session(self,day,prev):
        for k,v in self.active.items():
            if (factor:=self.m.split[k].get(day,1.))!=1:
                v.split(factor)
        self.prior_risk.clear()
        super().session(day,prev)
        held = {}
        for k,v in self.active.items():
            core,daily = self._parts(k)
            if core<-EPS or daily<-EPS:
                raise ValueError("负持仓")
            held[k] = dict(core=core,daily=daily,hard=v.hard,stop=v.stop,
                           usd=self._value(k,core),trading=self._value(k,daily))
            bar = self.m.bars[k].get(day)
            if bar and not bar.get("suspended") and (bar.get("open") or 0)>0:
                self.stopping.discard(k)
                self.pending_daily.discard(k)
                if core and self.px[k]<=v.hard:
                    self.stopping.add(k)
                if daily and self.px[k]<=v.stop:
                    self.pending_daily.add(k)
        self.pieces[day] = held
