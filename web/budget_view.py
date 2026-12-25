"""动态风险预算的离线逐日对照页，仅嵌入收益、风险比例与减仓笔数。"""

from datetime import date
import json
from math import isfinite
from secrets import token_urlsafe

from web.simulation import simulation_policy


_FIELDS = ("returns", "drawdowns", "principal", "giveback", "reserved", "new", "cuts")


def _fields(data):
    days = data["dates"]
    if not isinstance(days, list) or len(days) < 2 or any(
        not isinstance(d, str) or date.fromisoformat(d).isoformat() != d
        or (i and days[i - 1] >= d) for i, d in enumerate(days)
    ):
        raise ValueError("回放日期必须严格递增")
    rows = []
    seen = set()
    for item in data["series"]:
        row = {k: item[k] for k in ("key", "name")}
        if any(not isinstance(s, str) or not s.strip() or len(s) > 200
               or "\\" in s or ":/" in s for s in row.values()) or row["key"] in seen:
            raise ValueError("情景标识或名称无效")
        seen.add(row["key"])
        for key in _FIELDS:
            values = item[key]
            if values is None and key in _FIELDS[2:]:
                values = [None] * len(days)
            if not isinstance(values, list) or len(values) != len(days):
                raise ValueError("情景数列与日期长度不符")
            for x in values:
                if x is None and key in _FIELDS[2:]:
                    continue
                if type(x) not in (float, int) or not isfinite(x) or (key == "cuts" and (x < 0 or x % 1)):
                    raise ValueError("情景数值无效")
            row[key] = values
        rows.append(row)
    if not {"dynamic", "gate", "force"} <= seen:
        raise ValueError("缺少动态、仅准入或超限纠偏情景")
    return dict(dates=days, series=rows)


