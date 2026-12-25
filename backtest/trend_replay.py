"""底仓与新增股份分离的逐日模拟。所有状态先由截至收盘的本地行情计算。"""
from bisect import bisect_right
from dataclasses import dataclass
from math import ceil, prod
from statistics import mean, median

from backtest.annual_simulation import EPS, START, Settings, Book, rounded
from backtest.profit_replay import ProfitBook, Rule, features_for

PAIR = ("06869.HK", "MU.US")
LIVE = {"突破", "延续", "回调", "修复", "警戒"}


@dataclass(frozen=True)
class Signal:
    state: str
    price: float
    short: float
    long: float
    support: float
    atr: float
    recent_high: float
    volume_ratio: float
    onset: bool
    turn: bool

    @property
    def active(self):
        return self.state in LIVE


def classify(rows, actions, *, grace=5, confirm=True):
    """只向前执行。拆股在生效日调整历史窗口，不回改已发出的信号。"""
    hist, result = [], {}
    live = pulled = False
    fence, below, streak = None, 0, 0
    previous = "观察"
    for day, bar in sorted(rows.items()):
        factor = actions.get(day, 1.)
        if factor != 1:
            hist = [(h/factor, lo/factor, c/factor, v*factor) for h, lo, c, v in hist]
            if fence is not None:
                fence /= factor
        if not bar["low"] <= bar["open"] <= bar["high"] or not bar["low"] <= bar["close"] <= bar["high"]:
            continue
        price = bar["close"]
        last = hist[-20:]
        hist.append((bar["high"], bar["low"], price, bar["volume"]))
        hist = hist[-60:]
        if len(hist) < 60:
            continue
        closes = [v[2] for v in hist]
        short, long = mean(closes[-20:]), mean(closes[-50:])
        prior_high = max(t[0] for t in last)
        support = min(t[1] for t in last)
        volume = mean(t[3] for t in last)
        atr = mean(max(hist[i][0], closes[i-1])-min(hist[i][1], closes[i-1]) for i in range(-14, 0))
        rising = short > mean(closes[-25:-5]) and long > mean(closes[:50])
        strong = price > short > long and rising
        breakout = price > prior_high and strong
        onset = not live and breakout
        streak = streak+1 if price > short else 0
        below = below+1 if price < long else 0
        failure = price < long and price < support
        confirmed = (fence is not None and price < fence and price < long) if confirm else failure
        if live and (confirmed or below >= grace):
            state = "结束"
            live = pulled = False
        elif breakout:
            state = "突破"
            live, pulled = True, False
        elif not live:
            state = "观察"
        elif price < long or price < support:
            state = "警戒"
            pulled = True
        elif pulled and strong and streak >= 2 and price > max(closes[-4:-1]):
            state = "修复"
            pulled = False
        elif pulled or price <= short or max(closes[-20:])-price >= 1.5*atr:
            state = "回调"
            pulled = True
        else:
            state = "延续"
        fence = support if live and failure else None
        result[day] = Signal(state, price, short, long, support, atr, prior_high,
                             bar["volume"]/volume if volume else 0., onset, previous != state)
        previous = state
    return result



def tape(m, **options):
    return {k: classify(m.bars[k], m.split[k], **options) for k in m.bars}


@dataclass(frozen=True)
class Policy:
    adds: str = "both"
    buffer: float = .5
    fraction: float | None = None
    delay_exit: bool = False
    reenter: bool = False
    extra_slip: float = 0.
    only: tuple = ()
    exclude: tuple = ()
    keep: bool = True
    together: bool = False
    pivot: bool = False
    exit_on_failure: bool = True


