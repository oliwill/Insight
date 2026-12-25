"""按信息披露日和交易日重建突破证据。将信号和事后检验隔离。"""
from bisect import bisect_left
from collections import defaultdict
from functools import lru_cache
from math import prod
from statistics import median
from types import SimpleNamespace

from backtest.annual_simulation import START, symbol
from backtest.profit_replay import ProfitBook
from backtest.trend_replay import TrendBook, classify, forward


def latest(rows, day):
    return max((r for r in rows if r["published"] < day and r["period_end"] < r["published"]),
               key=lambda r: (r["period_end"], r["published"]), default={})


def fundamental(r):
    growth, income, prior = (r.get(f) for f in ("revenue_yoy", "profit", "profit_prior"))
    if (income is not None and income <= 0) or (growth is not None and growth < 20):
        return False
    if None in (growth, income, prior):
        return None
    return growth >= 20 and income > max(0, prior)


def indexes(raw):
    return {symbol(k): {x["date"]: x for x in v} for k, v in raw.items()}


def factors(raw):
    return {symbol(k): {x["date"]: x["after"]/x["before"] for x in v}
            for k, v in raw.items()}


def split_between(actions, start, end):
    return prod(f for d, f in actions.items() if start < d <= end)


class Evidence:
    def __init__(self, market, signals, statements, sector, bars, splits, operating=None):
        self.m, self.signals = market, signals
        self.statements = {symbol(k): v for k, v in statements.items()}
        self.operating = {(symbol(k), r["period_end"], r["published"]): r["operating"]
                          for k, rows in (operating or {}).items() for r in rows}
        self.sector = {symbol(k): v for k, v in sector.items()}
        self.bars, self.splits = indexes(bars), factors(splits)
        self.days = {k: sorted(b) for k, b in self.bars.items()}
        self.at = lru_cache(None)(self._at)

    def movement(self, k, start, end):
        b = self.bars.get(k, {})
        if any(not b.get(d, {}).get("volume") or b[d]["close"] <= 0 for d in (start, end)):
            return None
        ratio = split_between(self.splits.get(k, {}), start, end)
        return 100*(b[end]["close"]*ratio/b[start]["close"]-1)

    def industry(self, k, day):
        item = self.sector.get(k) or {}
        proxy, base = item.get("proxy"), item.get("benchmark")
        days = self.days.get(base, [])
        out = dict(proxy=proxy, benchmark=base, sector=None, market=None, industry=None)
        if not proxy or day not in days or days.index(day) < 20:
            return out
        start = days[days.index(day)-20]
        a, b = (self.movement(t, start, day) for t in (proxy, base))
        out.update(sector=a, market=b)
        if None not in (a, b):
            out["industry"] = a > max(0, b)
        return out

    def _at(self, k, day):
        r = latest(self.statements.get(k, []), day)
        op = self.operating.get((k, r.get("period_end"), r.get("published")))
        s = self.signals[k].get(day)
        bar = self.m.bars[k][day]
        spread = bar["high"]-bar["low"]
        location = (bar["close"]-bar["low"])/spread if spread > 0 else None
        v, distance = None, None
        if s and s.atr > 0 and location is not None and s.volume_ratio > 0:
            distance = (bar["close"]-s.recent_high)/s.atr
            v = 0 < distance <= 2 and s.volume_ratio >= 1.2 and location >= .6
        return dict(symbol=k, date=day, period=r.get("period_end"), published=r.get("published"),
                    growth=r.get("revenue_yoy"), profit=r.get("profit"), prior=r.get("profit_prior"),
                    fund=fundamental(r), operating=op, volume=v, level=location, distance=distance,
                    state=s.state if s else None, onset=bool(s and s.onset),
                    price=bar["close"], pivot=s.recent_high if s else None,
                    ma20=s.short if s else None, ma50=s.long if s else None,
                    ratio=s.volume_ratio if s else None, **self.industry(k, day))


def confirms(row, mode="all"):
    flags = [row[x] for x in ("fund", "industry", "volume")]
    if mode in ("fund", "industry", "volume"):
        return row[mode] is True
    if mode == "known":
        return None not in flags
    if mode == "two":
        return flags.count(True) >= 2
    if mode == "operating":
        return all(flags) and row["operating"] is not None and row["operating"] > 0
    if mode == "all":
        return all(flags)
    raise ValueError("未知筛选规则")


def outcome(m, k, day, pivot):
    """此函数仅读取检验窗口，禁止由交易逻辑调用。"""
    days = m.days[k]
    i = days.index(day)
    ds = [d for d in days[i+1:i+21] if d <= m.dates[-1]]
    prices = [m.bars[k][d]["close"]*split_between(m.split[k], day, d) for d in ds]
    hold = min(prices[:3]) >= pivot if len(ds) >= 3 else None
    failed = next((d for d, p in zip(ds, prices) if p < pivot), None)
    return dict(hold=hold, lost=failed, n=len(ds), ret=forward(m, k, day),
                delayed=forward(m, k, ds[2], 17) if len(ds) == 20 else None,
                ret40=forward(m, k, day, 40))


def examine(ev, k, day):
    row = ev.at(k, day)
    return dict(**row, **outcome(ev.m, k, day, row["pivot"]))


def sample(ev, actual, *, onset=False):
    for k, days in sorted(ev.m.days.items()):
        last = -20
        for i, d in enumerate(days):
            s = ev.signals[k].get(d)
            if (d > START and s and s.state == "突破" and s.turn and (s.onset or not onset) and i-last >= 20
                    and actual.marks.get(d, {}).get(k, 0) > 0):
                last = i
                yield examine(ev, k, d)


