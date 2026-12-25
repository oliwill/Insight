"""三标的跨市场同跌诊断。只做事后解释，全年统计不进入买卖信号。"""
from bisect import bisect_left
from datetime import date
from math import isfinite, prod
from statistics import correlation, linear_regression

from backtest.annual_simulation import Book, Market, Settings

HK, US, CN = "06869.HK", "MU.US", "300077.SZ"
BENCH = {HK: "02800.HK", US: "SPY.US", CN: "510300.SH"}
END = "2026-12-24"


def _returns(bars, splits, end=END):
    result = {}
    for a, b in zip(bars, bars[1:]):
        start, day = a["date"], b["date"]
        if day <= start:
            raise ValueError("行情日期须严格递增")
        if not "2026-01-01" <= day <= end:
            continue
        if any(r.get("suspended") or r["volume"] <= 0 or r["close"] <= 0
               or not isfinite(r["close"]) for r in (a,b)):
            continue
        factor = prod(x["after"]/x["before"] for x in splits if start < x["date"] <= day)
        result[day] = b["close"]*factor/a["close"]-1
    return result


def _align(left, right, previous_us=False):
    """左边为亚洲，右边可为美股。美国休市时只取首次配对，不重复使用同一个美国交易日。"""
    days = sorted(right)
    pairs = []
    for d in sorted(left):
        key = d
        if previous_us:
            i = bisect_left(days,d)-1
            if i < 0 or (pairs and pairs[-1][1]==days[i]):
                continue
            key = days[i]
            if (date.fromisoformat(d)-date.fromisoformat(key)).days > 4:
                continue
        if key in right:
            pairs.append((d,key,left[d],right[key]))
    return pairs


def _residual(asset, index):
    fit = linear_regression(index, asset)
    return [x-fit.slope*i-fit.intercept for x,i in zip(asset,index)]


def _stats(data, first, second, lag=False):
    pairs = _align(data[first], data[second], lag)
    if len(pairs)<60:
        raise ValueError("不足 60 个共同观察日")
    x,y = zip(*(r[2:] for r in pairs))
    roll = [(correlation(x[i-20:i],y[i-20:i]),pairs[i-1][0]) for i in range(20,len(x)+1)]
    worst = min(pairs, key=lambda t:t[2]+t[3])
    result = dict(left=first,right=second,lag=lag,n=len(pairs),first=pairs[0][0],last=pairs[-1][0],
                  rho=correlation(x,y),low20=min(roll),high20=max(roll),last20=roll[-1][0],
                  last60=correlation(x[-60:],y[-60:]),worst=worst,
                  left_falls=sum(a<=-.03 for a in x),right_falls=sum(b<=-.03 for b in y),
                  both=sum(a<=-.03 and b<=-.03 for a,b in zip(x,y)))
    if first in BENCH and second in BENCH:
        i,j = data[BENCH[first]],data[BENCH[second]]
        matched = [(a,b,i[s],j[t]) for s,t,a,b in pairs if s in i and t in j]
        if len(matched)>=60:
            a,b,u,v = zip(*matched)
            result.update(residual=correlation(_residual(a,u), _residual(b,v)), controls=len(matched))
    return result


def _snapshot(snap):
    stock, = [x for x in snap["holdings"] if x["symbol"]==CN]
    if stock["qty"]<=0 or abs(stock["qty"]*stock["price"]-stock["value"])>=.01:
        raise ValueError("A 股快照数量与市值不符")
    sector = [x for x in snap["holdings"] if x["industry"]==stock["industry"]]
    value = sum(x["value"] for x in sector)
    return dict(date=snap["date"],qty=stock["qty"],stock=stock["value"],sector=value,
                industry=stock["industry"],names=[x["name"] for x in sector],nav=snap.get("nav"),
                loss=value*.10,sector_weight=value/snap["nav"] if snap.get("nav") else None)


def analyze(read):
    m = Market(read,end=END)
    b = Book(m,Settings())
    data = {}
    for prices,adjustments,names in [
        ("bars","splits",{"6869.HK":HK,US:US}),
        ("ashare_bars","ashare_splits",{k:k for k in (CN,"512480.SH","510300.SH")}),
        ("sector_bars","sector_splits",{k:k for k in ("02800.HK","SPY.US","SOXX.US")}),
    ]:
        source, splits = read(prices),read(adjustments)
        for key,k in names.items():
            data[k] = _returns(source[key],splits.get(key,[]))
    pairs = [_stats(data,k,l,lag) for k,l in [(HK,US),(CN,US),(CN,HK)]
             for lag in ([False,True] if l==US else [False])]
    proxy = [_stats(data,k,l) for k,l in [(US,"SOXX.US"),(CN,"512480.SH")]]
    value = {k:b.pos[k]*b.px[k]/b.fx_of(k) for k in (HK,US)}
    d,_,x,y = pairs[0]["worst"]
    common = dict(date=d,hk=x,us=y,loss=-x*value[HK]-y*value[US])
    start = dict(date=m.dates[0],positions={k:b.pos[k] for k in value},value=value,nav=b.initial,
                 percent=sum(value.values())/b.initial,loss=sum(value.values())*.1)
    return dict(pairs=pairs,proxy=proxy,opening=start,common=common,
                cn=[_snapshot(s) for s in sorted(read("concentration_cn"),key=lambda x:x["date"])])


