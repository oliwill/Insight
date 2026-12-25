"""组合压力回放。页面仅嵌入匿名情景、逐日比例、市场状态和减仓笔数。"""

from datetime import date
import json
from math import isfinite
import re
from secrets import token_urlsafe

from web.simulation import simulation_policy


_FIELDS = ("returns", "drawdowns", "shock", "group", "stock", "debt", "cash", "regime", "cuts")
_REGIMES = ("常态", "谨慎", "防守")


def _fields(data):
    dates = data["dates"]
    if (not isinstance(dates, list) or len(dates) < 2 or
            any(not isinstance(d, str) or date.fromisoformat(d).isoformat() != d
                or (i and d <= dates[i-1]) for i, d in enumerate(dates))):
        raise ValueError("回放日期必须严格递增")
    rows, keys = [], set()
    for item in data["series"]:
        key, name = item["key"], item["name"]
        if (not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,80}", key) or key in keys
                or not isinstance(name, str) or not name.strip() or len(name) > 160
                or re.search(r"[\\\x00-\x1f]|(?:^|[\s:~.])/|/\w+/", name)):
            raise ValueError("情景标识或名称无效")
        keys.add(key)
        row = dict(key=key, name=name)
        for field in _FIELDS:
            seq = item[field]
            if not isinstance(seq, list) or len(seq) != len(dates):
                raise ValueError("日期与情景长度不符")
            for i, v in enumerate(seq):
                if v is None and i == 0 and field not in ("returns", "drawdowns"):
                    continue
                if field == "regime":
                    if v not in _REGIMES:
                        raise ValueError("市场环境无效")
                elif (type(v) not in (int, float) or not isfinite(v)
                      or field == "cuts" and v % 1
                      or field in ("shock", "group", "stock", "debt", "cuts") and v < 0):
                    raise ValueError("情景数值无效")
            row[field] = seq
        rows.append(row)
    if not {"dynamic", "base", "gate", "actual"} <= keys:
        raise ValueError("缺少主情景或对照")
    return dict(dates=dates, series=rows)