def render(data):
    nonce = token_urlsafe(24)
    packed = json.dumps(_fields(data), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (_PAGE.replace("@policy@", simulation_policy(nonce)).replace("@nonce@", nonce)
            .replace("@data@", packed.replace("<", "\\u003c")))


_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="@policy@">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Insight · 账户风险预算回放</title>
<style nonce="@nonce@">
*{box-sizing:border-box}
body{margin:0;background:#f4f6f7;color:#183046;font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums;--ink:#183046;--muted:#536878;--blue:#1858af;--green:#077568;--rust:#a34922}
main{max-width:1120px;margin:auto;padding:36px 24px}
header,.line,nav,.tools,.keys,.range{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header,.line,.range{justify-content:space-between}
h1,h2,p{margin:0}
h1{font-size:clamp(24px,3vw,31px);letter-spacing:-.03em}
h2{font-size:17px}
small,p,footer,label{color:var(--muted);font-size:13px}
.brand{font-size:12px;color:var(--green);letter-spacing:.14em;font-weight:700}
header label{display:block;min-width:0;width:min(100%,370px)}
select,button{background:white;color:var(--ink);border:1px solid #c8d3da;border-radius:8px;
font:inherit;cursor:pointer;min-height:40px;padding:7px 11px}
select{width:100%;display:block;margin-top:4px;font-size:15px}
button:disabled{cursor:default;opacity:.5}
button:not(:disabled):hover,select:hover{background:#edf4fc}
:focus-visible{outline:3px solid #348de0;outline-offset:2px}
article{background:white;border:1px solid #dde4e9;border-radius:14px;margin-top:20px;padding:20px 24px}
.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:15px;margin:15px 0 4px}
.metrics strong{display:block;font-size:clamp(22px,3vw,30px);line-height:1.4}
#income{color:var(--blue)}
#current-name{font-weight:600;overflow-wrap:anywhere}
.divider{height:1px;background:#e2e8ec;margin:18px 0}
.keys,.tools{font-size:13px;gap:8px 15px}
.keys span{display:inline-flex;align-items:center;gap:6px}
.keys span:before{content:"";width:11px;height:11px;border-radius:3px;display:inline-block;background:currentColor}
.blue{color:var(--blue)}.green{color:var(--green)}.rust{color:var(--rust)}.grey{color:#637584}
.tools{gap:7px}nav{justify-content:space-between;margin:12px 0}
.tools button{padding:6px 10px}
time{font-weight:650;font-size:16px}
svg{display:block;width:100%;cursor:crosshair;touch-action:pan-y;overflow:visible}
svg text{fill:var(--muted);font-size:11px}
input{flex:1;min-width:40px;accent-color:var(--blue);height:26px}
.range{font-size:12px;color:var(--muted)}
.read{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;background:#f3f7fb;padding:14px 16px;
margin-top:10px;border-radius:10px}
.read b{display:block;font-size:18px}
.read small{display:block}
#daydata{background:transparent;padding:0;margin:0 0 12px;grid-template-columns:repeat(3,1fr)}
#daydata b{font-size:15px}
footer{padding:16px 4px}
[hidden]{display:none!important}
@media(max-width:700px){
main{padding:20px 12px}
article{padding:15px 12px}
.metrics{grid-template-columns:repeat(2,1fr);gap:10px}
.read{grid-template-columns:repeat(3,1fr);padding:13px 10px;gap:8px}
.read small{font-size:12px}.read b{font-size:16px}
#daydata{grid-template-columns:1fr}
#daydata span{display:flex;align-items:center;justify-content:space-between}
.keys{gap:6px 10px;font-size:12px}
.tools button{padding:6px 9px}nav{gap:8px}
header label{width:100%}
}
</style>
</head>
<body>
<main>
<header>
<div><div class="brand">INSIGHT　/　长桥港美股</div><h1>账户风险预算回放</h1><p id="period"></p></div>
<label>选择情景<select id="scenario"></select></label>
</header>
<article>
<div class="line"><h2 id="current-name"></h2><small>全区间统计</small></div>
<div class="metrics">
<span><small>累计收益</small><strong id="income"></strong></span>
<span><small>最大回撤</small><strong id="drawdown"></strong></span>
<span><small>总风险超过 4% 的天数</small><strong id="over"></strong></span>
<span><small>主动风控卖出笔数</small><strong id="sales"></strong></span>
</div>
<div class="divider"></div>
<div class="line"><h2>收益与回撤</h2>
<div class="keys"><span class="blue">所选情景</span><span class="green" id="legend-gate">仅准入</span>
<span class="grey" id="legend-force">超限纠偏</span></div></div>
<nav aria-label="选择回放日期">
<div class="tools"><button id="left" aria-label="前一交易日">←</button>
<time id="date"></time><button id="right" aria-label="后一交易日">→</button></div>
<div class="tools"><button id="trough">最大回撤日</button><button id="peak">最高风险日</button>
<button id="next">下个减仓日</button></div>
</nav>
<div class="read" id="daydata">
<span class="blue"><small>所选收益 / 回撤</small><b id="selected-pair"></b></span>
<span class="green"><small>仅准入</small><b id="gate-pair"></b></span>
<span class="grey"><small>超限纠偏</small><b id="force-pair"></b></span>
</div>
<svg id="returns" aria-label="累计收益率走势" role="img"></svg>
<svg id="drawdowns" aria-label="日末回撤走势" role="img"></svg>
<div class="range"><span id="start"></span><input type="range" min="0" id="index" aria-label="交易日">
<span id="end"></span></div>
<p>在任一图中移动指针或轻触选日，也可拖动滑块或用左右键逐日核对。</p>
<div class="divider"></div>
<div class="line"><h2>日末风险拆分</h2><small id="detail-date"></small></div>
<div id="risk">
<div class="read" aria-live="polite">
<span><small>总风险</small><b id="total"></b></span>
<span class="blue"><small>本金风险</small><b id="principal"></b></span>
<span class="green"><small>浮盈回吐</small><b id="giveback"></b></span>
<span class="grey"><small>待买预留</small><b id="reserved"></b></span>
<span><small>当日新增</small><b id="new"></b></span>
<span class="rust"><small>主动减仓</small><b id="cuts"></b></span>
</div>
<p>本金风险、浮盈回吐与待买预留相加为总风险。当天买入的风险单独列示，避免重复计算。</p>
<svg id="stack" aria-label="日末风险构成和主动减仓日" role="img"></svg>
<div class="keys"><span class="blue">本金风险</span><span class="green">浮盈回吐</span>
<span class="grey">待买预留</span><span class="rust">主动减仓日</span></div>
<p>风险以账户净值为基准。虚线标出 4% 参考值，各情景的主动减仓条件可能不同。</p>
</div>
<p id="empty" hidden>该情景没有可复核的风险分项，缺失值未计为零。</p>
</article>
<footer>历史模拟仅用于研究。各情景的具体触发规则、成本假设及数据限制见同名 Markdown 报告。</footer>
</main>
<script id="budget-data" type="application/json">@data@</script>
<script nonce="@nonce@">
'use strict';
const $ = id => document.getElementById(id);
const {dates,series} = JSON.parse($('budget-data').textContent);
const byKey = new Map(series.map(s => [s.key,s]));
const gate=byKey.get('gate'), force=byKey.get('force'), last=dates.length-1;
const pct = (x,signed=false) => x==null ? '—' : (signed&&x>0?'+':'')+x.toFixed(2)+'%';
const show = (id,value) => { $(id).textContent=value; };
const parts = ['principal','giveback','reserved'];
const sum = a => a.reduce((x,y)=>x+y,0);
const colors = ['#1858af','#077568','#637584'];
const select=$('scenario'), slider=$('index');
let current, totals, saleDays, pos=last, markers=[];
for(const item of series) select.add(new Option(item.name,item.key));
select.value='dynamic';
slider.max=last;
show('period',dates[0]+' 至 '+dates[last]+'　·　'+last+' 个交易日');
show('start',dates[0].slice(5)); show('end',dates[last].slice(5));

function pick(day) {
  pos=Math.min(last,Math.max(0,day));
  slider.value=pos;
  slider.setAttribute('aria-valuetext',dates[pos]);
  $('left').disabled=pos===0; $('right').disabled=pos===last;
  show('date',dates[pos]); show('detail-date',dates[pos]);
  for(const [id,item] of [['selected',current],['gate',gate],['force',force]]){
    show(id+'-pair',pct(item.returns[pos],true)+' / '+pct(item.drawdowns[pos]));
  }
  for(const key of [...parts,'new']) show(key,pct(current[key][pos]));
  show('total',pct(totals[pos]));
  show('cuts',current.cuts[pos]==null?'—':current.cuts[pos]+' 笔');
  for(const {node,x} of markers) node.setAttribute('transform','translate('+x(pos)+',0)');
}

function plot(key){
  const svg=$(key), width=svg.clientWidth, stack=key==='stack';
  if(!width || (stack&&$('risk').hidden)) return;
  svg.replaceChildren();
  const h=key==='drawdowns'?105:stack?188:150, left=44, right=width-9, top=23, bottom=h-22;
  svg.setAttribute('viewBox','0 0 '+width+' '+h);
  function draw(tag,attrs,txt){
    const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const k in attrs) el.setAttribute(k,attrs[k]);
    if(txt!=null) el.textContent=txt;
    svg.append(el);
    return el;
  }
  const sets = [[current,colors[0]],[gate,colors[1]],[force,colors[2]]]
    .filter(([s],i)=>!i||s!==current).reverse();
  const values=stack ? totals.filter(Number.isFinite) : sets.flatMap(([s])=>s[key]);
  let lo=Math.floor(Math.min(0,...values)), hi=Math.ceil(Math.max(stack?4:0,...values));
  if(hi===lo) hi++;
  const x=i=>left+(right-left)*i/last;
  const y=v=>bottom-(v-lo)/(hi-lo)*(bottom-top);
  const axis=(v,label=true)=>{
    draw('line',{x1:left,x2:right,y1:y(v),y2:y(v),stroke:v===0?'#b4c2cd':'#e3e9ee'});
    if(label) draw('text',{x:left-6,y:y(v)+4,'text-anchor':'end'},v+'%');
  };
  draw('text',{x:left,y:13},{returns:'累计收益',drawdowns:'回撤',stack:'占净值比例'}[key]);
  axis(lo); axis(hi);
  if(lo<0&&hi>0) axis(0,Math.min(y(0)-top,bottom-y(0))>13);
  else if(h>110) axis((lo+hi)/2);
  const n=width<530?4:8;
  for(let i=0;i<=Math.min(n,last);i++){
    const t=Math.round(i*last/Math.min(n,last));
    draw('text',{x:x(t),y:h-4,'text-anchor':!t?'start':t===last?'end':'middle'},dates[t].slice(5));
  }
  if(stack){
    // 同一笔新增风险在收盘时已纳入持仓，不叠加到风险柱。
    const step=(right-left)/last;
    for(let i=0;i<=last;i++){
      if(totals[i]!==null){
        let a=0;
        for(let j=0;j<parts.length;j++){
          const b=a+current[parts[j]][i];
          if(b>a) draw('rect',{x:x(i)-step*.48,y:y(b),width:step*.96,height:y(a)-y(b),
                              fill:colors[j],opacity:.8});
          a=b;
        }
      }
      if(current.cuts[i]>0) draw('circle',{cx:x(i),cy:bottom+4,r:2.3,fill:'#a34922'});
    }
    draw('line',{x1:left,x2:right,y1:y(4),y2:y(4),stroke:'#a34922','stroke-width':1.6,'stroke-dasharray':'5 3'});
  }else{
    for(const [s,color] of sets){
      draw('polyline',{points:s[key].map((v,i)=>x(i)+','+y(v)).join(' '),
          stroke:color,fill:'none','stroke-width':s===current?2.2:1.5,'stroke-linejoin':'round'});
    }
  }
  markers.push({node:draw('line',{y1:top-4,y2:bottom,stroke:'#15273d','stroke-dasharray':'3 2'}),x});
  const point=e=>pick(Math.round(last*(e.clientX-svg.getBoundingClientRect().left-left)/(right-left)));
  svg.onpointerdown=point;
  svg.onpointermove=e=>{if(e.pointerType==='mouse'||e.buttons)point(e);};
}

function redraw(){
  markers=[];
  for(const key of ['returns','drawdowns','stack']) plot(key);
  pick(pos);
}
function switchTo(){
  current=byKey.get(select.value);
  totals=dates.map((_,i)=>parts.some(k=>current[k][i]==null)?null:sum(parts.map(k=>current[k][i])));
  saleDays=dates.map((_,i)=>i).filter(i=>current.cuts[i]>0);
  const available=totals.slice(1).some(Number.isFinite);
  $('risk').hidden=!available; $('empty').hidden=available;
  $('peak').disabled=!available; $('next').disabled=!saleDays.length;
  $('legend-gate').hidden=current===gate;
  $('legend-force').hidden=current===force;
  show('current-name',current.name);
  show('income',pct(current.returns[last],true));
  show('drawdown',pct(Math.min(...current.drawdowns)));
  show('over',totals.slice(1).every(Number.isFinite)?totals.slice(1).filter(x=>x>4+1e-8).length:'—');
  show('sales',current.cuts.slice(1).every(Number.isFinite)?sum(current.cuts.slice(1)):'—');
  redraw();
}
$('left').onclick=()=>pick(pos-1);
$('right').onclick=()=>pick(pos+1);
$('trough').onclick=()=>pick(current.drawdowns.indexOf(Math.min(...current.drawdowns)));
$('peak').onclick=()=>pick(totals.indexOf(Math.max(...totals.filter(Number.isFinite))));
$('next').onclick=()=>pick(saleDays.find(i=>i>pos)??saleDays[0]);
slider.oninput=()=>pick(+slider.value);
select.onchange=switchTo;
document.addEventListener('keydown',e=>{
  if(e.target===slider||e.target===select||e.altKey||e.metaKey||e.ctrlKey)return;
  if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
    e.preventDefault();pick(pos+(e.key==='ArrowLeft'?-1:1));
  }
});
window.addEventListener('resize',redraw);
switchTo();
</script>
</body>
</html>
"""