class TrendBook(ProfitBook):
    """只对符合条件的持仓启用趋势管理。其他标的可完整沿用上一轮规则。"""

    def __init__(self, m, signals, policy=Policy(), *, legacy=None, config=Settings(), leaders=None):
        if policy.adds not in {"both", "off", "breakout", "repair"}:
            raise ValueError("未知加仓设置")
        self.signals, self.policy = signals, policy
        self.legacy = legacy or features_for(m)
        self.active, self.to_exit, self.removed, self.rebuild = set(), {}, set(), set()
        self.last_signal = {}
        self.leaders, self.tagged = leaders, set()
        self.pivot_stop, self.review = {}, []
        self.orders_log = []
        super().__init__(m, rule=Rule(buffer=policy.buffer, fraction=policy.fraction,
                                     extra_slip=policy.extra_slip), features=self._close, config=config)

    def enabled(self, k):
        return ((self.leaders is None or k in self.tagged)
                and k not in self.policy.exclude and (not self.policy.only or k in self.policy.only))

    def _close(self, k, day):
        # 排名在两地收盘后完成，最早下一开盘生效。已有保护不可因新排名放宽。
        if (self.leaders is not None and k in self.leaders.get(day, ())
                and k not in self.watches and day in self.signals[k]
                and self.signals[k][day].state in {"突破", "修复"}):
            self.tagged.add(k)
        if not self.enabled(k):
            return self.legacy(k, day)
        s = self.signals[k].get(day)
        if s is None or s.atr <= 0:
            return None
        allow = ((s.state == "突破" and self.policy.adds in {"breakout", "both"})
                 or (s.state == "修复" and self.policy.adds in {"repair", "both"}))
        return s.price, s.atr, allow, (s.price-s.short)/s.atr

    def size_add(self, k, stop, ratio, atr=0.):
        # 未参与实验的对照股票不使用本轮半 ATR 缓冲。
        return super().size_add(k, stop, ratio, atr if self.enabled(k) else 0.)

    def _keep(self, k):
        s = self.last_signal.get(k)
        return (self.enabled(k) and self.policy.keep and s and s.active and k in self.active
                and self.pos[k] >= self.lots[k] and self.px[k] > self.cost[k])

    def partial_sale(self, k, qty):
        if self.enabled(k) and not self.policy.keep:
            return qty
        if qty >= self.pos[k]-EPS and self._keep(k):
            self.residual[k] = 0
            self.orders_log.append((self.day, k, "底仓保留", self.lots[k], self.px[k]))
            return self.pos[k]-self.lots[k]
        return super().partial_sale(k, qty)

    def full_sale(self, k, qty):
        if self.policy.delay_exit and self._keep(k):
            self.residual[k] = 0
            self.orders_log.append((self.day, k, "延迟清仓", self.lots[k], self.px[k]))
            return qty-self.lots[k]
        return qty

    def trade(self, k, qty, fee):
        super().trade(k, qty, fee)
        if not self.pos[k]:
            self.pivot_stop.pop(k, None)
            self.active.discard(k)
            self.to_exit.pop(k, None)
            self.rebuild.discard(k)
        elif qty > 0:
            self.removed.discard(k)
            self.rebuild.discard(k)

    def fill(self, t):
        super().fill(t)
        k = t["symbol"]
        if self.original[k] <= EPS:
            self.tagged.discard(k)
            self.removed.discard(k)
            self.rebuild.discard(k)

    def _exit(self, k, kind):
        q = self.pos[k]
        self.reason = kind
        self.orders_log.append((self.day, k, kind, q, self.px[k]))
        self.trade(k, -q, self.charge(k, self.px[k], q))
        self.wait.pop(k, None)
        self.reason = ""
        if self.original[k] > 0:
            self.removed.add(k)

    def _insufficient(self, k):
        w = self.watches[k]
        return w.realized+self.at_stop(k, self.px[k]) < w.floor-EPS

    def unwind(self, k):
        if not self.enabled(k):
            return super().unwind(k)
        w = self.watches[k]
        if self._insufficient(k):
            self._exit(k, "保护额失守")
        elif self.policy.together:
            self._exit(k, "合并退出")
        else:
            q = min(self.pos[k], w.extra)
            w.breached = False
            if q:
                self.reason = "新增仓退出"
                self.orders_log.append((self.day, k, self.reason, q, self.px[k]))
                self.trade(k, -q, self.charge(k, self.px[k], q))
                self.reason = ""

    def opening_symbols(self):
        return super().opening_symbols() | self.rebuild

    def _reopen(self, k):
        s = self.last_signal[k]
        p, lot, fx = self.px[k], self.lots[k], self.fx_of(k)
        before = self.nav()
        stop = min(s.recent_high-.5*s.atr, p-s.atr) if self.policy.pivot else min(s.support, p-s.atr)
        allowance = before*fx*self.cfg.risk*(1.5 if self.score(k) == 3 else 1.)
        self.review.append((self.day, k, p, stop, allowance, lot, self.charge(k, p, lot)))
        if not self.policy.pivot:
            self.buy(k, None, opened=None)
            self.wait.pop(k, None)
        elif p > s.recent_high and stop > 0 and p > stop:
            # 新假设只用于趋势退出后的首次重建，完整目标与手续费优先校验。
            target = rounded(min(before*fx*self.cfg.max_weight/p, allowance/(p-stop)), lot)
            while target and ((p-stop)*target+self.charge(k,p,target)+self.charge(k,stop,target)
                              > allowance+EPS):
                target -= lot
            if not target:
                return
            required = (p*target+1.31*(self.charge(k,p,target)+p*target*.0005))/fx
            if required > self.available(k):
                return
            q = min(target, max(lot, rounded(target*self.cfg.first, lot)))
            self.trade(k, q, self.charge(k,p,q))
            if self.room() < -EPS:
                raise ValueError("重建后资金超限")
            self.pivot_stop[k] = stop
            self.targets[k], self.budgets[k] = target, allowance
            if target > q:
                self.reserve[k] = (target-q)*p/fx
        if self.pos[k]:
            self.orders_log.append((self.day, k, "重建", self.pos[k], p))

    def after_open(self, opened):
        for k in sorted(opened & self.to_exit.keys()):
            if self.pos[k]:
                self._exit(k, self.to_exit[k])
        for k in sorted(opened & self.watches.keys()):
            if self.enabled(k) and self._insufficient(k):
                self._exit(k, "保护额失守")
        # 原退出之后仅在原账户仍有同一轮持仓时，按完整的开仓预算重新审核。
        for k in sorted(self.rebuild & opened):
            self.rebuild.discard(k)
            if self.original[k] > 0 and not self.pos[k]:
                self._reopen(k)
        super().after_open(opened)

    def session(self, day, prev):
        for k in self.pivot_stop:
            self.pivot_stop[k] /= self.m.split[k].get(day, 1.)
        super().session(day, prev)
        for k in self.m.bars:
            s = self.signals[k].get(day)
            if not s or not self.enabled(k):
                continue
            self.last_signal[k] = s
            if self.pos[k]:
                if s.active and s.price > self.cost[k]:
                    self.active.add(k)
                if self.policy.exit_on_failure and s.state == "结束" and k in self.active:
                    self.to_exit[k] = "趋势结束"
                    self.pending.pop(k, None)
                if k in self.pivot_stop and s.price <= self.pivot_stop[k]:
                    self.to_exit[k] = "重建失效"
                    self.pending.pop(k, None)
            elif (self.policy.reenter and k in self.removed and self.original[k] > 0
                  and s.onset):
                self.rebuild.add(k)


