"""复核上轮逐日结果，按相同历史机会复算组合共同风险。"""
import argparse
from collections import Counter
from dataclasses import asdict, replace
from functools import lru_cache
import json
from math import ceil
from pathlib import Path
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from backtest.annual_simulation import EPS, Market, Settings
from backtest.breakout_replay import Evidence
from backtest.concentration import market_values
from backtest.dynamic_budget import Budget
from backtest.entry_allocation import grade
from backtest.holding_cycle import Hold
from backtest.portfolio_stress import Factors, STATES, Stress, StressBook, shock
from backtest.profit_replay import features_for
from backtest.reentry import snapshot
from backtest.sleeves import Sleeves, weekly
from backtest.trend_replay import ActualBook, tape
from backtest.utilization import GRAD
from scripts.concentration_sectors import classify
from scripts import stress_cases


BASE = Budget(weight=0.)
GATE = Budget(mode="gate")
STYLE = Sleeves(weeks=3,trail=8.,daily_signal="recover",add="daily")
OFF = Stress(False,False,False,False)
MAIN = Stress()
PAIR = (stress_cases.HK,stress_cases.US)


def scenarios():
    yield "actual","原始交易",None,OFF,{}, "actual"
    yield "gate","只限制买入",GATE,OFF,{}, "gate"
    yield "base","前轮双线",BASE,OFF,{}, "capital"
    yield "dynamic","三档联动",BASE,MAIN,{},None
    for k,title,params in [
        ("finance","仅调仓位与融资",dict(finance=True)),
        ("industry","仅调行业上限",dict(industry=True)),
        ("theme","仅合并硬件链",dict(theme=True)),
        ("network","仅限制联动持仓",dict(rolling=True)),
        ("groups","硬件链与联动",dict(theme=True,rolling=True))]:
        yield k,title,BASE,replace(OFF,**params),{},None
    for k,title,params in [
        ("entry","行业与联动只限新单",dict(trim=False)),
        ("common","不调整仓位与融资",dict(finance=False)),
        ("nofactor","只调仓位与行业",dict(theme=False,rolling=False)),
        ("noindustry","保留原行业上限",dict(industry=False)),
        ("nocore","降仓不优先留核心",dict(protect=False)),
        ("stable","固定常态",dict(fixed=0)),("middle","固定谨慎",dict(fixed=1)),
        ("defend","固定防守",dict(fixed=2)),
        ("short","相关窗口 20 日",dict(window=20)),
        ("long","相关窗口 60 日",dict(window=60)),
        ("tight","相关门槛 0.40",dict(threshold=.40)),
        ("loose","相关门槛 0.70",dict(threshold=.70)),
        ("group_tight","共同组 30、20、12",dict(cap=(.30,.20,.12))),
        ("group_loose","共同组 40、30、23",dict(cap=(.40,.30,.23))),
        ("cash","更高现金下限",dict(stocks=(1.,.75,.50))),
        ("cashlite","较低现金下限",dict(stocks=(1.30,1.10,.90))),
        ("lowsector","行业 25、18、12",dict(buckets=(.25,.18,.12))),
        ("nosector","行业三档均 30%",dict(buckets=(.30,.30,.30)))]:
        yield k,title,BASE,replace(MAIN,**params),{},None
    for key,title,p,opts,anchor in [
        ("gate","仅准入",GATE,{},"gate"),
        ("resize","含缓冲缩量",replace(BASE,resize=True),{},"resize"),
        ("weak","回吐只减弱势",Budget(trend="weak"),{},"weak"),
        ("cost","单边多 0.3%",BASE,dict(config=Settings(extra_fee=.003)),"slowCost"),
        ("exclude","剔除两股",BASE,dict(limits=replace(GRAD,neutral=PAIR)),"slowEx"),
        ("omit_hk","移除长飞",BASE,dict(limits=replace(GRAD,neutral=PAIR[:1])),None),
        ("omit_us","移除美光",BASE,dict(limits=replace(GRAD,neutral=PAIR[1:])),None),
        ("later","跨年五日过渡",replace(BASE,transition=5),{},"slowStep")]:
        if key!="gate":
            yield key,title+" · 对照",p,OFF,opts,anchor
        yield key+"_dyn",title+" · 三档",p,MAIN,opts,None
        yield key+"_entry",title+" · 限新单",p,replace(MAIN,trim=False),opts,None
    # 首轮看到继承仓和末手的影响后，固定相同的单股退出，再拆解市场分档。
    for k,name,opts in [
        ("g","保留原退出",{}),
        ("ge","保留原退出且剔除两股",dict(limits=replace(GRAD,neutral=PAIR))),
        ("gc","保留原退出且成本上调",dict(config=Settings(extra_fee=.003)))]:
        for tag,title,r in [
            ("ref","对照",OFF),("fund","仅调整融资现金",replace(OFF,finance=True)),
            ("risk","仅约束新增敞口",replace(MAIN,finance=False,trim=False)),
            ("entry","动态现金与新单",replace(MAIN,trim=False)),
            ("all","主动纠偏",MAIN)]:
            if k=="g" and tag in ("ref","entry","all"):
                continue
            yield k+"_"+tag,name+" · "+title,GATE,r,opts,None
    for key,title,changes in [
        ("g0","市场常态不变",dict(fixed=0)),("g1","固定谨慎",dict(fixed=1)),
        ("g2","固定防守",dict(fixed=2)),("g3","更高现金",dict(stocks=(1.,.75,.50))),
        ("g4","较低现金",dict(stocks=(1.30,1.10,.90))),
        ("g5","只限行业",dict(rolling=False,theme=False)),
        ("g6","只限共振",dict(industry=False,theme=False)),
        ("g7","只限硬件",dict(industry=False,rolling=False))]:
        yield key,"现金与新单 · "+title,GATE,replace(MAIN,trim=False,**changes),{},None
    for i in (6,8,10):
        p = Budget(weight=0.,capital=i/100,hard=i/100,soft=i/100)
        yield "guard"+str(i),f"现金与新单 · 持仓压力 {i}%",p,replace(MAIN,trim=False),{},None