def stats(events, field="ret"):
    returns = [r[field] for r in events if r[field] is not None]
    return dict(n=len(returns), positive=sum(x > 0 for x in returns),
                strong=sum(x >= 20 for x in returns), failed=sum(x <= -10 for x in returns),
                median=median(returns) if returns else None)


class Filtered(ProfitBook):
    def __init__(self, m, evidence, mode="all", *, skip=(), **kwargs):
        super().__init__(m, **kwargs)
        self.evidence, self.mode, self.skip = evidence, mode, skip
        self.decisions = []

    def allow_profit(self, k, signal_day):
        row = self.evidence.at(k, signal_day)
        passed = k in self.skip or (row["state"] == "突破" and
                                    (self.mode == "trend" or confirms(row, self.mode)))
        self.decisions.append((k, signal_day, self.day, passed))
        return passed


class FilteredTrend(TrendBook):
    def __init__(self, m, evidence, **kwargs):
        super().__init__(m, evidence.signals, **kwargs)
        self.evidence = evidence

    def allow_profit(self, k, signal_day):
        return confirms(self.evidence.at(k, signal_day))


class EntryBook(ProfitBook):
    """仅测试实际买入机会遇到最近三日突破时，是否放弃不合格的新仓。"""
    def __init__(self, m, evidence, *, invalid_only=False, skip=(), **kwargs):
        super().__init__(m, **kwargs)
        self.ev, self.invalid_only, self.skip = evidence, invalid_only, skip
        self.blocked = []

    def proposal(self, k, contract=None):
        offer = super().proposal(k, contract)
        if k in self.skip or not offer[0] or offer[2] != "entry":
            return offer
        days = self.m.days[k]
        end = bisect_left(days, self.day)
        closed = days[max(0, end-3):end]
        for d in reversed(closed):
            s = self.ev.signals[k].get(d)
            if not s or not s.turn or s.state != "突破":
                continue
            failed = any(self.m.bars[k][j]["close"] * split_between(self.m.split[k], d, j)
                         < s.recent_high for j in closed if j > d)
            if failed or (not self.invalid_only and not confirms(self.ev.at(k, d))):
                self.blocked.append((k, self.day, d, failed))
                return 0, 0, "screened"
            break
        return offer


def qualified_days(ev):
    qualified = defaultdict(set)
    for k, table in ev.signals.items():
        for d, s in table.items():
            if s.state == "突破" and confirms(ev.at(k, d)):
                qualified[d].add(k)
    return qualified


def domestic(read, end):
    k = "300077.SZ"
    bars, splits = read("ashare_bars"), read("ashare_splits")
    fs = read("ashare_fundamentals")[k]
    reports = []
    for r in fs:
        prior = next((p for p in fs if p["period_end"] == str(int(r["period_end"][:4])-1)
                      + r["period_end"][4:] and p["announced"] < r["announced"]), {})
        reports.append(dict(published=r["announced"], period_end=r["period_end"],
                            revenue_yoy=r["revenue_yoy_pct"], profit=r["net_profit"],
                            profit_prior=prior.get("net_profit")))
    data = indexes(bars)[k]
    m = SimpleNamespace(bars={k:data}, split={k:factors(splits).get(k,{})},
                        days={k:sorted(data)}, dates=[end])
    sectors = {k:dict(proxy="512480.SH", benchmark="510300.SH")}
    signals = {k:classify(data, m.split[k])}
    return Evidence(m, signals, {k:reports}, sectors, bars, splits)


def ledger_check(ev, ledger):
    k = ledger["ticker"]
    days = ev.m.days[k]
    trades = [r for r in ledger["records"] if r["matched"]]
    observed = []
    for r in trades:
        d = r["date"]
        bar = ev.m.bars[k][d]
        if not (0 < days.index(d) and d <= ev.m.dates[-1] and r["qty"]
                and bar["low"]-.005 <= r["price"] <= bar["high"]+.005):
            raise ValueError(f"{d} 成交与当日日线不一致")
        prior = days[days.index(d)-1]
        observed.append(dict(**r, previous=prior, before=ev.at(k, prior)))
    inferred = ledger["quantity"]+sum(r["qty"] for r in trades if r["date"] > ledger["snapshot"])
    if inferred != ledger["conditional"]:
        raise ValueError("Notion 快照与后续成交不符")
    return observed


class RetestBook(ProfitBook):
    """额外时点对照。先等三个完整收盘，用第三天的成本、ATR 和可用资金重算。"""
    def __init__(self, m, evidence, legacy, *, mode=None, **kwargs):
        self.ev, self.legacy, self.mode = evidence, legacy, mode
        super().__init__(m, features=self._close, **kwargs)

    def _close(self, k, day):
        signal = self.legacy(k, day)
        if not signal:
            return None
        price, atr, _, stretch = signal
        days = self.m.days[k]
        i = days.index(day)
        window = days[i-3:i+1] if i >= 3 else []
        valid = False
        if len(window) == 4 and all(self.marks.get(d, {}).get(k, 0) > 0 for d in window):
            start = window[0]
            s = self.ev.signals[k].get(start)
            if (s and s.turn and s.state == "突破" and
                    (not self.mode or confirms(self.ev.at(k, start), self.mode))):
                valid = all(self.m.bars[k][d]["close"] * split_between(self.m.split[k], start, d)
                            >= s.recent_high for d in window[1:])
        return price, atr, valid, stretch