class ActualBook(Book):
    def __init__(self, m):
        super().__init__(m, Settings(mode="actual"))
        self.marks = {}

    def session(self, day, prev):
        super().session(day, prev)
        self.marks[day] = self.pos.copy()


def forward(m, k, day, span=20):
    """仅用于事后检验。股票在下一天开盘买入，第 span 根日线收盘退出。"""
    days = m.days[k]
    i = days.index(day)
    if i+span >= len(days) or days[i+span] > m.dates[-1]:
        return None
    start, end = days[i+1], days[i+span]
    opening = m.bars[k][start]["open"]
    ratio = 1.
    for d in days[i+1:i+span+1]:
        if d != start:
            ratio *= m.split[k].get(d, 1.)
    return 100*(m.bars[k][end]["close"]*ratio/opening-1)


def validation(actual, signals, skip=(), span=20):
    result = {}
    for state in ("突破", "回调", "修复", "警戒", "结束"):
        scores, incomplete = [], 0
        for k, rows in signals.items():
            if k in skip:
                continue
            prev = -span
            for i, day in enumerate(actual.m.days[k]):
                signal = rows.get(day)
                if (not signal or not signal.turn or signal.state != state or i-prev < span
                        or day <= START or day not in actual.marks or actual.marks[day][k] <= 0):
                    continue
                prev = i
                r = forward(actual.m, k, day, span)
                if r is None:
                    incomplete += 1
                else:
                    scores.append(r)
        result[state] = dict(n=len(scores), truncated=incomplete,
                             positive=sum(x > 0 for x in scores),
                             median=median(scores) if scores else None)
    return result