def summarize(b,fac,key,name,rule):
    actual = b.actual
    mapping,m = fac.mapping,b.m
    days = []
    fx = m.initial["fx"]
    cuts = Counter()
    if not actual:
        cuts.update(x["day"] for x in b.actions)
        cuts.update(x["day"] for x in b.executions if x["reason"]=="共同风险减仓" and x["qty"]<0)
    for j,d in enumerate(m.dates[1:]):
        fx = m.fx.get(d,fx)
        nav = b.wealth[j+1]
        values = {k:v/nav for k,v in market_values(m,b.marks[d],d,fx).items()}
        if abs(b.weights[j]-sum(values.values()))>1e-6:
            raise ValueError("持仓估值不一致 "+d)
        # 诊断口径固定，避免某组因不设约束而被记成零敞口。
        groups = fac.groups(d,values,MAIN)
        pt = shock(values,mapping,groups)
        state = fac.state[d] if rule.fixed is None else rule.fixed
        core = sum(x["usd"] for x in b.pieces[d].values())/nav if not actual else 0.
        pt.update(day=d,regime=STATES[state],stock=b.weights[j],debt=b.debts[j],
                  cash=1-b.weights[j],cuts=cuts[d],core=core,values=values)
        days.append(pt)
    perf = b.result()
    row = dict(key=key,name=name,returns=perf["returns"],drawdowns=perf["drawdowns"])
    for field in ("shock","group","stock","debt","cash","regime","cuts"):
        row[field] = [None]+[x[field] if field in ("regime","cuts") else round(100*x[field],6) for x in days]
    metrics = {k:perf[k] for k in ("total_return","max_drawdown","peak","trough","turnover","fees_pct")}
    for f in ("shock","group","stock","debt","cash","core","combined","down","sector_shock"):
        all_values = [100*x[f] for x in days]
        metrics[f] = mean(all_values)
        metrics["peak_"+f] = max(all_values)
    n = ceil(.05*len(days))
    if not actual:
        risks = [x["risk"]/x["nav"] for x in b.history]
        metrics.update(risk_peak=100*max(risks),above8=sum(v>.08+EPS for v in risks),
                       above4=sum(v>.04+EPS for v in risks))
    splits = m.dates.index("2026-06-30")
    metrics.update(name=name,worst5=mean(sorted([100*v["combined"] for v in days],reverse=True)[:n]),
                   h1=100*(b.wealth[splits]/b.initial-1),h2=100*(b.wealth[-1]/b.wealth[splits]-1),
                   pair={k:100*b.attribution.get(k,0.)/b.initial for k in PAIR},
                   cuts=sum(cuts.values()),borrowed=sum(x["debt"]>EPS for x in days),
                   over30=sum(x["group"]>.30+EPS for x in days),
                   group_sales=sum(x["reason"]=="共同风险减仓" and x["qty"]<0 for x in getattr(b,"executions",[])),
                   guard_days=sum(d["stock"]>rule.stocks[STATES.index(d["regime"])]+EPS for d in days),
                   peak_day=max(days,key=lambda v:v["combined"])["day"],
                   triggers=getattr(b,"denied",0),purchases=len(getattr(b,"flows_b",[])))
    return row,metrics,days


