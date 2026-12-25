'use strict';
const $ = id => document.getElementById(id);
const demo = document.body.dataset.demo === 'yes';
const esc = v => String(v ?? '').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const num = n => Number(n).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct = (n,total) => +total ? (100*n/total).toFixed(1)+'%' : '—';
const dateText = d => new Date(d).toLocaleString('zh-CN',{hour12:false});
const option = (v,t) => '<option value="'+esc(v)+'">'+esc(t)+'</option>';
const statusMap = {failed:'同步失败，旧快照仅供试算',stale:'快照过期，更新后才能确认预留',missing:'尚未导入快照'};
let account='longbridge', data, tab='positions', draft=null, timer, sequence=0;
let lastTrial=null;
window.insightFundsContext=()=>({account,revision:data?.[account]?.revision??0,trial:lastTrial});
const state = () => data[account];
const snap = () => state().snapshot;
const cash = n => ({CNY:'¥',USD:'$',HKD:'HK$'}[snap().currency])+num(n);
const symbol = () => {
  let s=$('symbol').value.trim().toUpperCase();
  if(/^\d{1,5}(\.HK)?$/.test(s))return s.split('.')[0].padStart(5,'0')+'.HK';
  if(/^\d{6}$/.test(s))return (s.startsWith('6')?'SH':'SZ')+s;
  if(/^\d{6}\.(SH|SZ)$/.test(s))return s.slice(-2)+s.slice(0,6);
  return /^[A-Z]+$/.test(s)?s+'.US':s;
};
function notice(msg){
  $('toast').textContent=msg;$('toast').hidden=false;
  clearTimeout(timer);timer=setTimeout(()=>$('toast').hidden=true,3600);
}
function error(msg,id='error'){
  $(id).textContent=msg;$(id).hidden=!msg;
  if(msg)$(id).scrollIntoView({block:'nearest'});
}
async function api(path,body){
  const r=await fetch('/funds'+(demo?'/demo':'')+path,{cache:'no-store',headers:{'Content-Type':'application/json','X-Insight':'funds'},
    ...(body?{method:'POST',body:JSON.stringify(body)}:{})});
  if(r.redirected || r.status===401)throw Error('登录已过期，请先重新登录');
  if(!r.headers.get('content-type')?.includes('application/json'))throw Error('暂时无法读取服务响应');
  const v=await r.json();
  if(!r.ok)throw Error(typeof v.detail==='string'?v.detail:'请求失败，请检查各项输入');
  return v;
}
function ask(title,msg){
  $('ask-title').textContent=title;$('ask-body').textContent=msg;
  $('ask').returnValue='';$('ask').showModal();
  return new Promise(resolve=>$('ask').addEventListener('close',()=>resolve($('ask').returnValue==='ok'),{once:true}));
}
async function load(reset=true){
  data=await api('/state');render(reset);
}
function overview(){
  const lb=data.longbridge.snapshot,cn=data.ashare.snapshot;
  $('overview').hidden=demo||!lb||!cn;
  if($('overview').hidden)return;
  const c=$('base').value,r=lb.fx[c];
  const valid=!!(r&&lb.fx.CNY);
  $('aggregate').textContent=valid?c+' '+num((+lb.net_assets+cn.net_assets*lb.fx.CNY)/r):
    lb.currency+' '+num(lb.net_assets)+' + CNY '+num(cn.net_assets);
  const note=valid?'汇率取自长桥快照。':'缺少相应汇率，保留原币。';
  $('fxnotes').textContent=note+'长桥 '+dateText(lb.as_of)+'，A 股 '+dateText(cn.as_of)+'。仅汇总展示，各账户独立核算。'+
    (Object.values(data).some(a=>a.status!=='ready')?'存在过期或同步失败的快照。':'');
}
$('base').onchange=overview;
function render(reset=true){
  error('');
  overview();
  document.querySelectorAll('[data-account]').forEach(b=>{
    b.classList.toggle('active',b.dataset.account===account);
    b.setAttribute('aria-pressed',String(b.dataset.account===account));
  });
  const a=state(),s=snap();
  $('work').hidden=!s;
  $('version').textContent=s?s.source+' · '+dateText(s.as_of)+' · '+s.currency+' · v'+a.revision:'';
  if(!s){
    $('summary').innerHTML='<h2>'+statusMap[a.status]+'</h2><p class="muted">按券商资产页核对现金、冻结和持仓后，即可试算每一笔计划。你也可以先用示例体验资金调配。</p><p class="muted"><a href="/funds/demo">查看示例 →</a></p>';
    return;
  }
  const stats=[['净资产',s.net_assets],['股票市值',s.market_value],['计划预留',a.reserved],['可自由安排',a.free]];
  const slices=[['股票市值',s.market_value],['计划预留',a.reserved],['可自由安排',Math.max(0,a.free)],['已冻结',s.frozen_cash]];
  const total=slices.reduce((sum,i)=>sum+Number(i[1]),0);
  let html='<div class="stats">'+stats.map(([t,v])=>'<div><span>'+t+'</span><b class="'+(v<0?'warn':'')+'">'+cash(v)+'</b></div>').join('')+'</div>';
  html+='<div class="bar" aria-label="持仓和资金分布">'+slices.map(([t,v],i)=>{
    const ratio=+total?v/total:0;
    return '<span class="c'+i+'" style="width:'+100*ratio+'%" title="'+t+'">'+(ratio>.1?pct(v,total):'')+'</span>';
  }).join('')+'</div><div class="legend">'+slices.map(([t,v],i)=>i===3&&!+v?'':'<span><i class="c'+i+'"></i>'+t+' '+cash(v)+' ('+pct(v,total)+')</span>').join('')+'</div>';
  html+='<p class="muted">可用现金 '+cash(s.available_cash)+'　已冻结 '+cash(s.frozen_cash)+'　总仓位 '+pct(s.market_value,s.net_assets)+' / '+(account==='ashare'?'100%':'130%　融资 '+cash(s.financing)+' · '+pct(s.financing,s.net_assets)+' / 30%')+'　'+esc(s.currency)+' · '+esc(dateText(s.as_of))+'</p>';
  let notes=[];
  if(a.status!=='ready')notes.push(statusMap[a.status]);
  if(!+s.net_assets)notes.push('净资产为零，暂不能新增预留');
  if(Math.abs(+s.other_net_assets)>.01)notes.push('其他净资产或待核对差额 '+cash(s.other_net_assets)+'，未计入可用现金');
  if(+a.limits.excess>0)notes.push('当前超限，至少需调整 '+cash(a.limits.excess)+'（假设净回款优先还款）');
  else if(+a.committed.excess>0)notes.push('预留与冻结资金全部买入将超限 '+cash(a.committed.excess));
  if(a.free<0)notes.push('现有预留缺口 '+cash(-a.free));
  if(a.plans.some(p=>p.review))notes.push('持仓、委托或汇率已变，请复核资金预留');
  if(a.plans.some(p=>p.gap>0))notes.push('有计划尚未留足资金，请查看资金预留');
  $('summary').innerHTML=html+notes.map(t=>'<p class="warning">'+esc(t)+'</p>').join('');
  renderTable();
  if(reset)resetPlan();
}
function table(head,rows,empty){
  return rows.length?'<table><thead><tr>'+head.map(t=>'<th>'+t+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('')+'</tbody></table>':'<p class="muted pad">'+empty+'</p>';
}
function renderTable(){
  const s=snap(),a=state();
  document.querySelectorAll('[data-tab]').forEach(b=>{b.classList.toggle('active',b.dataset.tab===tab);b.setAttribute('aria-pressed',String(b.dataset.tab===tab));});
  let html;
  if(tab==='positions')html=table(['股票','市值','占净资产','数量'],s.positions.map(p=>[
    '<button class="ticker" data-fill="'+esc(p.symbol)+'"><b>'+esc((p.symbol.endsWith('.US')?p.symbol:p.name)[0])+'</b><span>'+esc(p.symbol.replace(/\.US$/,''))+'<small>'+esc(p.name)+'</small></span></button>',
    cash(p.market_value),pct(p.market_value,s.net_assets)+'<meter min="0" max="100" value="'+(+s.net_assets?100*p.market_value/s.net_assets:0)+'"></meter>',
    Number(p.quantity).toLocaleString('zh-CN',{maximumFractionDigits:8})]),'券商快照确认空仓');
  if(tab==='plans')html=table(['计划','目标 / 已预留','尚缺','操作'],a.plans.map(p=>[
    esc(p.symbol)+(p.review?'<br><small class="warn">待复核</small>':''),cash(p.target)+'<br>'+cash(p.reserved),
    '<span class="'+(p.gap>0?'warn':'good')+'">'+cash(p.gap)+'</span>',
    '<button class="link" data-edit="'+esc(p.symbol)+'">复核</button>'+(demo?'':'　<button data-release="'+esc(p.symbol)+'">释放</button>')]),'确认计划后，在这里查看预留和剩余缺口。');
  if(tab==='orders')html=table(['委托编号','股票','冻结'],s.orders.map(o=>[esc(o.id),esc(o.symbol),cash(o.frozen)]),'没有关联的未完成委托。总冻结金额以资产页为准。');
  if(tab==='events'){
    html=(a.events||[]).map(e=>'<div class="event">'+esc(e.event)+'<small>'+dateText(e.created_at)+' · v'+e.revision+'</small></div>').join('')||'<p class="pad muted">没有变更记录</p>';
    if(s.fills?.length)html+=table(['成交','股数','成交价（本位币）'],s.fills.map(x=>[esc(x.symbol)+' · '+(x.side==='Buy'?'买入':'卖出'),esc(x.quantity),cash(x.price)]));
    if(s.order_reports?.length)html+=table(['委托','已成交','委托股数'],s.order_reports.map(x=>[esc(x.symbol)+' · '+(x.side==='Buy'?'买入':'卖出'),esc(x.executed_quantity),esc(x.quantity)]));
    if(s.cash_flows?.length)html+=table(['资金流水','时间','金额'],s.cash_flows.map(x=>[esc(x.name),esc(dateText(x.as_of)),cash(x.balance)]));
  }
  $('table').innerHTML=html;
}
function invalidate(){
  sequence++;draft=null;lastTrial=null;$('result').innerHTML='';$('confirm').hidden=true;
}
function unit(){return account==='ashare'?'CNY':symbol().endsWith('.HK')?'HKD':'USD'}
function rebuildLabels(){
  const isSum=$('relation').value==='amount';
  $('legs').hidden=$('add').hidden=$('controls').hidden=isSum;$('sumrow').hidden=!isSum;
  $('amount').required=isSum;$('amount').disabled=!isSum;
  [...$('legs').children].forEach((row,i)=>{
    row.querySelector('b').textContent=$('relation').value==='exclusive'?'备选 '+(i+1):i===0&&!snap().positions.some(p=>p.symbol===symbol())?'建仓':'加仓';
    row.querySelector('span').textContent=unit();
    row.querySelectorAll('input').forEach(el=>el.disabled=isSum);
    row.querySelector('button').hidden=$('legs').children.length===1;
  });
  $('profits').hidden=$('mode').value!=='profit';
  $('add').disabled=$('legs').children.length>=20;
}
function addLeg(leg={}){
  const el=document.createElement('div');el.className='leg';
  el.innerHTML='<b></b><label>价格 (<span></span>)<input type="number" min="0.00000001" step="any" inputmode="decimal" required></label><label>数量 (股)<input type="number" min="1" step="1" inputmode="numeric" required></label><button type="button" aria-label="删除这一笔">×</button>';
  const inputs=el.querySelectorAll('input');inputs[0].value=leg.price??'';inputs[1].value=leg.qty??'';
  el.querySelector('button').onclick=()=>{el.remove();invalidate();rebuildLabels()};
  $('legs').append(el);rebuildLabels();
}
function linkOrders(ids=[]){
  $('links').innerHTML=snap().orders.filter(o=>o.symbol===symbol()&&+o.frozen>0).map(o=>
    '<label class="check"><input type="checkbox" value="'+esc(o.id)+'" '+(ids.includes(o.id)?'checked':'')+'>本计划已含挂单 '+esc(o.id)+' · '+cash(o.frozen)+'</label>').join('');
}
function resetPlan(plan=null,code=''){
  invalidate();
  const form=$('trial');form.reset();form.querySelectorAll('details').forEach(e=>e.open=false);
  const s=snap(),a=state();
  $('from').innerHTML=option('','不调整')+a.plans.filter(p=>!p.review&&+p.unfilled>0).map(p=>option(p.symbol,p.symbol+' · '+cash(p.unfilled))).join('');
  $('sell').innerHTML=option('','不减持')+s.positions.map(p=>option(p.symbol,p.symbol)).join('');
  $('base-label').textContent='以下金额均使用账户本位币 '+s.currency;
  $('loanrow').hidden=account==='ashare';
  $('legs').replaceChildren();
  const example=demo&&!plan&&!code;
  $('symbol').placeholder=account==='ashare'?'如 600036':'如 AAPL / 00700.HK';
  $('symbol').value=plan?.symbol||code||(example?(account==='ashare'?'600519':'AMD'):'');
  $('relation').value=plan&&!plan.batches.length?'amount':plan?.relation||'cumulative';
  $('amount').value=plan?.amount||'';$('fees').value=plan?.fees||'';
  const legs=plan?.batches?.length?plan.batches:example?[{price:100,qty:60},{price:105,qty:20}]:[{}];
  legs.forEach(addLeg);
  if(plan?.risk){
    const r=plan.risk;$('use-risk').checked=true;$('controls').open=true;
    $('stop').value=r.stop;$('budget').value=r.budget;$('cost').value=r.held_cost||'';
    $('mode').value=r.mode;$('lot').value=r.lot;$('peak').value=r.peak_profit||'';
    $('protection').value=r.protection?Math.round(r.protection*100):'';
  }
  linkOrders(plan?.order_ids);rebuildLabels();
  if(example)preview();
}
function collect(){
  const a=state(),s=snap();
  const raw={symbol:symbol(),revision:a.revision,fees:$('fees').value||0,
    from_symbol:$('from').value,transfer:$('transfer').value||0,sale_symbol:$('sell').value,
    sale:$('sale').value||0,borrow:$('borrow').value||0,
    order_ids:[...$('links').querySelectorAll('input:checked')].map(el=>el.value)};
  if($('relation').value==='amount')return {...raw,relation:'cumulative',amount:$('amount').value};
  raw.relation=$('relation').value;
  raw.batches=[...$('legs').children].map(el=>{
    const [price,qty]=el.querySelectorAll('input');return {price:price.value,qty:qty.value};
  });
  if($('use-risk').checked){
    const held=s.positions.find(p=>p.symbol===raw.symbol);
    raw.risk={stop:$('stop').value,budget:$('budget').value,lot:$('lot').value,mode:$('mode').value,held_qty:held?.quantity||0,held_cost:$('cost').value||null};
    if(raw.risk.mode==='profit'){raw.risk.peak_profit=$('peak').value;raw.risk.protection=Number($('protection').value)/100;}
  }
  return raw;
}
async function preview(){
  invalidate();const request=sequence,raw=collect();
  try{
    const out=await api('/'+account+(demo?'/preview':'/plans/preview'),raw);
    if(request!==sequence)return;
    lastTrial=raw;
    const risk=out.risk;
    let html='<div class="row"><span>计划总额</span><strong>'+cash(out.plan.target)+'</strong></div>'+
      '<div class="row"><span>本次可安排（含原预留）</span><span>'+cash(out.available)+'</span></div>';
    if(+out.overlap)html+='<div class="row">已含冻结款<span>'+cash(out.overlap)+'</span></div>';
    if(+out.transfer){
      const p=state().plans.find(p=>p.symbol===raw.from_symbol);
      html+='<div class="row">'+esc(p.symbol)+' 调整后预留<span>'+cash(+p.reserved-out.transfer)+'</span></div>';
    }
    if(risk)html+='<p class="muted">按止损退出，计划亏损 '+num(risk.planned_loss_with_fees)+' '+unit()+'。自定风险下各批最多保留 '+risk.batches.map(b=>b.allowed_qty).join('、')+' 股。</p>';
    if(risk?.protected_profit!=null)html+='<p class="muted">本轮利润基准 '+num(risk.peak_profit)+'，保护金额 '+num(risk.protected_profit)+' '+unit()+'。</p>';
    html+='<p class="muted">全部执行后总仓位 '+pct(out.after.stock_value,snap().net_assets)+' · 融资 '+pct(out.after.debt,snap().net_assets)+'</p>';
    html+='<div class="message '+(+out.gap?'warn':'good')+'">'+(+out.gap?'资金缺口':'资金缺口已覆盖')+'<strong>'+cash(out.gap)+'</strong></div>';
    const notes=out.blocked.filter(t=>t!=='仍有未落实的资金来源');
    html+=notes.map(t=>'<p class="warning">'+esc(t)+'</p>').join('');
    if(state().plans.some(p=>p.symbol===raw.symbol))html+='<p class="muted">此试算替换同一标的的原预留。请填写尚未执行的所有批次。</p>';
    $('result').innerHTML=html;
    if(out.can_confirm&&!demo){draft={raw,out};$('confirm').hidden=false;}
  }catch(e){if(request===sequence)$('result').innerHTML='<p class="warning">'+esc(e.message)+'</p>'}
}

async function commit(){
  if(!draft)return;
  const {raw,out}=draft;
  const detail='将 '+out.plan.symbol+' 的预留设为 '+cash(out.plan.target)+'。'+
    (+raw.transfer?'从 '+raw.from_symbol+' 调出 '+cash(raw.transfer)+'，该计划会出现相应缺口。':'')+'这只更新 Insight 的计划。';
  if(!(await ask('确认资金安排',detail)))return;
  try{
    await api('/'+account+'/plans/confirm',raw);
    tab='plans';await load();notice('已更新预留');
  }catch(e){invalidate();error(e.message);await refreshIfChanged();}
}
async function refreshIfChanged(){
  try{
    const next=await api('/state');
    if(next[account].revision!==state().revision){
      data=next;render();notice('账户已更新，请重新核对后试算');
    }
  }catch(e){error(e.message)}
}
async function release(code){
  if(!await ask('释放 '+code+' 的计划预留？','只释放未冻结部分。券商委托和冻结资金保持原状。'))return;
  try{await api('/'+account+'/plans/release',{revision:state().revision,symbol:code});await load();notice('已释放计划预留')}
  catch(e){error(e.message);await refreshIfChanged();}
}
$('accounts').onclick=e=>{
  const key=e.target.dataset.account;
  if(!key||!data||key===account)return;
  invalidate();account=key;tab='positions';render();
};
$('tabs').onclick=e=>{if(e.target.dataset.tab){tab=e.target.dataset.tab;renderTable()}};
$('table').onclick=e=>{
  const btn=e.target.closest('button');if(!btn)return;
  if(btn.dataset.release){release(btn.dataset.release);return}
  const code=btn.dataset.edit||btn.dataset.fill;
  resetPlan(state().plans.find(p=>p.symbol===code),code);
  $('symbol').focus();
};
$('trial').oninput=e=>{
  invalidate();
  if(e.target.id==='symbol')linkOrders();
  rebuildLabels();
};
$('add').onclick=()=>{invalidate();addLeg();$('legs').lastChild.querySelector('input').focus()};
$('trial').onsubmit=e=>{e.preventDefault();preview()};
$('confirm').onclick=commit;

function localDate(iso){
  const d=new Date(iso);return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,19);
}
function fillForm(row){
  if(row.account!==account)throw Error('文件账户与当前选择不一致');
  $('currency').value=row.currency;
  $('stamp').value=localDate(row.as_of);
  for(const [id,key] of Object.entries({nav:'net_assets',mv:'market_value',cash:'available_cash',frozen:'frozen_cash',debt:'financing'})){
    $(id).value=row[key]??'';
  }
  $('positions').value=row.positions.map(p=>[p.symbol,p.name||p.symbol,p.quantity,p.market_value].join(',')).join('\n');
  $('orders').value=row.orders.map(o=>[o.id,o.symbol,o.frozen].join(',')).join('\n');
  const fx=row.fx||{};
  const split=row.cash||Object.fromEntries(Object.entries(row.cash_by_currency||{}).map(([c,v])=>[c,v.available_cash]));
  $('exchange').value=Object.keys(fx).length<2?'':Object.entries(fx).map(([c,r])=>[c,r,split[c]??(c===row.currency&&!Object.keys(split).length?row.available_cash:0)].join(',')).join('\n');
  $('fxbox').open=!!$('exchange').value;
  $('reviewed').checked=false;
}
function edit(){
  $('snapshot').reset();error('','snap-error');
  const cn=account==='ashare';
  $('snap-title').textContent=(cn?'A 股':'长桥港美股')+' · 更新快照';
  $('currency').disabled=cn||!!snap();$('currency').value=cn?'CNY':'USD';
  $('debt').disabled=cn;$('debt').value=cn?'0':'';
  $('fxbox').hidden=cn;
  if(snap())fillForm(snap());
  else $('stamp').value=localDate(Date.now());
  $('edit').showModal();
}
function lines(id,count){
  return $(id).value.split(/\r?\n/).filter(v=>v.trim()).map(line=>{
    const fields=line.split(/[,，\t]/).map(v=>v.trim());
    if(fields.length!==count||fields.some(x=>!x))throw Error('请核对明细，每行需要 '+count+' 项');
    return fields;
  });
}
async function saveSnapshot(e){
  e.preventDefault();
  try{
    const s={account,currency:$('currency').value,as_of:new Date($('stamp').value).toISOString(),
      net_assets:$('nav').value,market_value:$('mv').value,financing:$('debt').value,
      available_cash:$('cash').value,frozen_cash:$('frozen').value,
      positions:lines('positions',4).map(([symbol,name,quantity,market_value])=>({symbol,name,quantity,market_value})),
      orders:lines('orders',3).map(([id,symbol,frozen])=>({id,symbol,frozen})),fx:{},cash_by_currency:{}};
    if(account==='longbridge')for(const [c,r,a] of lines('exchange',3)){
      const k=c.toUpperCase();if(k in s.fx)throw Error('币种重复');
      s.fx[k]=r;s.cash_by_currency[k]={available_cash:a};
    }
    await api('/'+account+'/snapshot',{revision:state().revision,snapshot:s});
    $('edit').close();await load();notice('快照已核对');
  }catch(e){error(e.message,$('edit').open?'snap-error':'error')}
}
async function readFile(el){
  const file=el.files[0];el.value='';
  if(!file||file.size>4000000)throw Error('请选择小于 4 MB 的 JSON 文件');
  try{return JSON.parse(await file.text())}catch{throw Error('无法识别 JSON 格式')}
}
async function replay(){
  $('report').textContent='正在核对历史账户…';
  try{
    const raw=await readFile($('history'));
    const r=await api('/history/replay',raw);
    const stage={caps:'账户上限',sizing:'调整股数',rotation:'组合调配'};
    const rows=[['实际回放',num(r.actual.summary.net_profit),'—']];
    for(const s of r.scenarios)rows.push([stage[s.stage]+' '+esc(s.candidate_id),num(s.summary.net_profit),s.holdout?num(s.holdout.net_profit):'—']);
    const gaps=r.coverage.gaps||[];
    const summary=(r.origin==='synthetic'?'合成示例':'导入记录')+' · '+r.account_type+' · '+r.currency+' · '+(r.coverage.complete?'对账通过':'待对账')+' · 未启用参数';
    $('report').innerHTML='<strong>'+esc(summary)+'</strong>'+table(['方案','净收益金额','验证期净收益'],rows,'')+
      (gaps.length?'<p class="warning">'+esc(JSON.stringify(gaps.slice(0,5)))+'</p>':'')+
      '<button class="link" id="export">下载完整回放报告</button>';
    $('export').onclick=()=>{
      const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(r,null,2)],{type:'application/json'}));
      a.download='insight-replay.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
    };
  }catch(e){$('report').textContent=e.message}
}
if(!demo){
  $('update').onclick=()=>{if(data)edit()};
  $('snapshot').onsubmit=saveSnapshot;
  document.querySelector('.close').onclick=()=>$('edit').close();
  $('import').onchange=async()=>{try{fillForm(await readFile($('import')));error('','snap-error')}catch(e){error(e.message,'snap-error')}};
  $('history').onchange=replay;
}
load().catch(e=>{error(e.message);$('summary').innerHTML='<button class="link" id="reload">重新加载</button>';$('reload').onclick=()=>location.reload()});