def leaders_at_close(actual, window=60):
    """以原账户当晚可见的持仓为比较池。两市收盘齐备后排名，不用全年事后股票池。"""
    m = actual.m
    leaders = {}
    for day, held in actual.marks.items():
        returns = {}
        for k in held:
            i = bisect_right(m.days[k], day)-1
            if i < window:
                continue
            start, end = m.days[k][i-window], m.days[k][i]
            factor = prod(f for d, f in m.split[k].items() if start < d <= end)
            returns[k] = m.bars[k][end]["close"]*factor/m.bars[k][start]["close"]-1
        order = sorted(returns, key=lambda k: (-returns[k], k)) if len(returns) >= 8 else []
        leaders[day] = {k for k in order[:ceil(len(order)/4)] if returns[k] > 0}
    return leaders


class CoreException(ProfitBook):
    """只改动上轮触发获利退出的时点，其他决策沿用上轮。"""

    def __init__(self, m, signals, *, legacy, exclude=(), allow_pullback=True):
        super().__init__(m, Rule(fixed_core=True), features=legacy)
        self.signals, self.exclude = signals, exclude
        self.allow_pullback = allow_pullback
        self.observed, self.saved = {}, []

    def session(self, day, prev):
        super().session(day, prev)
        for k, w in self.watches.items():
            s = self.signals[k].get(day)
            if s:
                self.observed[k] = s
                if w.core_only and not s.active:
                    w.breached = True

    def unwind(self, k):
        w = self.watches[k]
        s = self.observed.get(k)
        if (k in self.exclude or w.core_only or not s or not s.active or s.state == "警戒"
                or (not self.allow_pullback and s.state == "回调")):
            return super().unwind(k)
        p, lot = self.px[k], self.lots[k]
        sell = self.pos[k]-lot
        if sell < 0 or p <= self.cost[k] or self.original[k] <= 0:
            return super().unwind(k)
        fee = self.charge(k, p, sell) if sell else 0.
        realized = w.realized+(p-self.cost[k])*sell-fee
        minimum = 15 if k.endswith(".HK") else 1.
        rate = self.cfg.friction+self.cfg.extra_fee
        limit = (self.cost[k]+(w.floor-realized+minimum)/lot)/(1-rate)
        if p <= limit:
            return super().unwind(k)
        if sell:
            self.reason = "只留一手"
            self.trade(k, -sell, fee)
            self.reason = ""
        w.core_only, w.breached = True, False
        w.stop = max(0., limit)
        self.saved.append((self.day, k, p, lot, w.stop, s.state))

    def after_open(self, opened):
        for k in self.watches.keys() & opened:
            w = self.watches[k]
            if w.core_only and w.realized+self.at_stop(k, self.px[k]) < w.floor-EPS:
                w.breached = True
        super().after_open(opened)
