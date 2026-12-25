(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const ids = ['actual', 'caps', 'sizing', 'rotation'];
  const plot = $('plot');
  const trendPlot = $('trend-plot');
  const stages = ['观察', '突破', '延续', '回调', '修复', '警戒', '结束'];
  const trendPrices = {close:'收盘价', ma20:'MA20', ma50:'MA50', support:'前 20 日最低价'};
  const holdingPrices = {open:'开盘价', low:'日内最低', close:'收盘价', core_stop:'动态底仓保护位', partial_stop:'分批保护位'};
  const reentryPrices = {open:'开盘价', close:'收盘价', ma20:'MA20', ma50:'MA50'};
  const sleevesPrices = {open:'开盘价', close:'收盘价', ma50:'MA50', weekly:'10 周均线'};
  const trendShares = {actual:'原账户', prior:'上轮保护加仓', current:'趋势底仓加仓'};
  const holdingShares = {actual:'原交易', prior:'固定 3 ATR', current:'动态底仓'};
  const reentryShares = {actual:'原交易', prior:'不主动买回', current:'确认后买回'};
  const sleevesShares = {actual:'统一管理', prior:'核心仓', current:'交易仓'};
  const caseFormats = new Map([
    ['trend', [trendPrices, trendShares]], ['holding', [holdingPrices, holdingShares]],
    ['reentry', [reentryPrices, reentryShares]], ['sleeves', [sleevesPrices, sleevesShares]]
  ]);
  const comparisonFields = ['symbol', 'date', 'fund', 'sector', 'volume', 'hold', 'after'];
  const comparisonKinds = new Map([
    ['breakout', '突破案例'], ['allocation', '首仓案例'],
    ['concentration', '集中度比较'], ['utilization', '资金使用对照'], ['holding', '底仓管理对照'],
    ['reentry', '主动买回对照'], ['sleeves', '分仓管理对照']
  ]);
  const concentrationColumns = ['方案', '收益', '最大回撤', '日均持股', '有效持股', '前五占比', '行业峰值'];
  const utilizationColumns = ['方案', '收益', '最大回撤', '日均总仓', '优先占净值', '可用闲资', '新增加仓（次）'];
  const holdingColumns = ['方案', '收益', '最大回撤', '日均总仓', '持仓中位天数', '分批减仓次数', '保留底仓次数'];
  const reentryColumns = ['方案', '收益', '最大回撤', '主动买回次数', '已退出轮次', '亏损轮次', '买回净贡献'];
  const sleevesColumns = ['方案', '收益', '最大回撤', '日均总仓', '核心减仓', '核心加仓', '交易加仓'];
  const comparisonLabels = Array.from($('breakout').querySelectorAll('[data-allocation]'),
    node => [node, {breakout:node.textContent, allocation:node.dataset.allocation,
      concentration:node.dataset.concentration ?? concentrationColumns[node.cellIndex],
      utilization:node.dataset.utilization ?? utilizationColumns[node.cellIndex],
      holding:node.dataset.holding ?? holdingColumns[node.cellIndex],
      reentry:node.dataset.reentry ?? reentryColumns[node.cellIndex],
      sleeves:node.dataset.sleeves ?? sleevesColumns[node.cellIndex]}]);
  const caseLabels = Array.from($('trend').querySelectorAll('[data-holding]'),
    node => [node, node.textContent]);
  const deltaLabels = ['delta-hint', 'attribution-hint'].map(id => [$(id), $(id).textContent]);
  const compareToSecond = kind => kind === 'reentry' || kind === 'sleeves';
  const signed = v => (v >= .005 ? '+' : '') + (Math.abs(v) < .005 ? 0 : v).toFixed(2);
  const pct = v => signed(v) + '%';
  const nav = v => (1 + v / 100).toFixed(3);
  const tone = v => Math.abs(v) < .005 ? '' : v > 0 ? 'gain' : 'loss';
  const seriesClass = i => 's' + i;
  let report, labels, on, index, markers, guide, points, rows, fileSequence = 0;
  let stock, stockIndex, stockPoints;

  function legend(kind, variant = false) {
    let names, short, changes;
    if (kind === 'sleeves') {
      names = ['原交易', '统一管理', '分仓管理', '分仓加仓'];
      short = names.slice();
      changes = ['统一管理 − 原交易', '分仓管理 − 统一管理', '分仓加仓 − 统一管理'];
    } else if (kind === 'reentry') {
      names = ['原交易', '不主动买回', '快速买回', '确认后买回'];
      short = ['原交易', '不买回', '快速买回', '确认买回'];
      changes = ['不主动买回 − 原交易', '快速买回 − 不主动买回', '确认后买回 − 不主动买回'];
    } else if (kind === 'holding') {
      names = ['原交易', '固定 2 ATR', '固定 3 ATR', '动态底仓'];
      short = ['原交易', '2 ATR', '3 ATR', '动态底仓'];
      changes = ['固定 2 ATR − 原交易', '固定 3 ATR − 固定 2 ATR', '动态底仓 − 固定 3 ATR'];
    } else if (kind === 'utilization') {
      names = ['原交易', '上轮渐进', '风险对照', '资金再分配'];
      short = ['原交易', '上轮渐进', '风险对照', '再分配'];
      changes = ['上轮渐进 − 原交易', '风险对照 − 上轮渐进', '资金再分配 − 风险对照'];
    } else if (kind === 'concentration') {
      names = ['原交易', '上轮组合', '只限数量', '集中度管理'];
      short = ['原交易', '上轮组合', '只限数量', '集中度'];
      changes = ['上轮组合 − 原交易', '只限数量 − 上轮组合', '集中度管理 − 只限数量'];
    } else if (kind === 'allocation') {
      names = ['原交易', '上轮保护加仓', '统一首仓', '分级首仓'];
      short = ['原交易', '上轮', '统一首仓', '分级首仓'];
      changes = ['上轮保护加仓 − 原交易', '统一首仓 − 上轮', '分级首仓 − 统一首仓'];
    } else if (kind === 'breakout') {
      names = ['原交易', '仅保护', '未筛选加仓', '三项筛选加仓'];
      short = ['原交易', '仅保护', '未筛选', '三项筛选'];
      changes = ['仅保护 − 原交易', '未筛选加仓 − 仅保护', '三项筛选加仓 − 未筛选加仓'];
    } else if (kind === 'trend') {
      names = ['原交易', '上轮保护加仓', '趋势底仓', '趋势底仓加仓'];
      short = ['原交易', '上轮', '底仓', '底仓加仓'];
      changes = ['上轮保护加仓 − 原交易', '趋势底仓 − 上轮', '趋势底仓加仓 − 趋势底仓'];
    } else if (kind === 'profit') {
      names = ['原交易', '上一轮主方案', '仅保护', '保护并加仓'];
      short = ['原交易', '上一轮', '仅保护', '保护加仓'];
      changes = ['上一轮主方案 − 原交易', '仅保护 − 上一轮', '保护并加仓 − 仅保护'];
    } else {
      names = ['原交易重建', '仓位上限', '仓位管理', '组合管理'];
      short = ['实际', '上限', '仓位', '组合'];
      changes = ['加入账户上限', '调整各批股数', '调整组合分配'];
    }
    if (variant) {
      names[3] = '情景对照';
      short[3] = '情景';
      changes[2] = ['trend', 'profit'].includes(kind) || comparisonKinds.has(kind)
        ? '对照情景 − ' + names[compareToSecond(kind) ? 1 : 2] : '切换到对照情景';
    }
    return {names, short, changes};
  }

  function add(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    parent.append(node);
    return node;
  }
  function svg(parent, tag, attrs, text) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    parent.append(node);
    return node;
  }
  function pair(parent, label, value, cls) {
    const row = add(parent, 'div', undefined, 'pair');
    add(row, 'span', label);
    add(row, 'b', value, cls);
  }

  function parse(raw) {
    const list = Array.isArray;
    const str = x => typeof x === 'string' && !!x.trim() && x.length < 4000;
    const num = x => Number.isFinite(x) && Math.abs(x) <= 1e8;
    const date = d => str(d) && /^\d{4}-\d\d-\d\d$/.test(d)
      && Number.isFinite(Date.parse(d)) && new Date(d).toISOString().startsWith(d);
    const summary = s => s && str(s.name) && num(s.total_return) && num(s.max_drawdown) && s.max_drawdown <= 0;
    if (!raw || !list(raw.series) || raw.series.length !== 4 || !list(raw.dates) ||
        !str(raw.title) || !str(raw.currency)) throw Error('请选择包含四组方案的年度回放 JSON。');
    const { dates } = raw;
    if (dates.length < 2 || dates.length > 10000 || dates[0] !== raw.start || dates.at(-1) !== raw.end ||
        !dates.every((d, i) => date(d) && (!i || dates[i - 1] < d))) {
      throw Error('请核对起止日期，交易日须按先后顺序排列且不重复。');
    }
    const series = ids.map(id => raw.series.find(s => s?.id === id));
    for (const s of series) {
      if (!summary(s) || !str(s.description) || (s.turnover != null && (!num(s.turnover) || s.turnover < 0)) ||
          ![s.returns, s.drawdowns].every(a => list(a) && a.length === dates.length && a.every(num)) ||
          s.drawdowns.some(x => x > 0) || [s.peak,s.trough].some(d => d != null && !date(d))) {
        throw Error('请检查方案字段、收益和回撤序列。每组数据需覆盖所有交易日。');
      }
      if (Math.abs(s.returns[0]) > .01 || Math.abs(s.drawdowns[0]) > .01 ||
          Math.abs(s.returns.at(-1) - s.total_return) > .011 ||
          Math.abs(Math.min(...s.drawdowns) - s.max_drawdown) > .011) {
        throw Error('汇总与曲线不一致。请核对期初值、期末收益率和最大回撤。');
      }
    }
    if (!list(raw.sensitivity) || !raw.sensitivity.every(summary) ||
        !['findings','assumptions','coverage'].every(k => list(raw[k]) && raw[k].every(str))) {
      throw Error('请检查敏感性、回放观察和数据覆盖说明。');
    }
    const cases = caseFormats.has(raw.kind) && raw.cases !== undefined ? raw.cases : [];
    if (!list(cases) || cases.length > 2 || new Set(cases.map(c => c?.symbol)).size !== cases.length) {
      throw Error('请检查个股案例列表，标的不可重复。');
    }
    for (const item of cases) {
      const days = item?.dates;
      if (!['06869.HK', 'MU.US'].includes(item?.symbol) || !list(days) || days.length < 2 ||
          days.length > 10000 || days[0] < raw.start || days.at(-1) > raw.end ||
          !days.every((d, i) => date(d) && (!i || days[i-1] < d))) {
        throw Error('个股标的或交易日无效，请核对回放区间。');
      }
      const [prices, shares] = caseFormats.get(raw.kind);
      const fields = [...Object.keys(prices), ...Object.keys(shares)];
      if (raw.kind === 'trend') fields.push('state');
      for (const key of fields) {
        const valid = v => {
          if (key === 'state') return stages.includes(v);
          if (v === null && (key === 'core_stop' || key === 'partial_stop' || key === 'weekly')) return true;
          return num(v) && (key in prices ? v > 0 : v >= 0);
        };
        if (!list(item[key]) || item[key].length !== days.length || !item[key].every(valid)) {
          throw Error('请检查个股价格、状态与股数。每项数据须覆盖该标的所有交易日。');
        }
      }
    }
    const comparisons = comparisonKinds.has(raw.kind) && raw.comparisons !== undefined
      ? raw.comparisons : [];
    if (!list(comparisons) || !comparisons.every(row => comparisonFields.every(key => str(row?.[key])))) {
      throw Error('请检查' + comparisonKinds.get(raw.kind) + '，七个字段均须为非空文本。');
    }
    return {...raw, series, cases, comparisons};
  }

  function renderSummary() {
    const { series } = report;
    labels = legend(report.kind, series[3].variant);
    const { names, short, changes } = labels;
    for (const [node, original] of deltaLabels) {
      node.textContent = compareToSecond(report.kind) ? node.dataset[report.kind] : original;
    }
    const same = ['returns', 'drawdowns'].every(key => series[2][key].every((v, i) => v === series[3][key][i]));
    $('help').textContent = (same ? names[2] + '与' + names[3] + '两条曲线完全重合。' : '') +
      '移动指针、轻触或用方向键逐日查看。点击上方方案可切换曲线。';
    for (const id of ['cards','values','delta','attribution','sensitivity']) $(id).replaceChildren();
    rows = [];
    series.forEach((s, i) => {
      const card = add($('cards'), 'button', undefined, 'metric ' + seriesClass(i));
      card.setAttribute('aria-pressed', 'true');
      card.setAttribute('aria-controls', 'plot');
      const label = add(card, 'span', names[i], 'label');
      add(label, 'i').setAttribute('aria-hidden', 'true');
      add(card, 'span', '区间累计收益', 'sr');
      add(card, 'strong', pct(s.total_return));
      add(card, 'small', '最大回撤 ' + pct(s.max_drawdown));
      card.addEventListener('click', () => {
        if (on[i] && on.filter(Boolean).length === 1) return;
        on[i] = !on[i];
        draw();
      });
      const row = add($('values'), 'tr', undefined, seriesClass(i));
      const title = add(row, 'td');
      add(title, 'span', undefined, 'line');
      title.append(short[i]);
      rows.push([add(row,'td'), add(row,'td'), add(row,'td')]);

      const box = add($('attribution'), 'article', undefined, 'case ' + seriesClass(i));
      const h = add(box, 'h3');
      add(h, 'span', undefined, 'line');
      h.append(s.name);
      add(box, 'p', s.description);
      if (i) {
        const reference = series[compareToSecond(report.kind) && i === 3 ? 1 : i - 1];
        const ret = s.total_return - reference.total_return;
        const dd = s.max_drawdown - reference.max_drawdown;
        pair($('delta'), changes[i - 1], signed(ret), tone(ret));
        pair(box, '收益差', signed(ret) + ' 个百分点', tone(ret));
        pair(box, '回撤差', signed(dd) + ' 个百分点', tone(dd));
      } else {
        pair(box, '累计收益', pct(s.total_return));
        pair(box, '最大回撤', pct(s.max_drawdown));
      }
      if (s.turnover != null) pair(box, '换手倍数', s.turnover.toFixed(2) + ' 倍');
      if (s.peak && s.trough && s.max_drawdown < 0) {
        add(box, 'p', '最大回撤区间');
        add(box, 'small', s.peak + ' → ' + s.trough);
      }
    });

    for (const s of report.sensitivity) {
      const row = add($('sensitivity'),'tr');
      add(row, 'td', s.name);
      add(row, 'td', pct(s.total_return), tone(s.total_return));
      add(row, 'td', pct(s.max_drawdown));
    }
    $('no-sensitivity').hidden = !!report.sensitivity.length;
    for (const key of ['coverage','assumptions','findings']) {
      $(key).replaceChildren();
      for (const note of report[key]) add($(key), 'li', note);
      if (!report[key].length) add($(key), 'li', '这份报告未提供相关说明。');
    }
  }

  function axes(element, dates) {
    const width = element.clientWidth;
    const height = element.clientHeight;
    const left = width < 420 ? 46 : 56;
    const right = width - 10;
    const x = i => left + i * (right - left) / (dates.length - 1);
    element.replaceChildren();
    const canvas = svg(element, 'svg', {viewBox: '0 0 ' + width + ' ' + height, 'aria-hidden': true});
    const ticks = Math.min(dates.length, width < 420 ? 3 : width < 600 ? 5 : 7);
    for (let k = 0; k < ticks; k++) {
      const day = Math.round(k * (dates.length - 1) / (ticks - 1));
      const anchor = k === 0 ? 'start' : k === ticks - 1 ? 'end' : 'middle';
      svg(canvas,'text',{x:x(day),y:height-6,'text-anchor':anchor},dates[day].slice(5).replace('-', '/'));
    }
    return {left, right, x, canvas, height};
  }

  function draw() {
    if (!report || !plot.clientWidth) return;
    const { dates, series } = report;
    points = axes(plot, dates);
    const { left, right, x, canvas, height } = points;
    const count = on.filter(Boolean).length;
    $('all').disabled = count === 4;
    Array.from($('cards').children).forEach((button, i) => {
      button.setAttribute('aria-pressed', String(on[i]));
      button.setAttribute('aria-disabled', String(count === 1 && on[i]));
    });
    const upper = Math.round(height * .55);
    const bottom = height - 30;
    markers = [];
    function chart(key, top, end, ticks) {
      const isNav = key === 'returns';
      const values = series.map(s => isNav ? s.returns.map(n => 1 + n / 100) : s.drawdowns);
      const visible = values.filter((_, i) => on[i]).flat();
      const low = Math.min(...visible);
      const high = Math.max(...visible);
      const span = high - low || (isNav ? .05 : 1);
      const lower = low - span * .08;
      const higher = isNav ? high + span * .08 : 0;
      const y = v => top + (higher - v) * (end - top) / (higher - lower);
      const fmt = v => isNav ? v.toFixed(span < .1 ? 3 : 2) : v.toFixed(span < 8 ? 1 : 0) + '%';
      svg(canvas, 'text', {x: 0, y: top - 8, class:'axis-label'}, isNav ? '净值' : '回撤');
      for (let j = 0; j <= ticks; j++) {
        const n = higher - (higher - lower) * j / ticks;
        svg(canvas,'line',{x1:left,x2:right,y1:y(n),y2:y(n),class:'grid'});
        svg(canvas,'text',{x:left-8,y:y(n)+4,'text-anchor':'end'},fmt(n));
      }
      const zero = y(isNav ? 1 : 0);
      svg(canvas, 'line', {x1:left,x2:right,y1:zero,y2:zero,class:'grid zero','stroke-dasharray':'4 4'});
      values.forEach((a, i) => {
        if (!on[i]) return;
        const path = a.map((v, k) => (k ? 'L' : 'M') + x(k).toFixed(2) + ' ' + y(v).toFixed(2)).join('');
        if (!isNav && i === on.indexOf(true)) {
          svg(canvas,'path',{d:path+'L'+right+' '+zero+'H'+left+'Z', fill:'var(--series-'+i+')', opacity:'.055'});
        }
        svg(canvas, 'path', {d:path,class:'trace '+seriesClass(i)});
        markers.push({a, y, i});
      });
    }
    chart('returns', 22, upper, 4);
    chart('drawdowns', upper + 32, bottom, 2);
    guide = svg(canvas, 'line', {y1:22,y2:bottom,class:'guide'});
    markers.forEach(m => {m.dot = svg(canvas, 'circle', {r:4,class:'marker '+seriesClass(m.i)});});
    select(index);
  }

  function select(next) {
    if (!report || !guide) return;
    index = Math.max(0, Math.min(report.dates.length - 1, next));
    const date = report.dates[index];
    $('day').textContent = date;
    $('day').dateTime = date;
    $('prev').disabled = index === 0;
    $('next').disabled = index === report.dates.length - 1;
    const x = points.x(index);
    guide.setAttribute('x1', x);
    guide.setAttribute('x2', x);
    markers.forEach(m => {
      m.dot.setAttribute('cx', x);
      m.dot.setAttribute('cy', m.y(m.a[index]));
    });
    const spoken = [date];
    report.series.forEach((s, i) => {
      const nums = [nav(s.returns[index]), pct(s.returns[index]), pct(s.drawdowns[index])];
      rows[i][0].parentElement.classList.toggle('off', !on[i]);
      rows[i].forEach((cell,k) => {cell.textContent = on[i] ? nums[k] : '—';});
      if (on[i]) spoken.push(labels.names[i]+'净值'+nums[0]+'，收益'+nums[1]+'，回撤'+nums[2]);
    });
    plot.setAttribute('aria-valuenow', index);
    plot.setAttribute('aria-valuetext', spoken.join('。'));
  }

  const trendColors = {close:0, ma20:2, ma50:1, weekly:2, actual:0, prior:1, current:3};
  const holdingColors = {close:0, core_stop:3, partial_stop:1, actual:0, prior:2, current:3};
  let stockCells, prices, shares, stockColors;
  const quantity = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 6});

  function selectStockDay(next) {
    if (!stock || !stockPoints) return;
    stockIndex = Math.max(0, Math.min(stock.dates.length - 1, next));
    const day = stock.dates[stockIndex];
    $('trend-date').textContent = $('trend-date').dateTime = day;
    const spoken = [stock.symbol, day];
    if (report.kind === 'trend') {
      const stage = stock.state[stockIndex];
      $('trend-state').textContent = stage;
      $('trend-state').className = 'stage' + stages.indexOf(stage);
      spoken.push(stage);
    }
    $('trend-prev').disabled = stockIndex === 0;
    $('trend-next').disabled = stockIndex === stock.dates.length - 1;
    for (const [key, cell] of Object.entries(stockCells)) {
      const v = stock[key][stockIndex];
      const isPrice = key in prices;
      const precision = key === 'core_stop' || key === 'partial_stop' ? 3 : 2;
      cell.textContent = v === null ? '—' : isPrice ? v.toFixed(precision) : quantity.format(v);
      spoken.push((prices[key] || shares[key]) + (v === null ? '未启用' : cell.textContent) + (isPrice ? '' : '股'));
    }
    const x = stockPoints.x(stockIndex);
    stockPoints.guide.setAttribute('x1', x);
    stockPoints.guide.setAttribute('x2', x);
    for (const {key, dot, y} of stockPoints.dots) {
      const value = stock[key][stockIndex];
      dot.setAttribute('visibility', value === null ? 'hidden' : 'visible');
      if (value === null) continue;
      dot.setAttribute('cx', x);
      dot.setAttribute('cy', y(value));
    }
    trendPlot.setAttribute('aria-valuenow', stockIndex);
    trendPlot.setAttribute('aria-valuetext', spoken.join('，'));
  }

  function drawStock() {
    if (!report || !stock || !trendPlot.clientWidth) return;
    stockPoints = axes(trendPlot, stock.dates);
    const {left, right, x, height, canvas} = stockPoints;
    const upper = Math.round(height * .54);
    const lower = height - 30;
    const lines = [];
    const holding = report.kind === 'holding';
    function panel(keys, top, bottom, steps) {
      const values = keys.flatMap(key => stock[key]).filter(v => v !== null);
      const max = Math.max(...values), min = Math.min(...values);
      const pad = (max - min || max || 1) * .06;
      const high = steps ? Math.max(max, 1) : max + pad;
      const low = steps ? 0 : Math.max(0, min - pad);
      const y = val => bottom - (val - low) * (bottom - top) / (high - low);
      const ticks = steps ? 1 : 3;
      svg(canvas, 'text', {x: 0, y: top - 8}, steps ? '股数' : (stock.symbol.endsWith('.HK') ? '港元' : '美元'));
      for (let j = 0; j <= ticks; j++) {
        const n = low + (high - low) * j / ticks;
        svg(canvas, 'line', {x1:left, x2:right, y1:y(n), y2:y(n), class:'grid'});
        svg(canvas, 'text', {x:left-8, y:y(n)+4, 'text-anchor':'end'},
          n >= 10000 ? (n/10000).toFixed(1) + '万' : n.toFixed(steps || high >= 100 ? 0 : 1));
      }
      for (const key of keys) {
        const color = seriesClass(stockColors[key]);
        // 保护位或周均线空档不连线。仅生效一天的价位仍留下一个圆点。
        const path = stock[key].map((v, i, data) => {
          if (v === null) return '';
          const connected = i > 0 && data[i-1] !== null;
          const command = connected ? (steps ? 'H' : 'L') : 'M';
          const point = x(i).toFixed(2) + (connected && steps ? 'V' : ' ') + y(v).toFixed(2);
          return command + point + (!connected && data[i+1] == null ? 'h0' : '');
        }).join('');
        const dash = key === 'prior' || key === 'partial_stop' ? '5 3' : key === 'actual' ? '2 3' : 'none';
        svg(canvas, 'path', {d:path, class:'trace ' + color, 'stroke-dasharray':dash});
        lines.push({key, color, y});
      }
    }
    const overlays = report.kind === 'sleeves' ? ['ma50','weekly','close'] : ['ma50','ma20','close'];
    panel(holding ? ['close','core_stop','partial_stop'] : overlays, 22, upper, false);
    panel(['current','prior','actual'], upper + (report.kind === 'trend' ? 48 : 36), lower, true);
    if (report.kind === 'trend') stock.state.forEach((state, i) => {
      const start = Math.max(left, x(i-.5)), end = Math.min(right, x(i+.5));
      svg(canvas, 'rect', {x:start, y:upper+10, width:end-start+.15, height:10, class:'stage'+stages.indexOf(state)});
    });
    stockPoints.guide = svg(canvas, 'line', {y1:22, y2:lower, class:'guide'});
    stockPoints.dots = lines.map(line => ({...line, dot:svg(canvas, 'circle', {r:3.5, class:'marker '+line.color})}));
    selectStockDay(stockIndex);
  }

  function reentryFocus(item) {
    const changed = item.prior.findIndex((qty, i) => qty !== item.current[i]);
    if (changed >= 0) return changed;
    const exit = item.prior.findIndex((qty, i) => i > 0 && item.prior[i - 1] > 0 && qty === 0);
    return exit >= 0 ? exit : item.dates.length - 1;
  }

  function sleevesFocus(item) {
    const changed = item.actual.findIndex((qty, i) => Math.abs(qty - item.prior[i] - item.current[i]) > 1e-8);
    if (changed >= 0) return changed;
    const both = item.prior.findLastIndex((qty, i) => qty > 0 && item.current[i] > 0);
    if (both >= 0) return both;
    const exit = item.actual.findIndex((qty, i) => i > 0 && qty === 0 && item.actual[i-1] > 0);
    return exit >= 0 ? exit - 1 : item.dates.length - 1;
  }

  function showCases(cases) {
    stock = stockPoints = null;
    stockCells = {};
    const holding = report.kind === 'holding';
    const priceLegend = caseFormats.has(report.kind) && report.kind !== 'trend';
    [prices, shares] = caseFormats.get(report.kind) ?? caseFormats.get('trend');
    stockColors = holding ? holdingColors : trendColors;
    for (const [node, original] of caseLabels) {
      node.textContent = priceLegend ? node.dataset[report.kind] : original;
    }
    $('trend-state').hidden = priceLegend;
    $('trend-legend').classList.toggle('holding', holding);
    $('trend-legend').classList.toggle('reentry', report.kind === 'reentry');
    $('trend-legend').classList.toggle('sleeves', report.kind === 'sleeves');
    $('trend').hidden = !cases.length;
    for (const id of ['trend-switch','trend-prices','trend-shares','trend-legend']) $(id).replaceChildren();
    trendPlot.replaceChildren();
    if (!cases.length) return;
    if (priceLegend) {
      for (const [key, label] of Object.entries(prices)) {
        if (!(key in stockColors)) continue;
        add($('trend-legend'), 'span', label, seriesClass(stockColors[key]));
      }
    } else {
      stages.forEach((name, i) => add($('trend-legend'), 'span', name, 'stage' + i));
    }
    for (const [key, label] of Object.entries({...prices, ...shares})) {
      const row = add($(key in prices ? 'trend-prices' : 'trend-shares'), 'div', undefined, 'pair');
      const name = add(row, 'span');
      if (key in stockColors) add(name, 'i', undefined, 'line ' + seriesClass(stockColors[key]));
      name.append(label);
      stockCells[key] = add(row, 'b');
    }
    const buttons = cases.map(item => {
      const button = add($('trend-switch'), 'button', item.symbol);
      button.setAttribute('aria-controls', 'trend-plot');
      button.onclick = () => {
        let trigger = -1;
        if (report.kind === 'sleeves') trigger = sleevesFocus(item);
        if (report.kind === 'reentry') trigger = reentryFocus(item);
        if (holding) trigger = item.partial_stop.findIndex((v,i) =>
          v != null && item.partial_stop[i+1] == null);
        const date = trigger >= 0 ? item.dates[trigger] : stock?.dates[stockIndex] || item.dates.at(-1);
        stock = item;
        stockIndex = Math.max(0, stock.dates.findLastIndex(d => d <= date));
        buttons.forEach(b => b.setAttribute('aria-pressed', String(b === button)));
        $('trend-currency').textContent = item.symbol.endsWith('.HK') ? '价格 · 港元' : '价格 · 美元';
        trendPlot.setAttribute('aria-valuemax', stock.dates.length - 1);
        drawStock();
      };
      return button;
    });
    buttons[0].onclick();
  }

  function showComparisons({ kind, comparisons }) {
    const mode = comparisonKinds.has(kind) ? kind : 'breakout';
    for (const name of comparisonKinds.keys()) {
      $('breakout-table').classList.toggle(name, name === mode);
    }
    for (const [node, copy] of comparisonLabels) {
      node.textContent = copy[mode];
    }
    $('breakout').hidden = !comparisons.length;
    const body = $('breakout-rows');
    body.replaceChildren();
    for (const row of comparisons) {
      const tr = add(body, 'tr');
      for (const key of comparisonFields) {
        if (key === 'symbol') add(tr, 'th', row[key]).scope = 'row';
        else add(tr, 'td', row[key]);
      }
    }
    $('breakout-scroll').scrollTop = $('breakout-scroll').scrollLeft = 0;
  }

  function show(raw) {
    report = parse(raw);
    const base = report.series[3];
    const picker = $('scenario');
    picker.replaceChildren();
    add(picker, 'option', legend(report.kind).names[3] + ' · 主方案').value = '';
    report.sensitivity.forEach((s, i) => {
      if (!s.returns || !s.drawdowns) return;
      const variant = {...s, id:'rotation', description:'情景对照'};
      parse({...report, series:[...report.series.slice(0,3),variant]});
      add(picker, 'option', s.name).value = String(i);
    });
    $('compare').hidden = picker.options.length < 2;
    picker.onchange = () => {
      const s = report.sensitivity[picker.value];
      const stats = s && Number.isFinite(s.avg_count) && Number.isFinite(s.avg_weight)
        ? '日均股票仓位 ' + s.avg_weight.toFixed(1) + '%，日均持有 ' + s.avg_count.toFixed(1) + ' 只。'
        : '情景对照';
      report.series[3] = s ? {...s, id:'rotation', description:stats, variant:true} : base;
      on[3] = true;
      renderSummary();
      draw();
    };
    index = report.dates.length - 1;
    on = [true,true,true,true];
    document.title = report.title + ' · Insight';
    $('title').textContent = report.title;
    $('period').textContent = report.start + ' 至 ' + report.end + '　·　' + report.currency +
      '　·　' + (report.dates.length - 1) + ' 个交易日';
    $('empty').hidden = true;
    $('report').hidden = false;
    plot.setAttribute('aria-valuemax', index);
    renderSummary();
    draw();
    showCases(report.cases);
    showComparisons(report);
  }
  function status(message, loading = false) {
    report = null;
    $('report').hidden = true;
    $('empty').hidden = false;
    $('empty').classList.toggle('error', !loading);
    $('title').textContent = '年度交易回放';
    $('period').textContent = '文件仅在当前浏览器中读取';
    $('empty-title').textContent = loading ? '正在核对回放数据' : '未能打开报告';
    $('empty-text').textContent = message;
    $('retry').hidden = loading;
    $('retry').textContent = '重新选择文件';
  }
  function load(text) {
    try {
      show(JSON.parse(text));
    } catch (err) {
      status(err instanceof SyntaxError ? '文件不是有效的 JSON，请重新导出。' : err.message);
    }
  }
  $('choose').onclick = $('retry').onclick = () => $('file').click();
  $('file').onchange = async () => {
    const file = $('file').files[0];
    if (!file) return;
    $('file').value = '';
    const sequence = ++fileSequence;
    if (file.size > 8 * 1024 * 1024) return status('文件超过 8 MB，请选择精简的回放 JSON。');
    status('正在检查日期、汇总和曲线。', true);
    try {
      const text = await file.text();
      if (sequence === fileSequence) load(text);
    } catch {
      if (sequence === fileSequence) status('文件无法读取，请检查文件权限。');
    }
  };
  $('all').onclick = () => {on.fill(true); draw();};
  $('prev').onclick = () => select(index - 1);
  $('next').onclick = () => select(index + 1);
  $('trend-prev').onclick = () => selectStockDay(stockIndex - 1);
  $('trend-next').onclick = () => selectStockDay(stockIndex + 1);
  function bindPlot(element, state, choose) {
    function pointer(e) {
      if (!report || (e.pointerType === 'touch' && !e.buttons && e.type === 'pointermove')) return;
      const [scale, data] = state();
      if (!scale || !data) return;
      const local = e.clientX - element.getBoundingClientRect().left;
      choose(Math.round((local - scale.left) / (scale.right - scale.left) * (data.dates.length - 1)));
    }
    element.addEventListener('pointermove', pointer);
    element.addEventListener('pointerdown', pointer);
    element.addEventListener('keydown', e => {
      const [, data, i] = state();
      if (!report || !data) return;
      const steps = {ArrowLeft:i-1, ArrowRight:i+1, ArrowUp:i+1,
        ArrowDown:i-1, Home:0, End:data.dates.length-1, PageUp:i+5, PageDown:i-5};
      if (Object.hasOwn(steps, e.key)) {
        e.preventDefault();
        choose(steps[e.key]);
      }
    });
  }
  bindPlot(plot, () => [points, report, index], select);
  bindPlot(trendPlot, () => [stockPoints, stock, stockIndex], selectStockDay);
  new ResizeObserver(draw).observe(plot);
  new ResizeObserver(drawStock).observe(trendPlot);
  const initial = $('simulation-data').textContent.trim();
  if (initial && initial !== 'null') load(initial);
})();