def render(r):
    nonce = token_urlsafe(24)
    encoded = json.dumps(_fields(r), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (_PAGE.replace("@policy@", simulation_policy(nonce)).replace("@nonce@", nonce)
            .replace("@data@", encoded.replace("<", "\\u003c")))


_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="@policy@">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Insight · 组合压力测试</title>
<style nonce="@nonce@">
*{box-sizing:border-box}
body{--ink:#102f40;--quiet:#546976;--edge:#dbe3e7;--blue:#144faa;--green:#04705d;--rust:#a34521;
margin:0;color:var(--ink);background:#f5f7f7;font:14px/1.55 system-ui,"Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums}
main{max-width:1112px;margin:auto;padding:30px 24px}
header,.line,.controls,.keys,.slider,nav{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header,.line,.slider,nav{justify-content:space-between}
h1,h2,p{margin:0}
h1{font-size:clamp(25px,3vw,32px);letter-spacing:-.04em}
h2{font-size:18px;overflow-wrap:anywhere}
small,p,footer,label{font-size:13px;color:var(--quiet)}
.brand{font-weight:700;font-size:12px;letter-spacing:.13em;color:var(--green)}
header label{width:min(100%,380px);min-width:0}
select,button{font:inherit;color:var(--ink);background:white;border:1px solid #c8d6dc;border-radius:8px;
cursor:pointer;padding:7px 11px;min-height:40px}
select{display:block;width:100%;font-size:15px;margin-top:3px}
button:disabled{opacity:.4;cursor:default}
select:hover,button:enabled:hover{background:#eff5fd}
:focus-visible{outline:3px solid #3075ca;outline-offset:2px}
article{background:white;border:1px solid var(--edge);border-radius:14px;padding:18px 24px;margin-top:18px}
.metrics,.live{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
.metrics{margin:14px 0 8px}
.metrics strong{display:block;font-size:clamp(23px,3vw,30px)}
.metrics small,.live small{display:block}
.metrics em{font-style:normal;font-size:12px;color:var(--quiet)}
.blue,#income{color:var(--blue)}.green{color:var(--green)}.rust{color:var(--rust)}.grey{color:#586c83}
section{border-top:1px solid var(--edge);padding-top:17px;margin-top:18px}
nav{margin:12px 0}
.controls,.keys{gap:7px;font-size:13px}
.keys{gap:7px 14px}
.keys span{display:inline-flex;align-items:center;gap:6px}
.keys span:before{content:"";display:inline-block;border-radius:2px;width:11px;height:10px;background:currentColor}
time{font-size:16px;font-weight:650}
#regime{padding:3px 10px;border-radius:6px;font-weight:600}
.care-key{color:#a36a06}.normal{background:#d9eee8;color:#0b5846}.care{background:#fff1ca;color:#82570c}.guard{background:#fadfd8;color:#93351b}
.live{grid-template-columns:repeat(3,minmax(0,1fr));margin:10px 0}
.live b{display:block;font-size:16px}
.exposure{background:#f3f6f9;border-radius:10px;padding:12px 16px;grid-template-columns:repeat(6,minmax(0,1fr))}
.exposure b{font-size:18px}
svg{width:100%;display:block;overflow:visible;cursor:crosshair;touch-action:pan-y}
svg text{font:11px system-ui,"Microsoft YaHei",sans-serif;fill:var(--quiet)}
.slider{font-size:12px;color:var(--quiet)}
input{flex:1;min-width:0;accent-color:var(--blue);height:28px}
footer{padding:18px 0}
[hidden]{display:none!important}
@media(max-width:700px){
main{padding:17px 12px}
article{padding:14px 12px}
header label{width:100%}
h2{font-size:16px}
.metrics{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 4px}
.keys{gap:6px 11px;font-size:12px}
.controls button{padding:6px 8px}
.live{grid-template-columns:1fr;gap:5px}
.live span{display:flex;justify-content:space-between;align-items:center}
.live b{font-size:14px}
.exposure{grid-template-columns:repeat(3,minmax(0,1fr));padding:9px 10px;gap:10px}
.exposure span{display:block}
.exposure b{font-size:15px}
.exposure small{font-size:12px}
}
</style>
</head>
<body>
<main>
<header>
<div><div class="brand">INSIGHT　/　长桥港美股</div><h1>组合压力测试</h1><p id="period"></p></div>
<label>选择情景<select id="scenario"></select></label>
</header>
<article>
<div class="line"><h2 id="current-name"></h2><small>全区间 · 与上轮双线对比</small></div>
<div class="metrics">
<span><small>累计收益</small><strong id="income"></strong><em id="d-income"></em></span>
<span><small>最大回撤</small><strong id="drawdown"></strong><em id="d-drawdown"></em></span>
<span><small>最高压力损失</small><strong id="worst"></strong><em id="d-worst"></em></span>
<span><small>最大共同风险组敞口</small><strong id="largest"></strong><em id="d-largest"></em></span>
</div>
<section>
<div class="line"><h2>收益、回撤与同步下跌</h2>
<div class="keys"><span class="blue">所选情景</span><span class="green" id="legend-base">上轮双线</span>
<span class="grey" id="legend-gate">仅准入</span></div></div>
<nav aria-label="逐日回放">
<div class="controls"><button id="left" aria-label="前一交易日">←</button>
<time id="date"></time><button id="right" aria-label="后一交易日">→</button><span id="regime"></span></div>
<div class="controls"><button id="trough">最大回撤日</button><button id="peak">最大压力日</button>
<button id="next">下次减仓</button></div>
</nav>
<div class="live">
<span class="blue"><small>所选收益 / 回撤</small><b id="selected-pair"></b></span>
<span class="green"><small>上轮双线</small><b id="base-pair"></b></span>
<span class="grey"><small>仅准入</small><b id="gate-pair"></b></span>
</div>
<svg id="returns" role="img" aria-label="累计收益率曲线"></svg>
<svg id="drawdowns" role="img" aria-label="日末回撤曲线"></svg>
<svg id="pressure" role="img" aria-label="同步下跌压力损失曲线"></svg>
<div class="slider"><span id="start"></span><input id="index" type="range" min="0" aria-label="回放日期"><span id="end"></span></div>
<p>点击图表、拖动滑块或使用左右键查看同一交易日。压力损失按假设冲击估算，数值越高，组合越脆弱。</p>
</section>
<section>
<div class="line"><h2>共同敞口与资金安排</h2><div class="controls"><time id="detail-date"></time><small id="detail-regime"></small></div></div>
<div class="live exposure" aria-live="polite">
<span><small>压力损失</small><b id="shock"></b></span>
<span class="blue"><small>最大风险组</small><b id="group"></b></span>
<span class="grey"><small>股票市值</small><b id="stock"></b></span>
<span class="rust"><small>融资</small><b id="debt"></b></span>
<span class="green"><small>净现金</small><b id="cash"></b></span>
<span><small>额外减仓</small><b id="cuts"></b></span>
</div>
<div class="line">
<div class="keys"><span class="blue">最大风险组</span><span class="grey">股票市值</span>
<span class="rust">融资</span><span class="green">净现金</span></div>
<small id="sales"></small></div>
<svg id="exposure" role="img" aria-label="股票、共同风险组、融资和现金占比"></svg>
<svg id="states" role="img" aria-label="市场状态与额外减仓日"></svg>
<div class="keys"><span class="green">常态</span><span class="care-key">谨慎</span><span class="rust">防守</span>实心点为额外减仓日</div>
<p>敞口和压力损失均按净值计算。最大风险组只取当日敞口最高的一组，与股票市值可能重叠。净现金可为负。</p>
</section>
</article>
<footer>历史模拟仅供研究。冲击幅度、分组条件和交易成本见同名 Markdown 报告。</footer>
</main>
<script id="stress-data" type="application/json">@data@</script>
<script nonce="@nonce@">
'use strict';
const $ = id=>document.getElementById(id);
const {dates,series}=JSON.parse($('stress-data').textContent);
const byKey=new Map(series.map(s=>[s.key,s]));
const base=byKey.get('base'),gate=byKey.get('gate'),last=dates.length-1;
const select=$('scenario'),slider=$('index');
const show=(id,value)=>{$(id).textContent=value};
const format=(v,signed=false)=>v==null?'—':(v>0&&signed?'+':'')+v.toFixed(2);
const pct=(v,signed=false)=>v==null?'—':format(v,signed)+'%';
const max=seq=>Math.max(...seq.filter(Number.isFinite));
const colors=['#144faa','#04705d','#586c83','#a34521'];
const regimes=['常态','谨慎','防守'];
const bands=['#04705d','#cc8a12','#a34521'];
let current,pos=last,saleDays,markers=[];
for(const s of series)select.add(new Option(s.name,s.key));
select.value='dynamic';
slider.max=last;
show('period',dates[0]+' 至 '+dates[last]+'　·　'+last+' 个交易日');
show('start',dates[0].slice(5));show('end',dates[last].slice(5));
function pick(i){
  pos=Math.max(0,Math.min(i,last));
  slider.value=pos;
  slider.setAttribute('aria-valuetext',dates[pos]);
  $('left').disabled=pos===0;$('right').disabled=pos===last;
  show('date',dates[pos]);show('detail-date',dates[pos]);
  show('regime',current.regime[pos]??'—');show('detail-regime',current.regime[pos]??'—');
  $('regime').className=['normal','care','guard'][regimes.indexOf(current.regime[pos])]??'';
  for(const [id,s] of [['selected',current],['base',base],['gate',gate]]){
    show(id+'-pair',pct(s.returns[pos],true)+' / '+pct(s.drawdowns[pos]));
  }
  for(const k of ['shock','group','stock','debt','cash'])show(k,pct(current[k][pos]));
  show('cuts',current.cuts[pos]==null?'—':current.cuts[pos]+' 笔');
  for(const [node,x] of markers)node.setAttribute('transform','translate('+x(pos)+',0)');
}
function plot(id,title,h,lines){
  const svg=$(id),width=svg.clientWidth;
  if(!width)return;
  const left=47,right=width-10,top=24,bottom=h-21;
  svg.replaceChildren();
  svg.setAttribute('viewBox','0 0 '+width+' '+h);
  function draw(tag,attrs,txt){
    const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [k,v] of Object.entries(attrs))el.setAttribute(k,v);
    if(txt!=null)el.textContent=txt;
    svg.append(el);
    return el;
  }
  const step=(right-left)/last,x=i=>left+i*step;
  draw('text',{x:left,y:13},title);
  if(id==='states'){
    for(let i=0;i<=last;i++){
      const band=regimes.indexOf(current.regime[i]);
      const a=Math.max(left,x(i)-.5*step),b=Math.min(right,x(i)+.5*step);
      if(band>=0)draw('rect',{x:a,y:top,width:b-a+.2,height:11,fill:bands[band]});
      if(current.cuts[i]>0)draw('circle',{cx:x(i),cy:top-5,r:2.5,fill:'#102f40'});
    }
  }else{
    const values=lines.flatMap(([seq])=>seq.filter(Number.isFinite));
    const lo=Math.floor(Math.min(0,...values)),hi=Math.ceil(Math.max(0,...values))+(values.every(v=>v===0)?1:0);
    const y=v=>bottom-(v-lo)/(hi-lo)*(bottom-top);
    const ticks=[lo,hi];
    if(lo<0&&hi>0)ticks.push(0);
    else if(h>=140)ticks.push((lo+hi)/2);
    for(const v of ticks){
      draw('line',{x1:left,x2:right,y1:y(v),y2:y(v),stroke:v===0?'#b6c7cc':'#e1e9eb'});
      if(v!==0||lo===0||hi===0||Math.min(bottom-y(0),y(0)-top)>13)
        draw('text',{x:left-5,y:y(v)+4,'text-anchor':'end'},v+'%');
    }
    for(const [seq,color] of lines){
      const points=seq.flatMap((v,i)=>v==null?[]:[x(i)+','+y(v)]).join(' ');
      draw('polyline',{points,stroke:colors[color],fill:'none','stroke-width':color===0?2.2:1.6,'stroke-linejoin':'round'});
    }
  }
  const n=Math.min(last,width<400?3:width<640?5:8);
  for(let i=0;i<=n;i++){
    const j=Math.round(i*last/n);
    draw('text',{x:x(j),y:h-4,'text-anchor':i===0?'start':i===n?'end':'middle'},dates[j].slice(5));
  }
  markers.push([draw('line',{y1:top-5,y2:bottom,stroke:'#183046','stroke-dasharray':'3 2'}),x]);
  const point=e=>pick(Math.round((e.clientX-svg.getBoundingClientRect().left-left)/step));
  svg.onpointerdown=point;
  svg.onpointermove=e=>{if(e.pointerType==='mouse'||e.buttons)point(e)};
}
function redraw(){
  markers=[];
  const compare=key=>[[current,0],[base,1],[gate,2]].filter(([s,i])=>!i||s!==current)
    .map(([s,c])=>[s[key],c]).reverse();
  plot('returns','累计收益',142,compare('returns'));
  plot('drawdowns','日末回撤',106,compare('drawdowns'));
  plot('pressure','同步下跌压力损失',125,compare('shock'));
  plot('exposure','占净值比例',177,[[current.stock,2],[current.cash,1],[current.debt,3],[current.group,0]]);
  plot('states','市场状态',59,[]);
  pick(pos);
}
function switchTo(){
  current=byKey.get(select.value);
  show('current-name',current.name);
  saleDays=dates.flatMap((_,i)=>current.cuts[i]>0?[i]:[]);
  $('next').disabled=!saleDays.length;
  $('legend-gate').hidden=current===gate;$('legend-base').hidden=current===base;
  for(const [id,fn] of [['income',s=>s.returns[last]],['drawdown',s=>Math.min(...s.drawdowns)],
                        ['worst',s=>max(s.shock)],['largest',s=>max(s.group)]]){
    show(id,pct(fn(current),id==='income'));
    show('d-'+id,'较双线 '+format(fn(current)-fn(base),true)+' 个百分点');
  }
  show('sales','全期额外减仓 '+current.cuts.reduce((a,b)=>a+(b??0),0)+' 笔');
  redraw();
}
$('left').onclick=()=>pick(pos-1);$('right').onclick=()=>pick(pos+1);
$('trough').onclick=()=>pick(current.drawdowns.indexOf(Math.min(...current.drawdowns)));
$('peak').onclick=()=>pick(current.shock.indexOf(max(current.shock)));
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