def simulate(source,prior):
    def read(k):
        return json.loads((source/(k+".json")).read_text(encoding="utf-8"))
    ref = json.loads(prior.read_text(encoding="utf-8"))
    if ref["kind"]!="dynamic_budget" or ref["end"]!=stress_cases.END:
        raise ValueError("请提供同一截止日的前轮风险预算归档")
    cases = stress_cases.analyze(read)
    m = Market(read,end=ref["end"])
    sectors = read("concentration_sectors")
    if (m.dates!=ref["dates"] or set(m.ref)!=set(m.dates[1:]) or read("tail")["date"]<ref["end"]
            or sectors!=classify(read("sector_map"),read("bars")) or len(m.final)!=ref["end_count"]
            or dict(m.audit)!=ref["audit"] or sum(map(len,m.ledger.values()))!=ref["contracts"]):
        raise ValueError("输入未通过校验")
    signals = tape(m)
    ev = Evidence(m,signals,read("breakout_fundamentals"),read("sector_map"),
                  read("sector_bars"),read("sector_splits"),read("breakout_operating"))
    args = (m,lru_cache(None)(lambda k,d:grade(ev,k,d)),sectors,signals,Hold(lock_at=6))
    factors = Factors(m,sectors,read("sector_bars"),read("sector_splits"))
    kw = dict(snap=lru_cache(None)(lambda k,d:snapshot(ev,k,d)),
              weeks=lru_cache(None)(lambda k,d,n:weekly(m,k,d,n)),features=features_for(m),
              factors=factors,rule_set=STYLE)
    actual = ActualBook(m).run()
    anchors = {s["key"]:s for s in ref["series"]}
    out = {x:ref[x] for x in ("dates","end","initial","audit","symbols","contracts","end_count")}
    out.update(kind="portfolio_stress",votes=factors.votes,states=factors.state,cases=cases,
               series=[],metrics={},details={},settings={})
    for k,title,p,rule,opts,anchor in scenarios():
        b = StressBook(*args,policy=p,rules=rule,**kw,**opts).run() if p else actual
        if (+b.original!=+actual.original or abs(b.initial-actual.initial)>1e-6
                or any(x["after"]>x["nav"]*.04+EPS for x in getattr(b,"flows_b",[]))
                or any(x["asof"]>=x["day"] for x in getattr(b,"entries",[]))
                or any(x["signal"]>=x["day"] or x["week"]>=x["day"] for x in getattr(b,"adds_s",[]))):
            raise ValueError("订单、风险或时间校验失败 "+k)
        series,stats,days = summarize(b,factors,k,title,rule)
        if anchor and any(series[x]!=anchors[anchor][x] for x in ("returns","drawdowns")):
            raise ValueError("前轮复算不一致 "+k)
        out["series"].append(series)
        out["metrics"][k] = stats
        out["settings"][k] = dict(rule=asdict(rule),anchor=anchor,policy=asdict(p) if p else None,
                                  limits=asdict(b.limits) if p else None,account=asdict(b.stock_config) if p else None)
        if k in ("actual","base","dynamic","gate","entry","common","gate_dyn","finance","gate_entry",
                 "exclude_dyn","resize_dyn","theme","network","nocore","group_loose","later_dyn",
                 "industry","g_fund","guard8","ge_entry","gc_entry"):
            out["details"][k] = dict(days=days,orders=getattr(b,"executions",[]),
                                     sales=getattr(b,"choices",[]),buys=getattr(b,"flows_b",[]))
    return out