def note(result):
    rows = [
        "### 三只股票的共同风险",
        "",
        "下表使用本地收盘价计算各自的日收益，按拆合股调整，不计股息或汇率变化。"
        "每个交易日只取一条有效观测，不填补休市价格。美股同日收盘晚于亚洲，仅用于事后描述。"
        "前美后亚采用亚洲交易日前最近的美股收盘，最多相隔四个自然日，同一美股日只配一次。",
        "",
        "| 左侧 / 右侧 | 时序 | 样本 | 全期相关 | 20 日滚动范围 | 最近 60 日 | 剔除大盘后 | 右侧跌至少 3% 时两者同跌至少 3% | 左侧平时跌至少 3% |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for v in result["pairs"]:
        timing = "前美后亚" if v["lag"] else "同日"
        controlled = f'{v["residual"]:.2f}（{v["controls"]} 日）' if "residual" in v else "—"
        conditional = f'{v["both"]}/{v["right_falls"]}（{v["both"]/v["right_falls"]:.1%}）' if v["right_falls"] else "—"
        rows.append(f'| {v["left"]} / {v["right"]} | {timing} | {v["n"]} | {v["rho"]:.2f} '
                    f'| {v["low20"][0]:.2f} 至 {v["high20"][0]:.2f} | {v["last60"]:.2f} | {controlled} '
                    f'| {conditional} | {v["left_falls"]/v["n"]:.1%} |')
    mu,cn = result["proxy"]
    o,c = result["opening"],result["common"]
    rows += [
        "",
        "长飞、美光、国民技术分别用 02800.HK、SPY.US、510300.SH 作大盘参照。选取共同有效样本，"
        "各自用带截距回归扣除本地市场日收益影响，再计算残差相关。窗口按配对日计，重叠窗口不是独立试验。"
        "全部统计只用于复盘，短期共跌不证明业务因果或未来传导。",
        "",
        f'美光与 SOXX.US 同日相关 {mu["rho"]:.2f}（{mu["n"]} 日），国民技术与 512480.SH 为 '
        f'{cn["rho"]:.2f}（{cn["n"]} 日）。两者各自对本地半导体价格有暴露，'
        "跨市场的直接相关仍需单独看。长飞按光通信分类，价格共振不能直接证明三家公司共享订单。"
        "行业代理只用于诊断，未将代理视为本人持仓。",
        "",
        f'以 {o["date"]} 年度回放期初股数计，长飞 {o["positions"][HK]:g} 股和美光 {o["positions"][US]:g} 股，'
        f'合计占净值 {o["percent"]:.2%}。两股同时下跌 10%，固定汇率、其他资产不变时将损失 '
        f'{o["loss"]:,.2f} 美元，占期初净值 {o["loss"]/o["nav"]:.2%}。'
        f'观察期内同日等权跌幅最大的 {c["date"]}，长飞 {c["hk"]:+.2%}，美光 {c["us"]:+.2%}。'
        f'将这组冲击重施于期初仓位，估算损失 {c["loss"]:,.2f} 美元，不能当作当天账户实亏。',
        "",
        "### 国民技术与 A 股同类持仓",
        "",
        "| 快照 | 国民技术股数 | 国民技术市值（元） | 同类持仓 | 同类合计（元） | 占账户净值 | 同跌 10% 的损失（元） |",
        "|---|---:|---:|---|---:|---:|---:|",
    ]
    for v in result["cn"]:
        share = f'{v["sector_weight"]:.2%}' if v["sector_weight"] is not None else "缺净值"
        rows.append(f'| {v["date"]} | {v["qty"]} | {v["stock"]:,.2f} | {"、".join(v["names"])} | '
                    f'{v["sector"]:,.2f} | {share} | {v["loss"]:,.2f} |')
    rows += ["", "按快照的半导体与电子标签合计名义市值。只计已归类项目，未穿透其他基金，不能推断真实重仓比例。"
             "两次快照独立，A 股只用自有资金，未与长桥净值相加。"]
    return "\n".join(rows)
