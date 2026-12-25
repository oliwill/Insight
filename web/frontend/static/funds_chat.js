(() => {
  'use strict';
  const host = document.getElementById('funds-chat');
  if (!host || document.body.dataset.demo === 'yes') return;

  const add = (parent, tag, text = '', cls = '') => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = cls;
    parent.append(node);
    return node;
  };
  const details = add(host, 'details');
  details.style.cssText = 'width:100%;min-width:0;overflow-wrap:anywhere';
  add(details, 'summary', '账户问答 · 本地核算');
  add(details, 'p', '按当前账户和最近的试算回答。可以追问“为什么”或“把第二笔改成 10 股”。这里不会保存计划。', 'muted');
  const log = add(details, 'div');
  log.setAttribute('role', 'log');
  log.style.cssText = 'max-height:20rem;overflow:auto;white-space:pre-wrap';
  const prompts = add(details, 'div');
  prompts.style.cssText = 'display:flex;gap:6px 14px;flex-wrap:wrap;margin:12px 0';
  const form = add(details, 'form');
  form.style.cssText = 'display:flex;gap:10px';
  const input = add(form, 'input');
  input.placeholder = '询问资金或计划…';
  input.setAttribute('aria-label', '账户问题');
  input.maxLength = 240;
  input.autocomplete = 'off';
  input.required = true;
  const submit = add(form, 'button', '提问', 'outline');
  let last = '', topic = null, alternative = null, ticket = 0;
  function clear() {
    ticket++;
    log.replaceChildren();
    topic = alternative = null;
    input.value = '';
    submit.disabled = false;
  }
  const accounts = document.getElementById('accounts');
  accounts?.addEventListener('click', e => { if (e.target.closest('[data-account]')) clear(); });
  document.getElementById('trial')?.addEventListener('input', clear);
  for (const text of ['现金剩多少', '持仓占用', '预留明细', '试算缺口', '最近变动']) {
    add(prompts, 'button', text, 'link').onclick = () => {
      if (!submit.disabled) send(text);
    };
  }
  add(prompts, 'button', '清空对话', 'muted').onclick = clear;
  const context = () => window.insightFundsContext();
  function message(text, cls) {
    const p = add(log, 'p', text, cls);
    p.style.margin = '10px 0';
    log.scrollTop = log.scrollHeight;
    return p;
  }
  async function send(question, external = null) {
    let current;
    try { current = context(); }
    catch { message('账户尚未载入，请稍后重试。'); return; }
    const key = JSON.stringify(current);
    if (key !== last) {
      clear();
      last = key;
      if (external) { message('账户或试算已变化，请重新提问。'); return; }
    }
    const session = ++ticket;
    submit.disabled = true;
    log.querySelectorAll('button').forEach(b => b.remove());
    const payload = external || {
      revision: current.revision, question, previous: topic, trial: alternative || current.trial,
    };
    if (!external) message('你　' + question, 'muted');
    const waiting = message(external ? '正在获取概念说明…' : '正在核对…');
    try {
      const res = await fetch('/funds/' + current.account + '/chat', {
        method: 'POST', cache: 'no-store',
        headers: {'Content-Type':'application/json', 'X-Insight':'funds'},
        body: JSON.stringify(payload),
      });
      if (res.redirected) throw Error('请重新登录。');
      const data = await res.json();
      if (session !== ticket) return;
      if (JSON.stringify(context()) !== key) { clear(); message('账户或试算已变化，请重新提问。'); return; }
      if (!res.ok) throw Error(data.detail || '暂时无法核对。');
      if (external) {
        waiting.textContent = 'AI 概念说明　' + data.concept;
        return;
      }
      topic = data.topic || null;
      if (data.variant) alternative = data.variant;
      waiting.textContent = 'Insight　' + data.answer;
      if (data.offer) {
        const offer = data.offer;
        const button = add(log, 'button', '可选 · 请求 AI 解释术语', 'link');
        button.onclick = () => {
          if (window.confirm('仅本次授权向 ' + offer.host + ' 发送以下内容？\n\n' +
            offer.instruction + '\n' + offer.term +
            '\n\n不会发送问题原文、账户、金额、持仓或聊天记录。')) {
            send('', {...payload, authorize:true, consent:offer});
          }
        };
      }
    } catch (err) {
      if (session === ticket) waiting.textContent = err.message || '请重新核对账户。';
    } finally {
      if (session === ticket) {
        submit.disabled = false;
        log.scrollTop = log.scrollHeight;
      }
    }
  }
  form.onsubmit = e => {
    e.preventDefault();
    const question = input.value.trim();
    if (!question || submit.disabled) return;
    input.value = '';
    send(question);
  };
})();