def comparison(r,keys):
    lines = ["| 情景 | 累计收益 | 最大回撤 | 平均股票仓位 | 融资日 | 最高共同组 | 最差 5% 日平均压力 | 持仓风险 >8% 日数 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for key in keys:
        v = r["metrics"][key]
        lines.append(f'| {v["name"]} | {v["total_return"]:+.2f}% | {v["max_drawdown"]:.2f}% | '
                     f'{v["stock"]:.2f}% | {v["borrowed"]} | {v["peak_group"]:.2f}% | '
                     f'{v["worst5"]:.2f}% | {v.get("above8","—")} |')
    return "\n".join(lines)


def note(r,name):
    m = r["metrics"]
    days = r["details"]["actual"]["days"]
    max_group = max(days,key=lambda x:x["group"])
    basket = "、".join(max_group["members"])
    states = Counter(r["states"].values())
    series = {x["key"]:x for x in r["series"]}
    def pair(key):
        return f'{m[key]["total_return"]:+.2f}% / {m[key]["max_drawdown"]:.2f}%'
    stress = []
    for k in ("actual","gate","base","dynamic","industry","gate_entry","gate_dyn"):
        v = m[k]
        stress.append(f'| {v["name"]} | {v["peak_down"]:.2f}% | {v["peak_shock"]:.2f}% | '
                      f'{v["peak_sector_shock"]:.2f}% | {v["peak_combined"]:.2f}% | {v["peak_day"]} |')
    stress_text = "\n".join(stress)
    extra = []
    for k in ("gate","base","dynamic","industry","gate_entry","gate_dyn"):
        v = m[k]
        hk,us = [v["pair"][s] for s in PAIR]
        extra.append(f'| {v["name"]} | {v["h1"]:+.2f}% | {v["h2"]:+.2f}% | '
                     f'{hk:+.2f} | {us:+.2f} | {v["total_return"]-hk-us:+.2f} | {v["core"]:.2f}% |')
    extra_text = "\n".join(extra)
    base,main = m["base"],m["dynamic"]
    same = sum(x!=y for x,y in zip(series["gate_entry"]["returns"],series["g2"]["returns"]))
    return f"""# 哪些持仓会一起下跌

截至 {r["end"]} · [逐日交互图](./{name}.html) · [完整复算数据](./{name}.json)

**建议先做敞口提示和新单校验，保留原有账户硬限制。** 与上轮双线相比，三档主试验收益变化 {main["total_return"]-base["total_return"]:+.2f} 个百分点，最大回撤变化 {main["max_drawdown"]-base["max_drawdown"]:+.2f} 个百分点（正数为收窄）。主组融资 {main["borrowed"]} 天，额外行业与联动减仓 {main["group_sales"]} 笔。结果不能证明某个主动卖出阈值有效。

保留原技术退出、仅对新增行业与联动风险设限，同时按市场控制融资和现金，得到 {pair("gate_entry")}。它不执行前轮两条持仓纠偏线，日终持仓及预留估算风险仍有 {m["gate_entry"]["above8"]} 天超过净值 8%。与固定防守组逐日收益有 {same} 个日期不同。不能把结果全部解释为成功识别了市场状态。

## 一、三个标的与两个账户

{stress_cases.note(r["cases"])}

## 二、看似分散的持仓

{max_group["day"]} 的账户估值中有 {len(max_group["values"])} 个持仓，最大组包含 {len(max_group["members"])} 个。锚点为 {max_group["label"]}，组内为 {basket}。这些持仓的名义市值合计为净值的 {sum(max_group["values"][k] for k in max_group["members"]):.2%}，按日目标倍数估计的总敞口为 {max_group["group"]:.2%}。这天并非所有市场均开市，估值采用最近可用收盘。以锚点形成的组不要求每两个成员都高度相关。

**三种检查并行进行。** 同一行业按绝对敞口加总。半导体、光通信和算力电子硬件另作一个需求冲击组。每只持股再与过去 40 个账户交易日中至少有 25 个有效共同观测、相关不低于 0.55 的直接邻居合为一组。组间可以重叠，压力计算每次取最重的一组，余仓按差额计算。没有把不同组敞口相加。每日用当日以前的数据重建组别。行业分类是静态研究代理，不能当作历史当时已知的完整供应链。

共同风险组包括单行业，按产品日目标倍数放大。举例来说，[SOXL 和 SOXS 发行人说明](https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs)给出每日正负三倍目标。此处只作单日压力近似，不外推多日回报。保守口径不给反向持仓抵扣，另列带方向的市场下跌。可参阅 [FINRA 集中风险说明](https://www.finra.org/investors/insights/concentration-risk)。

## 三、市场环境与预算

每个账户交易日开盘前，观察 SPY、02800.HK 和 SOXX 最后完成的本地交易日，拆合股调整后收盘低于 20 日线和 50 日线各记一票。共六票，样本不足 50 根的单个代理记一票。三个代理等权是研究假设，美股与半导体均有影响。原始持仓数量、行业与风险线继续独立校验。

| 市场档位 | 票数 | 日数 | 总仓上限 | 借款上限 | 净现金下限 | 单行业 | 共同组 |
|---|---|---:|---:|---:|---:|---:|---:|
| 常态 | 0–1 | {states[0]} | 130% | 30% | −30% | 30% | 35% |
| 谨慎 | 2–3 | {states[1]} | 90% | 0% | 10% | 22% | 25% |
| 防守 | 4–6 | {states[2]} | 70% | 0% | 30% | 15% | 18% |

净现金按净值减股票市值计算，仍需扣除现金预留才能决定能否下单。常态允许融资，不要求借满。先按资金上限和原保护规则处理，再释放弱势计划的预留，按风险组约束从弱到强减仓，同一标的先减交易仓。核心标签不能豁免杠杆与保护线。减仓依据在开盘前冻结，成交仍受跳空、休市和整手影响。仅限新单的对照仍执行原本 30% 的行业限制及新的全账户资金上限。

## 四、组合结果

已对齐 {r["audit"]["fills"]} 笔成交、{r["contracts"]} 组合约、{r["symbols"]} 个证券代码、{len(days)} 个账户交易日。核对原交易期末 {r["end_count"]} 个持仓。回放使用同一机会序列，可跳过买入、调整数量及提前退出。原交易重建与各组合有多项差异，单项贡献需看配对对照。

{comparison(r,["actual","gate","base","dynamic","finance","industry","theme","network","entry","nocore","short","long","group_tight","group_loose"])}

前轮双线的新增买入仍全额计入 4% 准入，持有期间对本金加预留超过 4% 或全部风险超过 8% 触发降仓。主组叠加三档现金、行业和共同组管理。单独调整行业的结果为 {pair("industry")}。前轮双线与单调资金的结果分别为 {pair("base")} 和 {pair("finance")}。在这个样本中，原先的持仓限制已使账户长期保有大量现金。

### 保留原有强势仓的个股退出规则

{comparison(r,["gate","g_fund","g_risk","gate_entry","gate_dyn","g0","g1","g2","g3","g4","guard6","guard8","guard10"])}

原仅准入组有 {m["gate"]["borrowed"]} 个融资日，融资最高 {m["gate"]["peak_debt"]:.2f}%。加入现金管理后，现金与新单组融资日降至 {m["gate_entry"]["borrowed"]}。首日是{STATES[r["states"][days[0]["day"]]]}。此后仓位偏低，档位切换的边际作用有限。追加的持仓压力 6%、8%、10% 各自用全额风险约束，均沿用 4% 买入准入。重建成本会显著影响首日卖出，不能从结果直接推断可承受的融资水平。

| 情景 | 至六月末 | 下半年至截止日 | 长飞贡献 | 美光贡献 | 其余净贡献 | 平均核心仓 |
|---|---:|---:|---:|---:|---:|---:|
{extra_text}

贡献以期初净值为分母，计入持仓市值变化与成交收支，单位为百分点。其余净贡献含融资、现金、汇率等。半年收益复合。主动处理行业和相关敞口时，现金与新单组转成主动纠偏组，额外产生 {m["gate_dyn"]["group_sales"]} 笔共同风险减仓。美光的收益贡献变化为 {m["gate_dyn"]["pair"][PAIR[1]]-m["gate_entry"]["pair"][PAIR[1]]:+.2f} 个百分点。核心仓在形成前也可能被账户规则清掉，应在计划阶段先模拟整手减仓后的结果。

## 五、组合压力测试

| 情景 | 全市场标的下跌 5%（带方向） | 全部不利 5% | 最大组不利 10% | 组内 10% 其余 3% | 联合冲击峰值日 |
|---|---:|---:|---:|---:|---|
{stress_text}

各列为日末重估的最坏单日损失占净值百分比，发生日可以不同。收益表中最差 5% 日平均压力取联合冲击损失最大的 {ceil(.05*len(days))} 个交易日平均。压力情景固定汇率、不假设止损保证成交，不与实际收益相加。它不同于按保护位估算的风险，也不同于历史最大回撤。图中最高压力损失对应全部不利 5%，减仓标记只统计有预算或共同风险标签的卖单，未包含单纯降杠杆或技术退出。

## 六、结果对个股与成本的敏感性

{comparison(r,["exclude","exclude_dyn","cost","cost_dyn","resize","resize_dyn","ge_ref","ge_fund","ge_entry","ge_all","gc_ref","gc_fund","gc_entry","gc_all"])}

仅准入加现金及新单限制的方案，剔除长飞与美光并让其余资金重排后为 {pair("ge_entry")}。双线主试验在单边成本额外增加 0.3% 时，对照为 {pair("cost")}，三档为 {pair("cost_dyn")}。因此优先做风险预览、冻结新增和降仓建议，保留人工确认。跟踪周线、基本面与交易仓保护的原始规则仍需另行验证。

**复算范围**　{len(m)} 个港美股同样本组合实验。以日末净值从期初到截止日的变化计算区间收益，最大回撤从此前最高日末净值计算。区间没有外部净出入金。上年末重置成本，缺失的交易计划与保护线采用结构和 ATR 近似。新增模拟单收取 15 个基点与固定费用，融资年化 6%，汇兑按 5 个基点。交易日线不能核对盘中全部先后顺序。额外窗口、成本及赢家剔除仍属样本内试验，候选池只有发生过成交的机会，尚未作跨年独立验证。
"""


def export(r,out,name):
    from web.stress_view import render
    dest = out.resolve(strict=True)
    if (dest.is_relative_to(ROOT) or not dest.is_dir() or not name
            or not all(c.isalnum() or c in "_-" for c in name)):
        raise ValueError("请选择仓库外私人目录和简单文件名")
    files = {"md":note(r,name),"html":render(r),"json":json.dumps(r,ensure_ascii=False,allow_nan=False)}
    if any((dest/f"{name}.{ext}").exists() for ext in files):
        raise FileExistsError("同名研究已存在")
    for ext,body in files.items():
        with (dest/f"{name}.{ext}").open("x",encoding="utf-8") as f:
            f.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--prior",type=Path,required=True)
    parser.add_argument("--out",type=Path)
    parser.add_argument("--name",default="20261225_Insight_组合压力测试")
    args = parser.parse_args()
    r = simulate(args.source,args.prior)
    if args.out:
        export(r,args.out,args.name)
    print(len(r["metrics"]),"组组合回放")
    print(comparison(r,["actual","base","dynamic","gate","gate_entry"]))


if __name__=="__main__":
    main()
