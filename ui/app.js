'use strict';

// ---------- 与后端通信：桌面窗口走 pywebview，网页模式走 /api ----------
// 网页模式的服务端会在页面里注入 <meta name="es-mode" content="web">，否则就是桌面窗口
const isDesktop = !document.querySelector('meta[name="es-mode"][content="web"]');
const ready = isDesktop
  ? new Promise(res => (window.pywebview && window.pywebview.api) ? res() : window.addEventListener('pywebviewready', res))
  : Promise.resolve();

async function api(method, ...args) {
  await ready;
  if (isDesktop) return window.pywebview.api[method](...args);
  const r = await fetch('/api/' + method, {method: 'POST', body: JSON.stringify(args)});
  const j = await r.json();
  if (!j.ok) throw new Error(j.error);
  return j.result;
}

// ---------- 小工具 ----------
// 网页/Edge 窗口模式：每 5 秒心跳，让后台知道窗口还开着；后台连不上时给出明确提示，而不是一片空白
if (!isDesktop) {
  let fails = 0;
  setInterval(async () => {
    try {
      const r = await fetch('/__ping', {cache: 'no-store'});
      if (!r.ok) throw new Error(r.status);
      fails = 0; const o = document.getElementById('offline'); if (o) o.remove();
    } catch (_) {
      if (++fails >= 2 && !document.getElementById('offline')) {
        document.body.insertAdjacentHTML('beforeend', `<div id="offline" class="offline"><div>
          <b>${t('软件后台已退出')}</b><p>${t('请关闭这个窗口，再重新打开「工单工作台」。')}</p>
          <button onclick="window.close()">${t('关闭窗口')}</button></div></div>`);
      }
    }
  }, 5000);
  addEventListener('pagehide', () => { try { navigator.sendBeacon('/__bye'); } catch (_) {} });
}

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const WEEK = ['日', '一', '二', '三', '四', '五', '六'];
const WEEK_EN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const weekday = w => LANG === 'en' ? WEEK_EN[w] : '周' + WEEK[w];
const addDays = (iso, n) => { const d = new Date(iso + 'T00:00:00'); d.setDate(d.getDate() + n); return fmtDate(d); };
const fmtDate = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const monday = iso => { const d = new Date(iso + 'T00:00:00'); return addDays(iso, -((d.getDay() + 6) % 7)); };

let toastTimer;
function toast(msg, err = false) {
  const el = $('#toast');
  el.textContent = msg; el.className = 'toast' + (err ? ' err' : ''); el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (el.hidden = true), err ? 6000 : 3000);
}
async function safe(fn) {
  try { return await fn(); } catch (e) { toast(e.message || String(e), true); }
}

// 选项多的下拉框换成能打字筛选的（Tom Select），原来的 <select> 还在，取值、change/input 事件照旧。
// 下拉框内容重建后再调一次，同步新选项。下拉列表挂在 body 上，免得在弹窗、表头里被裁掉
const SEARCH_MIN = 10;
const tsAll = new Set();
function searchable(root = document) {
  for (const ts of tsAll) if (!ts.input.isConnected) { ts.destroy(); tsAll.delete(ts); }  // 已经被重画掉的
  for (const s of root instanceof HTMLSelectElement ? [root] : $$('select', root)) {
    if (s.tomselect) { s.tomselect.clearOptions(() => false); s.tomselect.sync(); continue; }  // sync 只加不删，先清掉旧选项
    if (s.options.length < SEARCH_MIN || 'plain' in s.dataset) continue;
    tsAll.add(new TomSelect(s, {
      dropdownParent: 'body', allowEmptyOption: true, maxOptions: null,
      render: {no_results: () => `<div class="no-results">${t('没有匹配的')}</div>`},
      onType(str) { this.wrapper.classList.toggle('typing', !!str); },  // 打字时不显示原来选中的那项
      onDropdownClose() { this.wrapper.classList.remove('typing'); },
    }));
  }
}

// 弹窗：每次新建一层，确认框可以叠在对话框上面（关掉确认框后对话框还在）。
// sticky：填表的对话框点外面不关（否则在输入框里拖选文字、鼠标松在框外时会误关，填的内容就没了）
function modal(html, onMount, {sticky = false} = {}) {
  const m = document.createElement('div');
  m.className = 'modal'; m.innerHTML = '<div class="modal-box"></div>';
  const box = $('.modal-box', m);
  box.innerHTML = html; document.body.appendChild(m);
  const close = () => m.remove();
  let downOnBackdrop = false;
  m.onmousedown = e => { downOnBackdrop = e.target === m; };
  m.onclick = e => { if (!sticky && downOnBackdrop && e.target === m) close(); };
  onMount && onMount(box, close);
  return close;
}
function ask(message, okText) {
  return new Promise(res => modal(
    `<h2>${t('请确认')}</h2><div style="white-space:pre-wrap">${esc(message)}</div>
     <div class="actions"><button data-a="no">${t('取消')}</button><button class="primary" data-a="yes">${esc(okText || t('确定'))}</button></div>`,
    (box, close) => box.addEventListener('click', e => {
      const a = e.target.dataset.a; if (!a) return; close(); res(a === 'yes');
    })));
}

// ---------- 界面语言（中文 / English） ----------
// 界面文字一律写中文原文，t() 按 ui/i18n/en.json（i18next）换成当前语言；原文里的 {{名字}} 是占位符：
// t('共 {{n}} 单', {n: 3})。没翻译到的照原文显示。后台返回的提示由后台按同一份词典翻译。
const t = (k, o) => window.i18next && i18next.isInitialized ? i18next.t(k, o)
  : (o ? String(k).replace(/\{\{\s*(\w+)\s*\}\}/g, (m, n) => o[n] ?? m) : k);
const tt = k => k ? t(k) : k;  // 后台给的固定值（本地状态、排班状态等）：有就翻译
const ic = (name, cls = '') => `<svg class="ic ${cls}"><use href="#i-${name}"/></svg>`;
const CJK = /[\u3400-\u9fff]/;
let LANG = 'zh';

function resolveLang(setting) {
  if (setting === 'zh' || setting === 'en') return setting;
  return /^zh/i.test(navigator.language || '') ? 'zh' : 'en';  // 跟随电脑系统
}

// 把一块页面里还是中文的文字（静态页面、没走 t() 的地方）按词典换成英文：只换整段完全对上的文字和 placeholder / title
function localizeDom(root) {
  if (LANG === 'zh' || !root) return;
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (w.nextNode()) if (CJK.test(w.currentNode.nodeValue)) nodes.push(w.currentNode);
  for (const n of nodes) {
    if (n.parentElement && n.parentElement.closest('textarea, [data-raw]')) continue;  // 用户输入、D365 原文不动
    const v = n.nodeValue, k = v.trim(), tr = t(k);
    if (tr !== k) n.nodeValue = v.replace(k, tr);
  }
  const els = root.querySelectorAll ? [root, ...root.querySelectorAll('[placeholder], [title]')] : [];
  for (const el of els) for (const a of ['placeholder', 'title']) {
    const v = el.getAttribute && el.getAttribute(a);
    if (v && CJK.test(v)) el.setAttribute(a, t(v));
  }
}

async function initI18n(boot) {
  LANG = resolveLang(boot.settings.ui_lang);
  await i18next.init({
    lng: LANG, resources: {en: {translation: boot.i18n_en || {}}}, fallbackLng: false,
    keySeparator: false, nsSeparator: false, interpolation: {escapeValue: false}, returnEmptyString: false,
  });
  document.documentElement.lang = LANG === 'en' ? 'en' : 'zh-CN';
  document.title = t('工单工作台');
  api('set_lang', LANG).catch(() => {});
  if (LANG === 'en') {
    localizeDom(document.body);
    // 之后动态生成的内容里漏翻的固定文字，出现时按词典补翻
    new MutationObserver(ms => {
      for (const m of ms) for (const n of m.addedNodes) {
        if (n.nodeType === 1) localizeDom(n);
        else if (n.nodeType === 3 && CJK.test(n.nodeValue) && n.parentElement) localizeDom(n.parentElement);
      }
    }).observe(document.body, {childList: true, subtree: true});
  }
}

// ---------- 全局状态 ----------
const S = {boot: null, engineers: [], view: 'orders'};

async function refreshEngineers() {
  S.engineers = await api('list_engineers');
  const cur = $('#o-eng').value;
  $('#o-eng').innerHTML = `<option value="">${t('全部工程师')}</option>` +
    S.engineers.map(e => `<option>${esc(e.name)}</option>`).join('');
  $('#o-eng').value = cur;
  searchable($('#o-eng'));
}

function show(view) {
  S.view = view;
  $$('#nav a').forEach(a => a.classList.toggle('on', a.dataset.view === view));
  $$('.view').forEach(v => v.classList.toggle('on', v.id === 'v-' + view));
  ({orders: loadOrders, search: loadSearch, schedule: loadSchedule, workload: loadWorkload, today: loadToday, quick: loadQuick, wp: loadWp, parts: loadParts,
    people: loadPeople, settings: loadSettings})[view]();
}

// 超期风险徽标 / 上门时间（预约上门时间只是考核截止，上门按 到达 > 出发 > 计划）
const riskBadge = r => r && r.level ? `<span class="badge risk-${r.level}">${esc(r.text)}</span>` : '';
const visitText = v => v ? `${esc(v.day.slice(5).replace('-', '/'))} ${esc(v.time || '')}<span class="tag src-${esc(v.source)}">${esc(tt(v.source))}</span>` : '';
const deadlineHtml = o => o.appointment
  ? `${esc(o.appointment.slice(5).replace('-', '/'))}${o.risk && o.risk.left ? `<div class="muted small">${esc(o.risk.left)}</div>` : ''}` : '<span class="muted">—</span>';

// ======================= 订单清单 =======================
async function loadOrders() {
  if (S.view === 'search') return S.search && runSearch();  // 在查工单页打开的详情里改了东西：刷新查询结果
  const rows = await safe(() => api('list_orders', $('#o-status').value, $('#o-kw').value.trim(), $('#o-eng').value));
  if (!rows) return;
  const tb = $('#o-table');
  S.selected = new Set();
  updateBatch();
  $('#o-count').textContent = rows.length ? t('共 {{n}} 单', {n: rows.length}) : '';
  if (!rows.length) {
    const kw = $('#o-kw').value.trim();
    tb.innerHTML = kw
      ? `<tr><td class="empty">${ic('search')}${esc(t('订单清单里没有「{{kw}}」。', {kw}))} <button class="link" id="o-to-search">${t('到 D365 查这个号码')}</button></td></tr>`
      : `<tr><td class="empty">${ic('list-details')}${t('没有订单。点左下「同步 D365」拉取 Udesk 创建的订单。')}</td></tr>`;
    if (kw) $('#o-to-search').onclick = () => { $('#f-kw').value = kw; show('search'); runSearch(); };
    return;
  }
  const done = o => ['已完成', '已取消'].includes(o.status);
  tb.innerHTML = `<thead><tr><th class="ck"><input type="checkbox" id="o-all" title="${t('全选可改派的订单')}"></th>
    <th>${t('服务订单号')}</th><th>${t('客户')}</th><th>${t('机器')}</th><th>${t('问题')}</th><th>${t('工程师')}</th>
    <th>${t('状态')}</th><th>${t('上门')}</th><th>${t('预约截止')}</th><th>${t('处理进度')}</th></tr></thead><tbody>` +
    rows.map(o => `<tr class="click" data-id="${o.id}">
      <td class="ck">${ASSIGNABLE.includes(o.d365_status_code) ? `<input type="checkbox" data-ck="${o.id}">` : ''}</td>
      <td class="nowrap"><span class="mono"><b>${esc(o.service_order_no) || '—'}</b></span>${o.order_type ? `<span class="tag">${esc(o.order_type)}</span>` : ''}
        <div class="sub-line mono">${esc(o.udesk_no)}${o.udesk_no && o.day ? ' · ' : ''}${esc((o.day || '').slice(5))}</div></td>
      <td class="cust"><div class="clamp" title="${esc(o.customer)}">${esc(o.customer)}</div></td>
      <td class="nowrap"><span class="mono">${esc(o.serial)}</span>${o.model ? `<div class="sub-line">${esc(o.model)}</div>` : ''}</td>
      <td class="wrap"><div class="clamp" title="${esc(o.problem)}">${esc(o.problem)}</div></td>
      <td class="nowrap">${esc(o.engineer) || `<span class="muted">${t('未派工')}</span>`}</td>
      <td class="nowrap"><span class="badge b-${esc(o.status)}">${esc(tt(o.status))}</span>${o.d365_status ? `<div class="sub-line">${esc(o.d365_status)}</div>` : ''}</td>
      <td class="nowrap">${visitText(o.visit) || (o.d365_id && !done(o) ? `<span class="badge risk-pool">${t('待排期')}</span>` : '')}</td>
      <td class="nowrap">${deadlineHtml(o)}${o.risk && o.risk.level ? `<div style="margin-top:3px">${riskBadge(o.risk)}</div>` : ''}
        ${o.to_return ? `<div style="margin-top:3px"><span class="badge st-todo">${t('待归还配件 {{n}}', {n: o.to_return})}</span></div>` : ''}</td>
      <td class="wrap"><div class="clamp" title="${esc(o.progress)}">${esc(o.progress)}</div></td></tr>`).join('') + '</tbody>';
}

const D365_INFO = [  // [字段, 标签（显示时翻译）]
  ['udesk_no', 'Udesk 工单号'], ['order_type', '订单类型'], ['d365_status', 'D365 状态'], ['network', '服务网点'],
  ['appointment', '预约上门（考核截止）'], ['dispatch_time', '派单时间'], ['setoff_time', '出发时间'], ['arrival_time', '到达时间'],
  ['complete_time', '现场完工'], ['address', '设备地址'], ['contact', '设备联系人'], ['model', '机型'],
  ['warranty', '保修状态'], ['synced_at', '最后同步'],
];

// D365 允许派工/转派的订单状态：已创建(10) → 派工；已派工(20)、已接收(70) → 转派
const ASSIGNABLE = [10, 20, 70];

function d365ActionsHtml(o) {
  const code = o.d365_status_code;
  const canAssign = ASSIGNABLE.includes(code), canAppt = code === 10;
  return `<div class="card act">
    <div class="row"><b>${t('D365 操作')}</b><span class="muted small">${t('直接修改 D365')}</span>
      <span class="badge b-${esc(o.status)}" style="margin-left:auto">${esc(o.d365_status || '—')}</span></div>
    <div class="row"><span class="lbl">${t('工程师')}</span><b>${esc(o.engineer) || `<span class="muted">${t('未派工')}</span>`}</b>
      ${canAssign ? `<button class="primary" id="od-assign" style="margin-left:auto">${code === 10 ? t('派工') : t('改派工程师')}</button>`
        : `<span class="muted small" style="margin-left:auto">${t('当前状态 D365 不允许派工/改派')}</span>`}</div>
    <div class="row"><span class="lbl">${t('预约截止')}</span>
      <input type="datetime-local" id="od-appt" value="${esc((o.appointment || '').replace(' ', 'T'))}" ${canAppt ? '' : 'disabled'}>
      ${canAppt ? `<button id="od-appt-save" style="margin-left:auto">${t('保存到 D365')}</button>`
        : `<span class="muted small" style="margin-left:auto">${t('D365 只允许「已创建」时改约，之后需 CC 在 D365 里改')}</span>`}</div>
  </div>`;
}

// 上门安排：本地计划上门（只存软件里），以及 D365 的实际出发/到达和考核截止
function visitPlanHtml(o) {
  const done = ['已完成', '已取消'].includes(o.status);
  return `<div class="card act plan">
    <div class="row"><b>${t('上门安排')}</b><span class="muted small">${t('排班表按 实际到达 → 出发 → 计划上门 排')}</span>
      <span style="margin-left:auto">${riskBadge(o.risk)}</span></div>
    <div class="row"><span class="lbl">${t('考核截止')}</span><b>${esc(o.appointment) || '—'}</b>
      ${o.risk && o.risk.left ? `<span class="muted small">${esc(o.risk.left)}</span>` : ''}</div>
    <div class="row"><span class="lbl">${t('计划上门')}</span>
      <input type="date" id="od-plan-day" value="${esc(o.planned_day || '')}" ${done ? 'disabled' : ''}>
      ${done ? '' : `<button id="od-plan-save" style="margin-left:auto">${t('保存计划')}</button>${o.planned_day ? `<button class="link" id="od-plan-clear">${t('清除')}</button>` : ''}`}</div>
    <div class="row"><span class="lbl">${t('实际')}</span><span class="small">${t('出发')} ${esc(o.setoff_time) || '—'} · ${t('到达')} ${esc(o.arrival_time) || '—'}</span></div>
    <div class="row"><span class="lbl">${t('排班位置')}</span>${o.visit ? visitText(o.visit) : `<span class="badge risk-pool">${t('待排期')}</span>`}</div>
  </div>`;
}

function showResults(results) {
  const bad = results.filter(r => !r.ok);
  if (!bad.length) { toast(results.length > 1 ? t('{{n}} 单全部完成', {n: results.length}) : results[0].message); return; }
  modal(`<h2>部分订单没有成功</h2><table class="grid compact"><thead><tr><th>订单</th><th>结果</th></tr></thead><tbody>` +
    results.map(r => `<tr><td class="mono">${esc(r.no)}</td><td class="${r.ok ? '' : 'conflict'}">${esc(r.message)}</td></tr>`).join('') +
    `</tbody></table><div class="actions"><button class="primary" data-close>知道了</button></div>`,
    (box, close) => ($('[data-close]', box).onclick = close));
}

function assignDialog(oids, after) {
  modal(`<h2>${oids.length > 1 ? t('批量改派 {{n}} 单', {n: oids.length}) : t('派工 / 改派工程师')}</h2>
    <p class="muted small" style="margin:0">工程师名单来自 D365 的派工对话框，人员表里的人排在最前面。确认后调用 D365 官方的派工/转派接口，和在 D365 里点按钮的效果相同，工程师会收到派工通知。</p>
    <div class="row"><input id="ae-kw" placeholder="搜索姓名" style="flex:1"><button id="ae-go">搜索</button></div>
    <div id="ae-list" class="table-wrap" style="max-height:52vh;min-height:80px"></div>
    <div class="actions"><button data-close>取消</button></div>`, (box, close) => {
    $('[data-close]', box).onclick = close;
    const load = async () => {
      $('#ae-list', box).innerHTML = '<div class="empty">正在从 D365 读取工程师名单…</div>';
      const rows = await safe(() => api('d365_engineers', oids[0], $('#ae-kw', box).value.trim()));
      if (!rows) { $('#ae-list', box).innerHTML = ''; return; }
      $('#ae-list', box).innerHTML = rows.length ? `<table class="grid compact"><thead><tr><th>工程师</th><th>工号</th><th>网点</th><th></th></tr></thead><tbody>` +
        rows.map(r => `<tr><td><b>${esc(r.name)}</b>${r.local ? `<span class="tag">${esc(t('人员表：{{name}}', {name: r.local}))}</span>` : ''}</td>
          <td class="mono">${esc(r.jobcard)}</td><td>${esc(r.network)}</td>
          <td><button class="link" data-pick="${esc(r.id)}" data-name="${esc(r.name)}">选择</button></td></tr>`).join('') + '</tbody></table>'
        : '<div class="empty">没有找到工程师</div>';
    };
    $('#ae-go', box).onclick = load;
    $('#ae-kw', box).onkeydown = e => { if (e.key === 'Enter') load(); };
    $('#ae-list', box).onclick = async e => {
      const b = e.target.closest('[data-pick]'); if (!b) return;
      close();
      const what = oids.length > 1 ? t('这 {{n}} 单', {n: oids.length}) : t('这单');
      if (!await ask(t('在 D365 中把{{what}}派给 / 转派给 {{name}}？', {what, name: b.dataset.name}) + '\n\n' + t('这会直接修改 D365，工程师会收到派工通知。'), t('确认派工'))) return;
      toast(t('正在写入 D365…'));
      const res = await safe(() => api('d365_assign', oids, b.dataset.pick, b.dataset.name));
      if (res) { showResults(res); after && after(); }
    };
    load();
  });
}

// 新建服务订单：同 Udesk 建单插件（三一中间件），生成 SVC 单并推送到 D365
function createOrderDialog() {
  modal(`<h2>新建服务订单</h2>
    <p class="muted small" style="margin:0">和 Udesk 里「建单 → 服务订单」一样：提交到三一中间件，生成 SVC 单并推送到 D365，派工照常在 D365 / 本软件里做。
      <a class="lnk" id="co-web">在 Udesk 网页里建 ↗</a></p>
    <div id="co-body"><div class="empty">正在读取订单类型…</div></div>
    <div class="actions"><button data-close>取消</button><button class="primary" id="co-ok" disabled>提交建单</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    $('#co-web', box).onclick = () => api('open_udesk');
    const opt = await safe(() => api('udesk_options'));
    if (!opt) { close(); return; }
    const f = {country: '', engineerId: '', engineerName: ''};
    $('#co-body', box).innerHTML = `
      ${opt.agent_id ? '' : '<div class="check bad">还没填 Udesk 坐席 ID：请先到「设置 → 同步设置」里填写（Udesk 建单页地址里的 agentId），否则不能提交。</div>'}
      <div class="row"><input id="co-eq" placeholder="设备编号（机器序列号），如 TH0625CG1143" style="flex:1"><button id="co-find">查设备</button></div>
      <div id="co-info" class="muted small"></div>
      <div class="form two">
        <label>订单类型 *<select id="co-type"><option value="">请选择</option>${opt.process_types.map(pt => `<option value="${esc(pt.value)}">${esc(pt.label)}</option>`).join('')}</select></label>
        <label>来源渠道 *<select id="co-ch">${opt.channels.map(c => `<option value="${c.value}">${esc(c.label)}</option>`).join('')}</select></label>
        <label>联系人 *<input id="co-ct"></label>
        <label>联系电话 *<input id="co-ph" maxlength="20"></label>
        <label class="wide">服务目的地 *（最多 50 字）<input id="co-loc" maxlength="50"></label>
        <label class="wide">订单描述 <span class="muted small" id="co-desc-hint">（召请单必填，最多 500 字）</span><textarea id="co-desc" rows="3" maxlength="500"></textarea></label>
        <label>预约时间（可不填，30 天内）<input id="co-appt" type="datetime-local"></label>
        <label>服务工程师 <span class="muted small">（开机单必选）</span>
          <div class="row" style="flex-wrap:nowrap"><input id="co-eng-kw" placeholder="姓名搜索" style="flex:1"><button id="co-eng-go">搜索</button></div>
          <select id="co-eng"><option value="">不指定</option></select></label>
      </div>`;
    const v = id => $(id, box).value.trim();
    const form = () => ({
      equipmentId: v('#co-eq'), processType: v('#co-type'), isInitByEng: v('#co-ch'), zzSrvPer: v('#co-ct'), zzPerTel: v('#co-ph'),
      zzeqpLocation: v('#co-loc'), textZ013: v('#co-desc'), appointmentTime: v('#co-appt').replace('T', ' '),
      country: f.country, engineerId: $('#co-eng', box).value, engineerName: $('#co-eng', box).selectedOptions[0]?.dataset.name || '',
    });
    const find = async () => {
      const no = v('#co-eq'); if (!no) { toast('请输入设备编号', true); return; }
      $('#co-info', box).textContent = '正在查 Udesk…';
      const r = await safe(() => api('udesk_lookup', no));
      if (!r) { $('#co-info', box).textContent = ''; return; }
      f.country = r.country;
      $('#co-info', box).innerHTML = `<b>${esc(r.customer)}</b> · ${esc(r.model)} · ${t('国家')} ${esc(r.country)}${r.warranty ? ' · ' + esc(r.warranty) : ''}${r.network ? ' · ' + esc(r.network) : ''}`;
      if (!v('#co-ct')) $('#co-ct', box).value = r.contact;
      if (!v('#co-ph')) $('#co-ph', box).value = (r.phone || '').slice(0, 20);
      if (!v('#co-loc')) $('#co-loc', box).value = (r.address || '').replace(/\s+/g, ' ').slice(0, 50);
      $('#co-ok', box).disabled = !opt.agent_id;
    };
    $('#co-find', box).onclick = find;
    $('#co-eq', box).onkeydown = e => { if (e.key === 'Enter') find(); };
    $('#co-eq', box).oninput = () => { f.country = ''; $('#co-ok', box).disabled = true; };
    $('#co-eng-go', box).onclick = async () => {
      if (!f.country) { toast('请先查设备', true); return; }
      const rows = await safe(() => api('udesk_engineers', v('#co-eng-kw'), f.country)) || [];
      $('#co-eng', box).innerHTML = `<option value="">不指定</option>` + rows.map(e => `<option value="${esc(e.id)}" data-name="${esc(e.name)}">${esc(e.name)}</option>`).join('');
      if (rows.length) $('#co-eng', box).selectedIndex = 1; else toast('没有找到工程师', true);
      searchable($('#co-eng', box));
    };
    $('#co-ok', box).onclick = async () => {
      const fm = form();
      const errs = await safe(() => api('udesk_check', fm));
      if (!errs) return;
      if (errs.length) { toast(errs.join('；'), true); return; }
      const typ = $('#co-type', box).selectedOptions[0].textContent;
      if (!await ask(t('在 Udesk 建一张真实的服务订单？') + `\n\n${t('设备')} ${fm.equipmentId} · ${typ}\n${t('联系人')} ${fm.zzSrvPer} ${fm.zzPerTel}\n${t('服务目的地')} ${fm.zzeqpLocation}` +
        `${fm.appointmentTime ? '\n' + t('预约') + ' ' + fm.appointmentTime : ''}${fm.engineerName ? '\n' + t('工程师') + ' ' + fm.engineerName : ''}\n\n` + t('提交后会推送到 D365。'), t('提交建单'))) return;
      $('#co-ok', box).disabled = true; $('#co-ok', box).textContent = t('正在提交…');
      const res = await safe(() => api('udesk_create', fm));
      $('#co-ok', box).textContent = t('提交建单');
      if (!res) { $('#co-ok', box).disabled = false; return; }
      close();
      const nos = [res.svc, res.crm].filter(Boolean).join(' / ');
      toast(nos ? t('已建单：{{nos}}', {nos}) + ' ' + (res.imported ? t('已加入订单清单') : t('D365 推送后，下次同步会出现')) : t('已提交，Udesk 处理后下次同步会出现'));
      refreshView();
      if (res.order_id) openOrder(res.order_id);
    };
    $('#co-eq', box).focus();
  }, {sticky: true});
}

function updateBatch() {
  const n = S.selected ? S.selected.size : 0;
  $('#o-batch').hidden = !n;
  $('#o-batch').textContent = t('批量改派（{{n}}）', {n});
}

async function openOrder(id) {
  const o = id ? await safe(() => api('get_order', id)) : {status: '待处理', day: S.boot.today};
  if (!o) return;
  const d = $('#drawer');
  const fromD365 = !!o.d365_id;
  const lockStatus = fromD365 && S.boot.settings.d365_status_overrides_local;
  const st = S.boot.order_statuses.map(s => `<option value="${esc(s)}" ${s === o.status ? 'selected' : ''}>${esc(tt(s))}</option>`).join('');
  d.innerHTML = `
    <h2>${o.id ? `${t('订单')} <span class="mono">${esc(o.service_order_no || o.udesk_no || '#' + o.id)}</span>` : t('手工新增订单')}
      ${o.id ? `<span class="badge b-${esc(o.status)}">${esc(tt(o.status))}</span>` : ''}
      <span style="margin-left:auto"></span>
      ${fromD365 ? `<button id="od-word" title="${t('同 D365「服务完工」标签页的电子工单：按 D365 的模板生成，含现场照片')}">${ic('file-type-doc')}<span>${t('下载电子工单 (Word)')}</span></button>` : ''}
      ${o.d365_link ? `<button id="od-open">${ic('external-link')}${t('在 D365 打开')}</button>` : ''}
      <button class="icon subtle" id="od-close" title="${t('关闭')}">${ic('x')}</button></h2>
    ${o.search_only ? `<div class="check warn-box row"><span>${t('这单是从「查工单」打开的，没有进订单清单、排班和统计。在这单上做了 D365 操作后会自动加入。')}</span><button id="od-keep" style="margin-left:auto">${t('加入订单清单')}</button></div>` : ''}
    ${fromD365 ? d365ActionsHtml(o) + visitPlanHtml(o) +
      `<div class="card act nodes"><div class="row"><b>${t('节点时间')}</b><span class="muted small">${t('工程师在 App / D365 里每改一次状态记一条')}</span>
        <button class="link" id="od-nodes-refresh" style="margin-left:auto">${ic('refresh', 'sm')} ${t('从 D365 刷新')}</button></div><div id="od-nodes"></div></div>` +
      `<div class="card act progress"><div class="row"><b>${t('处理进度')}</b><span class="muted small">${t('工程师在 D365 / App 里填写，随同步更新')}</span></div><div id="od-progress"><div class="muted small">${t('读取中…')}</div></div></div>` +
      `<div class="card act files"><div class="row"><b>${t('附件照片')}</b><span class="muted small">${t('工程师在 App / D365 附件页上传的，点照片看大图')}</span>
        <button class="link" id="od-files-refresh" style="margin-left:auto">${ic('refresh', 'sm')} ${t('从 D365 刷新')}</button></div><div id="od-files"></div></div>` +
      `<div class="card act parts"><b>${t('配件')}</b><div id="od-parts"></div></div>` +
      `<div class="card act fees"><b>${t('其他费用')}</b><div id="od-fees"></div></div>` +
      `<div class="card act faults"><b>${t('故障代码')}</b><div id="od-faults"></div></div>` : ''}
    <div class="card">
    <b>${fromD365 ? `${t('本地记录')} <span class="muted small">${t('（只保存在软件里，不写回 D365）')}</span>` : t('订单信息')}</b>
    <form class="form" id="od-form" style="display:grid;gap:10px">
      <div class="two"><label>${t('日期')}<input name="day" type="date" value="${esc(o.day)}"></label>
        <label>${t('状态')}<select name="status" ${lockStatus ? `disabled title="${t('由 D365 同步')}"` : ''}>${st}</select></label></div>
      <div class="two"><label>${t('服务订单号')}<input name="service_order_no" value="${esc(o.service_order_no)}"></label>
        <label>${t('借料单号')}<input name="loan_no" value="${esc(o.loan_no)}"></label></div>
      <div class="two"><label>${t('客户')}<input name="customer" value="${esc(o.customer)}"></label>
        <label>${t('机器序列号')}<input name="serial" value="${esc(o.serial)}"></label></div>
      <label>${t('工程师')}<input name="engineer" value="${esc(o.engineer)}" ${fromD365 ? `disabled title="${t('由 D365 同步，改派请用上方「改派工程师」')}"` : ''}></label>
      <label>${t('问题')}<textarea name="problem" rows="3">${esc(o.problem)}</textarea></label>
      <label>${t('本地备注（原 Excel「处理进度」，只存在软件里）')}<textarea name="progress" rows="3">${esc(o.progress)}</textarea></label>
      <div class="row"><button class="primary" type="submit">${t('保存')}</button>
        ${o.id ? `<button type="button" class="danger" id="od-del">${t('删除')}</button>` : ''}</div>
    </form></div>
    ${o.d365_id ? `<div class="card"><b>${t('D365 信息')}</b><dl class="kv">${D365_INFO.map(([k, l]) =>
      `<dt>${t(l)}</dt><dd data-raw>${esc(o[k]) || '<span class="muted">—</span>'}</dd>`).join('')}</dl></div>` : ''}`;
  d.hidden = false;
  d.scrollTop = 0;
  $('#od-close').onclick = () => (d.hidden = true);
  if (o.search_only) $('#od-keep').onclick = () => safe(async () => { await api('keep_order', o.id); toast('已加入订单清单'); loadOrders(); openOrder(o.id); });
  if ($('#od-open')) $('#od-open').onclick = () => api('open_url', o.d365_link);
  if ($('#od-word')) $('#od-word').onclick = async () => {
    const b = $('#od-word');
    const label = $('span', b);
    b.disabled = true; label.textContent = t('正在生成电子工单…（照片多时要十几秒）');
    const r = await safe(() => api('order_word', o.id));
    b.disabled = false; label.textContent = t('下载电子工单 (Word)');
    if (r) saveFile(r);
  };
  S.curOrder = o;
  S.photoDrop = null;  // 附件读出来、确认能传照片后再打开
  $('#od-form').addEventListener('input', () => { $('#od-form').dataset.dirty = '1'; });
  if (fromD365) { loadOrderParts(o.id).then(() => autoRefreshOrder(o.id)); loadOrderNodes(o.id); loadOrderFiles(o.id); loadOrderFees(o.id); loadOrderFaults(o.id); }
  const reopen = () => { refreshView(); openOrder(o.id); };
  if ($('#od-plan-save')) $('#od-plan-save').onclick = () => safe(async () => {
    const day = $('#od-plan-day').value;
    if (!day) { toast('请先选择计划上门日期', true); return; }
    await api('set_plan', o.id, day, '上午');
    toast('计划上门已保存，排班表已更新'); reopen();
  });
  if ($('#od-plan-clear')) $('#od-plan-clear').onclick = () => safe(async () => {
    await api('set_plan', o.id, '', ''); toast('已清除计划，工单回到待排期'); reopen();
  });
  if ($('#od-assign')) $('#od-assign').onclick = () => assignDialog([o.id], reopen);
  if ($('#od-appt-save')) $('#od-appt-save').onclick = async () => {
    const v = $('#od-appt').value;
    if (!v) { toast('请先选择预约上门时间', true); return; }
    if (!await ask(t('把 D365 订单 {{no}} 的预约上门时间改为 {{time}}？', {no: o.service_order_no, time: v.replace('T', ' ')}), t('保存到 D365'))) return;
    const r = await safe(() => api('d365_set_appointment', o.id, v));
    if (r) { toast('预约时间已写入 D365，派单和排班已同步'); reopen(); }
  };
  $('#od-form').onsubmit = e => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    if (o.id) data.id = o.id;
    safe(async () => { await api('save_order', data); d.hidden = true; toast('已保存'); loadOrders(); });
  };
  if ($('#od-del')) $('#od-del').onclick = async () => {
    if (!await ask('删除这条订单？（D365 里的订单不受影响，下次同步若仍在范围内会重新出现）', '删除')) return;
    safe(async () => { await api('delete_order', o.id); d.hidden = true; loadOrders(); });
  };
}

// ======================= 查工单 =======================
// 按机台号或任意服务单号直接查 D365（全部来源、不限时间），按机台分组；点一行打开和订单清单一样的详情
const searchHint = () => `<div class="empty">${ic('search')}${t('输入机台号，看这台机下面所有服务单；也可以输入任意服务单号或 SVC 号。')}<br>${t('直接查 D365，不限来源和时间，不用先同步。')}</div>`;

function loadSearch() {
  if (!S.search) $('#f-out').innerHTML = searchHint();
  if (document.activeElement === document.body) $('#f-kw').focus();
}

async function runSearch() {
  const kw = $('#f-kw').value.trim();
  const out = $('#f-out');
  if (!kw) { S.search = null; out.innerHTML = searchHint(); return; }
  const token = S.searchToken = (S.searchToken || 0) + 1;
  if (!S.search || S.search.kw !== kw) out.innerHTML = `<div class="empty">${t('正在查 D365…（没有完全相同的号码时会按部分号码查，要等几秒）')}</div>`;
  const r = await safe(() => api('search_d365', kw));
  if (token !== S.searchToken) return;
  if (!r) { S.search = null; out.innerHTML = ''; return; }
  if (!r.ok) { S.search = null; out.innerHTML = `<div class="check"><span class="bad">${esc(r.message)}</span> ${t('请先点左下「同步 D365」登录。')}</div>`; return; }
  S.search = {kw, ...r};
  renderSearch();
}

function renderSearch() {
  const out = $('#f-out'), {kw, rows, exact} = S.search;
  if (!rows.length) { out.innerHTML = `<div class="empty">${ic('search')}${esc(t('D365 里没有找到「{{kw}}」。', {kw}))}</div>`; return; }
  const groups = new Map();
  rows.forEach(o => { const k = o.serial || t('（没有机台号）'); groups.has(k) ? groups.get(k).push(o) : groups.set(k, [o]); });
  const open = o => !['已完成', '已取消'].includes(o.status);
  out.innerHTML = (exact ? '' : `<div class="muted small" style="margin:0 0 8px">${esc(t('没有完全相同的号码，下面是包含「{{kw}}」的结果。', {kw}))}${rows.length >= 200 ? ' ' + t('只显示最新 200 单，请输入更完整的号码。') : ''}</div>`) +
    [...groups].map(([serial, list]) => `<div class="search-group">
      <div class="row"><b class="mono">${esc(serial)}</b><span class="muted">${esc(list[0].model)}</span>
        <span class="muted small">${t('共 {{n}} 单', {n: list.length})}${list.some(open) ? ` · <b>${t('未完成 {{n}} 单', {n: list.filter(open).length})}</b>` : ''}</span></div>
      <div class="table-wrap"><table class="grid"><thead><tr><th>${t('服务订单号')}</th><th>${t('来源')}</th><th>${t('客户')}</th><th>${t('问题')}</th><th>${t('工程师')}</th><th>${t('D365 状态')}</th><th>${t('现场完工')}</th><th>${t('服务网点')}</th></tr></thead><tbody>` +
      list.map(o => `<tr class="click" data-d365="${esc(o.d365_id)}">
        <td class="nowrap"><span class="mono"><b>${esc(o.service_order_no)}</b></span>${o.order_type ? `<span class="tag">${esc(o.order_type)}</span>` : ''}${o.in_list ? `<span class="tag">${t('在清单')}</span>` : ''}
          <div class="sub-line mono">${esc(o.udesk_no)}${o.udesk_no && o.day ? ' · ' : ''}${esc(o.day)}</div></td>
        <td class="nowrap">${esc(o.source)}</td><td class="cust"><div class="clamp" title="${esc(o.customer)}">${esc(o.customer)}</div></td>
        <td class="wrap"><div class="clamp" title="${esc(o.problem)}">${esc(o.problem)}</div></td><td class="nowrap">${esc(o.engineer)}</td>
        <td class="nowrap"><span class="badge b-${esc(o.status)}">${esc(o.d365_status)}</span></td>
        <td class="nowrap">${esc(o.complete_time)}</td><td class="nowrap">${esc(o.network)}</td></tr>`).join('') +
      '</tbody></table></div></div>').join('');
  $$('[data-d365]', out).forEach(tr => (tr.onclick = async () => {
    const id = await safe(() => api('open_d365_order', tr.dataset.d365));
    if (id) openOrder(id);
  }));
}

// ======================= 排班表 =======================
async function loadSchedule() {
  const start = $('#s-start').value, days = $('#s-days').value;
  const g = await safe(() => api('schedule', start, days));
  if (!g) return;
  S.grid = g;
  api('save_settings', {schedule_start: start, schedule_days: Number(days)});
  const head1 = g.dates.map(d => {
    const w = new Date(d + 'T00:00:00').getDay();
    return `<th class="day ${d === g.today ? 'today' : ''} ${w % 6 === 0 ? 'wkend' : ''}">${d.slice(5).replace('-', '/')}<small>${weekday(w)}</small></th>`;
  }).join('');
  const body = g.rows.map(r => `<tr><th class="name" title="${esc(r.name)}">${esc(r.name)}${r.active ? '' : `<span class="tag">${t('已停用')}</span>`}</th><td class="type">${esc(tt(r.type))}</td>` +
    g.dates.map(d => {
      const c = r.days[d];
      const cls = c.state !== 'normal' ? c.state : (c.raw ? 'st-' + c.raw : 'st-blank');
      const tip = (c.halves ? t('上午{{a}}、下午{{b}}', {a: tt(c.halves[0]), b: tt(c.halves[1])}) + '\n' : '') +
        (c.n ? t('当天已派 {{n}} 单', {n: c.n}) + (c.state === 'conflict' ? t('，但排班与派单冲突') : '') + '\n' +
        c.jobs.map(j => `${j.visit ? (j.visit.time ? j.visit.time + ' ' : '') + tt(j.visit.source) + ' ' : ''}${j.no || ''} ${j.customer || ''}` +
          `${j.d365_status ? ' (' + j.d365_status + ')' : ''}${j.risk && j.risk.level ? ' ⚠ ' + j.risk.text : ''}`).join('\n') : '');
      return `<td class="cell ${cls}" data-e="${r.id}" data-d="${d}" title="${esc(tip)}">
        ${esc(tt(c.raw || ''))}${c.n ? `<span class="n">${c.n}</span>` : ''}</td>`;
    }).join('') + '</tr>').join('');
  const foot = [['外勤可派人数', '外勤'], ['驻点在岗人数', '驻点']].map(([label, typ]) =>
    `<tr><th class="name">${t(label)}</th><td class="type"></td>` + g.dates.map(d => {
      const n = (g.day_totals[typ] || {})[d] ?? 0;
      return `<td class="${n === 0 ? 'z' : n === 1 ? 'o' : ''}">${n}</td>`;
    }).join('') + '</tr>').join('');
  $('#s-table').innerHTML = `<thead><tr><th class="name">${t('姓名')}</th><th class="type">${t('类型')}</th>${head1}</tr></thead>
    <tbody>${body}</tbody><tfoot>${foot}</tfoot>`;
  await loadPool();
}

// 待排期：定计划上门日期后进入排班表
async function loadPool() {
  const rows = await safe(() => api('unscheduled'));
  if (!rows) return;
  $('#s-pool').innerHTML = rows.length ? `<thead><tr><th>${t('预约截止')}</th><th style="width:230px">${t('计划上门')}</th><th>${t('服务订单号')}</th>
    <th>${t('客户')}</th><th>${t('工程师')}</th><th>${t('D365 状态')}</th><th>${t('问题')}</th></tr></thead><tbody>` + rows.map(o => `
    <tr data-pool="${o.id}"><td class="nowrap">${deadlineHtml(o)}${o.risk && o.risk.level ? `<div style="margin-top:3px">${riskBadge(o.risk)}</div>` : ''}</td>
      <td class="nowrap"><div class="row" style="flex-wrap:nowrap"><input type="date" data-pd value="${esc(S.boot.today)}" style="width:140px">
        <button class="primary" data-plan>${t('排期')}</button></div></td>
      <td class="nowrap click" data-order="${o.id}"><u class="mono">${esc(o.service_order_no)}</u><div class="sub-line mono">${esc(o.udesk_no)}</div></td>
      <td class="cust"><div class="clamp" title="${esc(o.customer)}">${esc(o.customer)}</div></td><td class="nowrap">${esc(o.engineer) || `<span class="muted">${t('未派工')}</span>`}</td>
      <td class="nowrap">${esc(o.d365_status)}</td><td class="wrap"><div class="clamp" title="${esc(o.problem)}">${esc(o.problem)}</div></td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('circle-check')}${t('没有待排期的工单')}</td></tr>`;
}

const refreshView = () => show(S.view);

function cellMenu(td, x, y) {
  const m = $('#menu');
  const colors = {空闲: '--s-free', 外出: '--s-out', 驻点: '--s-site', 休假: '--s-leave', 培训: '--s-train', 休息: '--s-rest'};
  const row = (S.grid?.rows || []).find(r => r.id === +td.dataset.e);
  const jobs = row ? row.days[td.dataset.d].jobs : [];
  m.innerHTML = (jobs.length ? `<div class="menu-head">${esc(t('{{name}} {{day}} 的工单', {name: row.name, day: td.dataset.d.slice(5)}))}</div>` +
    jobs.map(j => `<button class="job-btn" ${j.order_id ? `data-order="${j.order_id}"` : 'disabled'}>
      <b class="mono">${esc(j.no || t('无工单号'))}</b> ${esc(j.customer || '')}
      <span class="muted small">${j.visit ? esc((j.visit.time ? j.visit.time + ' ' : '') + tt(j.visit.source)) : ''} ${esc(j.d365_status || '')}
        ${j.risk && j.risk.level ? '· ⚠ ' + esc(j.risk.text) : ''}</span></button>`).join('') +
    `<div class="menu-head">${t('改排班状态')}</div>` : '') + S.boot.statuses.map(s => `<button data-v="${s}"><span class="sw" style="background:var(${colors[s]})"></span>${esc(tt(s))}</button>`).join('') +
    `<button data-v=""><span class="sw"></span>${t('清空')}</button>`;
  m.hidden = false;
  m.style.left = Math.min(x, innerWidth - 160) + 'px';
  m.style.top = Math.max(8, Math.min(y, innerHeight - m.offsetHeight - 8)) + 'px';
  m.onclick = e => {
    const b = e.target.closest('button'); if (!b) return;
    m.hidden = true;
    if (b.dataset.order) { openOrder(+b.dataset.order); return; }
    safe(async () => { await api('set_day', +td.dataset.e, td.dataset.d, b.dataset.v); loadSchedule(); });
  };
}

// ======================= 今日查询 =======================
// 统计卡片：标题、数字、单位（单位按语言写在 t() 里，如「{{n}} 人」）
const kpiHtml = (label, n, unitKey, {cls = '', attrs = '', extra = ''} = {}) =>
  `<div class="kpi ${cls}" ${attrs}><span class="muted">${label}</span><b>${n}</b><span>${unitKey ? esc(t(unitKey, {n}).replace(String(n), '').trim()) : ''}</span>${extra}</div>`;

async function loadToday() {
  const r = await safe(() => api('day_status', $('#t-day').value));
  if (!r) return;
  const zo = n => n === 0 ? 'z' : n === 1 ? 'o' : '';
  const rs = await api('risk_summary').catch(() => ({overdue: 0, soon: 0, plan_late: 0, unscheduled: 0}));
  const nRisk = rs.overdue + rs.soon + rs.plan_late;
  const look = `title="${t('点击查看')}"`;
  $('#t-kpis').innerHTML = kpiHtml(t('外勤可派'), r.field_available, '{{n}} 人', {cls: zo(r.field_available)}) +
    kpiHtml(t('驻点在岗'), r.site_on_duty, '{{n}} 人', {cls: zo(r.site_on_duty)}) +
    kpiHtml(t('当天上门'), r.orders.length, '{{n}} 单') +
    kpiHtml(t('超期风险'), nRisk, '{{n}} 单', {cls: 'click ' + (nRisk ? 'z' : ''), attrs: `data-goto="超期风险" ${look}`,
      extra: `<span class="muted small">${t('已超期 {{a}} · 即将 {{b}} · 计划晚 {{c}}', {a: rs.overdue, b: rs.soon, c: rs.plan_late})}</span>`}) +
    kpiHtml(t('待排期'), rs.unscheduled, '{{n}} 单', {cls: 'click ' + (rs.unscheduled ? 'o' : ''), attrs: `data-goto="待排期" ${look}`}) +
    kpiHtml(t('待归还借料'), rs.to_return, '{{n}} 张', {cls: 'click ' + (rs.to_return ? 'o' : ''), attrs: `data-goto-parts="1" ${look}`});
  $('#t-cards').innerHTML = r.rows.map(x => {
    const cls = x.status.startsWith('⚠') ? 'conflict' : x.day_count ? 'dispatched' : 'st-' + x.schedule;
    const status = x.status.startsWith('⚠') ? '⚠ ' + tt(x.status.replace(/^⚠\s*/, '')) : tt(x.status);
    return `<div class="eng-card">
      <div class="row"><b>${esc(x.name)}</b><span class="muted small">${esc(tt(x.type))}</span>
        <span class="badge ${cls}" style="margin-left:auto">${esc(status)}</span></div>
      <div class="muted small">${t('排班：{{s}} · 当天 {{n}} 单', {s: tt(x.schedule), n: x.day_count})}</div>
      ${x.jobs.length ? x.jobs.map(jobHtml).join('') : `<div class="muted small job-empty">${t('当天没有工单')}</div>`}
    </div>`;
  }).join('');
  $('#t-orders').innerHTML = r.orders.length ? `<thead><tr><th>${t('上门')}</th><th>${t('工程师')}</th><th>${t('服务订单号')}</th>
    <th>${t('客户')}</th><th>${t('问题')}</th><th>${t('D365 状态')}</th><th>${t('预约截止')}</th><th>${t('设备地址')}</th></tr></thead><tbody>` + r.orders.map(o => `
    <tr class="click" data-order="${o.id}"><td class="nowrap">${esc(o.visit.time || '')}<span class="tag src-${esc(o.visit.source)}">${esc(tt(o.visit.source))}</span></td>
      <td class="nowrap">${esc(o.engineer) || `<span class="muted">${t('未派工')}</span>`}${o.local ? `<span class="tag">${esc(o.local)}</span>` : ''}</td>
      <td class="nowrap"><span class="mono"><b>${esc(o.service_order_no)}</b></span>${o.order_type ? `<span class="tag">${esc(o.order_type)}</span>` : ''}<div class="sub-line mono">${esc(o.udesk_no)}</div></td>
      <td class="cust"><div class="clamp" title="${esc(o.customer)}">${esc(o.customer)}</div></td>
      <td class="wrap"><div class="clamp" title="${esc(o.problem)}">${esc(o.problem)}</div></td>
      <td><span class="badge b-${esc(o.status)}">${esc(o.d365_status || tt(o.status))}</span></td>
      <td class="nowrap">${deadlineHtml(o)}${o.risk && o.risk.level ? `<div style="margin-top:3px">${riskBadge(o.risk)}</div>` : ''}</td>
      <td class="wrap"><div class="clamp" title="${esc(o.address)}">${esc(o.address)}</div></td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('calendar-event')}${t('这一天没有上门的工单（没定计划的单在「排班表」下方的待排期列表里）')}</td></tr>`;
  await loadCreated();
}

// ======================= 维修三快（GSC 维修调度） =======================
// 直销 + 合资公司的单：顶部四个节点的单数 / 预警 / 超时，下面每单一行，超时的排最前
S.quick = {node: '', flag: ''};
const Q_FLAGS = [['', '全部'], ['over', '已超时'], ['warn', '预警'], ['ok', '正常']];
const qFlag = r => r.over ? 'over' : r.warn ? 'warn' : 'ok';

async function loadQuick() {
  $('#q-time').textContent = t('正在查 GSC…');
  const r = await safe(() => api('gsc_board'));
  $('#q-time').textContent = '';
  if (!r) return;
  if (r.need_login) {
    $('#q-nodes').innerHTML = $('#q-chips').innerHTML = $('#q-table').innerHTML = '';
    loginPrompt($('#q-login'), 'GSC', 'gsc_login', t('三一统一登录'), loadQuick);
    return;
  }
  $('#q-login').innerHTML = '';
  S.quickData = r;
  $('#q-time').textContent = t('{{time}} 更新 · 共 {{n}} 单', {time: r.checked, n: r.total});
  renderQuick();
}

function renderQuick() {
  const r = S.quickData, f = S.quick;
  $('#q-nodes').innerHTML = r.nodes.map(n => `<div class="q-node click ${f.node === n.key ? 'on' : ''}" data-node="${esc(n.key)}" title="${esc(t('只看{{name}}的单，再点一次取消', {name: tt(n.name)}))}">
    <div class="row"><b>${esc(tt(n.name))}</b><span class="q-count">${n.count}</span></div>
    <div class="row small"><span class="muted">${t('触发预警')} <b class="${n.warn ? 'warn' : ''}">${n.warn}</b></span>
      <span class="muted">${t('已超时')} <b class="${n.over ? 'bad' : ''}">${n.over}</b></span>
      ${n.key === 'completion' ? `<span class="muted">${t('暂停维修')} <b>${n.pause}</b></span>` : ''}</div></div>`).join('');
  const inNode = r.rows.filter(x => !f.node || x.node_key === f.node);  // 按节点代码：卡片「待完工」的单子上叫「待现场完工」
  $('#q-chips').innerHTML = Q_FLAGS.map(([k, label]) => `<button class="chip ${f.flag === k ? 'on' : ''}" data-flag="${k}">${t(label)} <b>${
    inNode.filter(x => !k || qFlag(x) === k).length}</b></button>`).join('');
  const rows = inNode.filter(x => !f.flag || qFlag(x) === f.flag);
  const left = x => `<span class="badge ${x.over ? 'risk-overdue' : x.warn ? 'risk-soon' : 'risk-pool'}" title="${x.over ? t('已超时') : x.warn ? t('已触发预警') : t('剩余时间')}">${
    esc(x.over ? t('超时 {{x}}', {x: gscDur(x.left)}) : x.warn ? t('预警 · 剩 {{x}}', {x: gscDur(x.left)}) : t('剩 {{x}}', {x: gscDur(x.left)}))}</span>`;
  $('#q-table').innerHTML = rows.length ? `<thead><tr><th>${t('订单编号')}</th><th>${t('当前节点')}</th><th>${t('剩余 / 超时')}</th><th>${t('订单状态')}</th><th>${t('工程师')}</th>
    <th>${t('客户')}</th><th>${t('设备')}</th><th>${t('召请类型')}</th><th>${t('创建时间')}</th><th>${t('借料 / 领料单')}</th></tr></thead><tbody>` + rows.map(x => `
    <tr class="click" data-q-open="${esc(x.d365_id)}" ${x.order_id ? `data-order="${x.order_id}"` : ''}>
      <td class="nowrap click"><u class="mono">${esc(x.order_no)}</u>${x.mode !== '直销' ? `<span class="tag">${esc(tt(x.mode))}</span>` : ''}</td>
      <td class="nowrap">${esc(tt(x.node))}</td><td class="nowrap">${left(x)}${x.explain ? `<div class="muted small wrap" data-raw>${esc(x.explain)}</div>` : ''}</td>
      <td class="nowrap">${esc(tt(x.status))}${x.pause ? `<div class="muted small">${esc(tt(x.pause))}</div>` : ''}</td>
      <td class="nowrap">${esc(x.engineer) || `<span class="muted">${t('未派工')}</span>`}</td>
      <td class="cust"><div class="clamp" title="${esc(x.customer)}">${esc(x.customer)}</div></td><td class="mono nowrap">${esc(x.equipment)}</td>
      <td class="nowrap">${esc(tt(x.summon))}<div class="muted small">${esc(tt(x.fault))}</div></td>
      <td class="nowrap">${esc(x.created.slice(5, 16))}</td>
      <td class="mono small">${x.materials.map(esc).join('<br>') || '<span class="muted">—</span>'}</td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('circle-check')}${r.rows.length ? t('没有符合条件的单') : t('GSC 维修调度里现在没有直销 / 合资公司的单')}</td></tr>`;
}

// GSC 的时长写成「3天2时5分10秒」，英文界面换成 3d 2h 5m（秒不显示）
function gscDur(s) {
  if (LANG === 'zh' || !s) return s;
  const m = String(s).match(/(?:(\d+)天)?(?:(\d+)时)?(?:(\d+)分)?(?:(\d+)秒)?/);
  if (!m || !m[0]) return s;
  const parts = [[m[1], 'd'], [m[2], 'h'], [m[3], 'm']].filter(([v]) => v && +v).map(([v, u]) => v + u);
  return parts.join(' ') || (m[4] ? m[4] + 's' : s);
}

// 按创建日期查工单：选中日期及之后创建的工单；表头下一行可按各列筛选（在本页内筛，不重新查询）
const C_COLS = [  // [字段, 列名, 筛选方式]
  ['day', '创建日期', 'select'], ['service_order_no', '服务订单号', 'text'], ['udesk_no', 'Udesk 工单号', 'text'],
  ['customer', '客户', 'text'], ['serial', '机器序列号', 'text'], ['problem', '问题', 'text'],
  ['engineer', '工程师', 'select'], ['status', '状态', 'select'], ['d365_status', 'D365 状态', 'select'],
  ['appointment', '预约上门', 'text']];
S.cRows = []; S.cFilter = {};
const cVal = (o, k) => k === 'engineer' ? (o.engineer || t('未派工')) : k === 'status' ? tt(o.status) : String(o[k] ?? '');

async function loadCreated() {
  const from = $('#c-from').value;
  if (!from) return;
  const r = await safe(() => api('orders_since', from, $('#c-status').value));
  if (!r) return;
  const hint = $('#c-hint');
  hint.hidden = !r.beyond_sync;
  if (r.beyond_sync) hint.innerHTML = `${esc(t('平时只同步最近的工单（{{d}} 起），更早创建的可能不全。', {d: r.synced_from}))}
    <button class="primary" id="c-pull">${esc(t('从 D365 拉取 {{d}} 起的工单', {d: from}))}</button>`;
  S.cRows = r.rows;
  const tb = $('#c-table');
  if (!r.rows.length) {
    tb.innerHTML = `<tr><td class="empty">${t('这个日期之后没有创建的工单')}</td></tr>`;
    $('#c-count').textContent = t('共 {{n}} 单', {n: 0});
    return;
  }
  // 下拉框的选项来自当前结果；之前选的值不在新结果里就清掉
  const opts = k => [...new Set(r.rows.map(o => cVal(o, k)).filter(Boolean))]
    .sort((a, b) => k === 'day' ? b.localeCompare(a) : a.localeCompare(b));
  for (const [k, , kind] of C_COLS) if (kind === 'select' && S.cFilter[k] && !opts(k).includes(S.cFilter[k])) delete S.cFilter[k];
  tb.innerHTML = `<thead><tr>${C_COLS.map(c => `<th>${t(c[1])}</th>`).join('')}</tr>
    <tr class="filters">${C_COLS.map(([k, label, kind]) => `<th>${kind === 'select'
      ? `<select data-cf="${k}"><option value="">${t('全部')}</option>${opts(k).map(v =>
          `<option ${S.cFilter[k] === v ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select>`
      : `<input type="search" data-cf="${k}" placeholder="${esc(t('筛选{{x}}', {x: t(label)}))}" value="${esc(S.cFilter[k] || '')}">`}</th>`).join('')}</tr>
    </thead><tbody></tbody>`;
  searchable(tb.tHead);
  tb.tHead.oninput = e => {
    const k = e.target.dataset.cf; if (!k) return;
    if (e.target.value.trim()) S.cFilter[k] = e.target.value; else delete S.cFilter[k];
    renderCreatedRows();
  };
  renderCreatedRows();
}

function renderCreatedRows() {
  const f = Object.entries(S.cFilter);
  // 文字筛选：不分大小写，空格分开的几个词都要出现；下拉筛选：完全相等
  const hit = o => f.every(([k, v]) => C_COLS.find(c => c[0] === k)[2] === 'select' ? cVal(o, k) === v
    : v.toLowerCase().split(/\s+/).filter(Boolean).every(w => cVal(o, k).toLowerCase().includes(w)));
  const rows = S.cRows.filter(hit);
  $('#c-count').innerHTML = f.length
    ? `${t('筛选出 {{n}} / {{total}} 单', {n: rows.length, total: S.cRows.length})} <button class="link" id="c-clear">${t('清除筛选')}</button>`
    : t('共 {{n}} 单', {n: S.cRows.length});
  if ($('#c-clear')) $('#c-clear').onclick = () => { S.cFilter = {}; loadCreated(); };
  $('#c-table').tBodies[0].innerHTML = rows.length ? rows.map(o => `<tr class="click" data-order="${o.id}">
      <td class="nowrap">${esc(o.day)}</td>
      <td class="mono nowrap">${esc(o.service_order_no)}${o.order_type ? `<span class="tag">${esc(o.order_type)}</span>` : ''}</td>
      <td class="mono nowrap">${esc(o.udesk_no)}</td><td class="cust"><div class="clamp" title="${esc(o.customer)}">${esc(o.customer)}</div></td><td class="mono">${esc(o.serial)}</td>
      <td class="wrap"><div class="clamp" title="${esc(o.problem)}">${esc(o.problem)}</div></td><td class="nowrap">${esc(o.engineer) || `<span class="muted">${t('未派工')}</span>`}</td>
      <td><span class="badge b-${esc(o.status)}">${esc(tt(o.status))}</span></td>
      <td class="nowrap">${esc(o.d365_status)}</td><td class="nowrap">${esc(o.appointment)}</td></tr>`).join('')
    : `<tr><td class="empty" colspan="${C_COLS.length}">${t('没有符合筛选条件的工单')}</td></tr>`;
}

// 一条派单（关联的 D365 工单）的小卡片，点击打开工单详情
function jobHtml(j) {
  const no = j.service_order_no || j.order_no;
  return `<div class="job ${j.order_id ? 'click' : ''}" ${j.order_id ? `data-order="${j.order_id}"` : ''}>
    <div class="row">
      ${j.visit ? `<span class="small">${esc(j.visit.time)}</span><span class="tag src-${esc(j.visit.source)}">${esc(tt(j.visit.source))}</span>` : ''}
      <b class="mono small">${esc(no) || t('无工单号')}</b>${j.udesk_no ? `<span class="mono muted small">${esc(j.udesk_no)}</span>` : ''}
      ${j.d365_status ? `<span class="badge b-${esc(j.order_status)}" style="margin-left:auto">${esc(j.d365_status)}</span>`
        : `<span class="tag" style="margin-left:auto">${j.source === 'd365' ? 'D365' : t('手工')}</span>`}</div>
    <div>${esc(j.customer)}</div>
    ${j.problem ? `<div class="muted small clip" title="${esc(j.problem)}">${esc(j.problem)}</div>` : ''}
    ${j.address ? `<div class="muted small clip" title="${esc(j.address)}">${ic('map-pin', 'sm')} ${esc(j.address)}</div>` : ''}
    ${j.appointment ? `<div class="small muted">${t('考核截止')} ${esc(j.appointment.slice(5))} ${riskBadge(j.risk)}</div>` : ''}
  </div>`;
}

// ======================= 配件（只读，来自 D365） =======================
// 这些工单状态下 D365 不允许再改配件消耗：已取消、提交审批、服务完工、远程完工、异常完工
const CONSUMPTION_LOCKED = [15, 105, 110, 130, 140];
// 这些工单状态下不能再加配件 / 申请借料：已取消、现场完工及之后
const PARTS_LOCKED = [15, 100, 105, 110, 130, 140];
const BORROW_STATES = ['需处理', '待归还', '归还被拒', '审批通过待退', '归还审批中', '借用中', '借料待提交', '借料审批中', '已用完', '已归还', '已取消', ''];
const stateBadge = s => `<span class="badge bs-${esc(s)}">${esc(tt(s))}</span>`;
const money = (v, cur) => `${esc(cur || '')}${Number(v || 0).toFixed(2)}`;
const qty = v => Number(v || 0) % 1 ? Number(v).toFixed(2) : String(Number(v || 0));

async function loadParts() {
  S.partsTab = S.partsTab || 'borrow';
  $$('#p-tabs [data-tab]').forEach(b => b.classList.toggle('on', b.dataset.tab === S.partsTab));
  $('#p-borrow').hidden = S.partsTab !== 'borrow';
  $('#p-charge').hidden = S.partsTab !== 'charge';
  $('#p-lookup').hidden = S.partsTab !== 'lookup';
  if (S.partsTab === 'lookup') { $('#lk-kw').focus(); return; }
  if (S.partsTab === 'borrow') return loadBorrows();
  const cur = $('#c2-eng').value;
  $('#c2-eng').innerHTML = `<option value="">${t('全部工程师')}</option>` + S.engineers.map(e => `<option>${esc(e.name)}</option>`).join('');
  $('#c2-eng').value = cur;
  searchable($('#c2-eng'));
  return loadCharges();
}

async function loadBorrows() {
  S.borrowState = S.borrowState ?? '需处理';
  const r = await safe(() => api('parts_borrows', S.borrowState));
  if (!r) return;
  const todo = (r.counts['待归还'] || 0) + (r.counts['归还被拒'] || 0);
  $('#b-chips').innerHTML = BORROW_STATES.map(s => {
    const n = s === '需处理' ? todo : s ? (r.counts[s] || 0) : Object.values(r.counts).reduce((a, b) => a + b, 0);
    return `<button class="chip ${s === S.borrowState ? 'on' : ''}" data-state="${esc(s)}">${esc(tt(s) || t('全部'))} <b>${n}</b></button>`;
  }).join('');
  $('#b-table').innerHTML = r.rows.length ? `<thead><tr><th>${t('状态')}</th><th>${t('借料单')}</th><th>${t('服务订单号')}</th><th>${t('客户')}</th><th>${t('工程师')}</th>
    <th>${t('借料时间')}</th><th>${t('配件（剩余 / 借出）')}</th><th>${t('归还单')}</th><th>${t('工单状态')}</th></tr></thead><tbody>` + r.rows.map(b => `
    <tr class="click" ${b.order_id ? `data-order="${b.order_id}"` : ''}>
      <td>${stateBadge(b.state)}</td>
      <td class="mono nowrap"><a class="lnk" data-link="${esc(b.d365_link)}">${esc(b.code)} ${ic('external-link', 'sm')}</a><div class="muted small">${esc(b.status)}${shipHtml(b)}</div>${erpHtml(b)}</td>
      <td class="nowrap"><span class="mono">${esc(b.service_order_no || '')}</span><div class="sub-line mono">${esc(b.udesk_no || '')}</div></td>
      <td class="cust"><div class="clamp" title="${esc(b.customer || '')}">${esc(b.customer || '')}</div></td><td class="nowrap">${esc(b.engineer || '')}</td>
      <td class="nowrap">${esc((b.created || '').slice(0, 10))}${b.days != null ? `<div class="muted small">${t('{{n}} 天前', {n: b.days})}</div>` : ''}</td>
      <td class="parts-cell">${b.parts.map(p => `<div class="part-line"><span><span class="mono small">${esc(p.part_no)}</span> ${esc(p.name)}${lineShipHtml(p, b)}</span>
        <span class="nowrap num"><b class="${p.remaining_qty > 0 ? 'warn' : 'muted'}">${qty(p.remaining_qty)}</b> / ${qty(p.quantity)}</span></div>`).join('') || '<span class="muted">—</span>'}</td>
      <td class="nowrap">${b.returns.map(x => `<div class="mono small">${esc(x.code)} <span class="muted">${esc(x.status)}</span></div>`).join('') || '<span class="muted">—</span>'}</td>
      <td class="nowrap">${esc(b.d365_status || tt(b.order_status) || '')}</td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('circle-check')}${S.borrowState === '需处理' ? t('没有需要处理的借料单') : t('没有记录')}<div class="small">${t('点左下「同步 D365」可刷新')}</div></td></tr>`;
}

async function loadCharges() {
  const r = await safe(() => api('parts_charges', $('#c2-from').value, $('#c2-to').value, $('#c2-eng').value, $('#c2-only').checked));
  if (!r) return;
  $('#c2-kpis').innerHTML = kpiHtml(t('收费金额合计'), money(r.total, r.currency), '') +
    kpiHtml(t('涉及工单'), r.orders, '{{n}} 单') + kpiHtml(t('配件行数'), r.rows.length, '{{n}} 行');
  $('#c2-table').innerHTML = r.rows.length ? `<thead><tr><th>${t('工单日期')}</th><th>${t('服务订单号')}</th><th>${t('客户')}</th><th>${t('工程师')}</th><th>${t('配件号')}</th><th>${t('名称')}</th>
    <th>${t('数量')}</th><th>${t('剩余')}</th><th>${t('单价')}</th><th>${t('折扣')}</th><th>${t('金额')}</th><th>${t('收费')}</th><th>${t('借料单')}</th></tr></thead><tbody>` + r.rows.map(p => `
    <tr class="click" ${p.order_id ? `data-order="${p.order_id}"` : ''}>
      <td class="nowrap">${esc(p.day || '')}</td><td class="mono nowrap">${esc(p.service_order_no || '')}</td><td class="cust"><div class="clamp" title="${esc(p.customer || '')}">${esc(p.customer || '')}</div></td>
      <td class="nowrap">${esc(p.engineer || '')}</td><td class="mono nowrap">${esc(p.part_no)}</td><td>${esc(p.name)}</td>
      <td class="num">${qty(p.quantity)}</td><td class="num">${qty(p.remaining_qty)}</td><td class="nowrap num">${money(p.price, r.currency)}</td>
      <td class="num">${qty(p.discount)}%</td><td class="nowrap num"><b>${esc(p.total_text || money(p.total, r.currency))}</b></td>
      <td>${p.is_charge ? `<span class="badge b-处理中">${t('收费')}</span>` : `<span class="muted">${t('否')}</span>`}</td>
      <td class="mono nowrap">${esc(p.material_code || '')}</td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('package')}${t('这段时间没有配件记录')}</td></tr>`;
}

// 借料邮件：借料单审批通过、拿到 ERP 号后，生成发给仓库的邮件（每位工程师一封），复制后粘贴到邮件里
const hasErp = b => b.sap_number && b.status_code !== 60;
// 借料单发货状态（D365「发货状态」：Not Shipped / Partially Shipped / Shipped）。还没审批通过或已取消的单不显示
const shipHtml = b => !b.shipment || [10, 20, 40, 60].includes(b.status_code) ? ''
  : `<span class="tag ship-${/^(shipped|已发货)$/i.test(b.shipment) ? 'ok' : 'wait'}" title="${t('D365 发货状态')}">${esc(b.shipment)}</span>`;

// 借料单部分发货时，每行配件发了没有（D365 每行的「发货数量」和确认数量比）：发全 / 发了一部分 / 还没发
const isPartial = m => !!m && !!m.shipment && !/^(shipped|已发货|not shipped|未发货)$/i.test(m.shipment) && ![10, 20, 40, 60].includes(m.status_code);
function lineShipHtml(p, m) {
  if (!isPartial(m)) return '';
  const sent = Number(p.shipped_qty || 0), need = Number(p.confirm_qty || p.quantity || 0);
  if (need > 0 && sent >= need) return ` <span class="tag ship-ok">${t('已发货')}</span>`;
  if (sent > 0) return ` <span class="tag ship-wait" title="${t('已发数量 / 确认数量')}">${esc(t('已发 {{s}}/{{n}}', {s: qty(sent), n: qty(need)}))}</span>`;
  return ` <span class="tag ship-wait">${t('未发货')}</span>`;
}

function borrowEmailText(eng, list) {
  return `Hi Team,\n\nPlease can you give these to ${eng}\n` +
    list.map(b => `${b.code}, ${b.sap_number}${b.serial ? ` (${b.serial})` : ''}`).join('\n') + '\n';
}

// 先选中界面上的文本框用 execCommand 复制（点击当下同步执行，Edge 应用窗口和 Mac 窗口都可用），不行再用 Clipboard API
async function copyText(ta) {
  ta.focus(); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  if (ok) return true;
  try { await navigator.clipboard.writeText(ta.value); return true; } catch (e) { return false; }
}

// list：可选的借料单（都已有 ERP 号）；checked：默认勾选的借料单 id
function borrowEmailDialog(list, checked) {
  const sel = new Set(checked);
  modal(`<h2>${t('借料邮件')}</h2>
    <p class="muted small" style="margin:0">${t('借料单审批通过、拿到 ERP 号后，把下面的内容复制到邮件里发给仓库。每位工程师一封，框里的内容可以直接改。')}</p>
    ${list.length > 1 ? `<div class="table-wrap" style="max-height:30vh"><table class="grid compact"><thead><tr><th></th><th>${t('借料单')}</th><th>${t('ERP 号')}</th>
      <th>${t('机器 SN')}</th><th>${t('工程师')}</th><th>${t('服务订单号')}</th><th>${t('审批通过')}</th></tr></thead><tbody>` + list.map(b => `<tr>
      <td><input type="checkbox" data-mid="${esc(b.id)}" ${sel.has(b.id) ? 'checked' : ''}></td>
      <td class="mono nowrap">${esc(b.code)}</td><td class="mono nowrap">${esc(b.sap_number)}</td><td class="mono nowrap">${esc(b.serial || '')}</td>
      <td class="nowrap">${esc(b.engineer || '')}</td><td class="mono nowrap">${esc(b.service_order_no || '')}</td>
      <td class="nowrap">${esc((b.approval_time || '').slice(0, 16))}</td></tr>`).join('') + '</tbody></table></div>' : ''}
    <div id="be-out" style="display:grid;gap:12px"></div>
    <div class="actions"><button data-close>${t('关闭')}</button></div>`, (box, close) => {
    $('[data-close]', box).onclick = close;
    const render = () => {
      const groups = new Map();
      list.filter(b => sel.has(b.id)).forEach(b => {
        const eng = b.engineer || '';
        if (!groups.has(eng)) groups.set(eng, []);
        groups.get(eng).push(b);
      });
      $('#be-out', box).innerHTML = groups.size ? [...groups].map(([eng, bs], i) => `<div>
        <div class="row"><b>${esc(eng || t('（没有工程师）'))}</b><span class="muted small">${t('{{n}} 张借料单', {n: bs.length})}</span>
          <button class="primary" data-copy="${i}" style="margin-left:auto">${ic('copy')}${t('复制')}</button></div>
        <textarea data-text="${i}" rows="${bs.length + 5}" style="width:100%;font-family:inherit">${esc(borrowEmailText(eng || 'the engineer', bs))}</textarea></div>`).join('')
        : `<div class="muted small">${t('勾选上面的借料单')}</div>`;
    };
    $('#be-out', box).onclick = async e => {
      const b = e.target.closest('[data-copy]'); if (!b) return;
      const ok = await copyText($(`[data-text="${b.dataset.copy}"]`, box));
      toast(ok ? t('已复制，粘贴到邮件里即可') : t('复制失败，请在框里全选后复制'), !ok);
    };
    box.addEventListener('change', e => {
      const c = e.target.closest('[data-mid]'); if (!c) return;
      c.checked ? sel.add(c.dataset.mid) : sel.delete(c.dataset.mid);
      render();
    });
    render();
  });
}

// 配件页「借料邮件」：最近 14 天审批通过、有 ERP 号的借料单，默认勾选今天通过的
async function openBorrowEmail() {
  const r = await safe(() => api('parts_borrows', ''));
  if (!r) return;
  const since = new Date(Date.now() - 14 * 864e5).toISOString().slice(0, 10);
  const list = r.rows.filter(b => hasErp(b) && (b.approval_time || b.created || '').slice(0, 10) >= since)
    .sort((a, b) => (b.approval_time || b.created || '').localeCompare(a.approval_time || a.created || ''));
  if (!list.length) { toast(t('最近 14 天没有拿到 ERP 号的借料单（先点「同步 D365」更新）'), true); return; }
  const today = S.boot.today;
  const checked = list.filter(b => (b.approval_time || '').startsWith(today)).map(b => b.id);
  borrowEmailDialog(list, checked.length ? checked : [list[0].id]);
}

// 配件库存 / 图片：库存来自 iWMS（英国各仓，英格兰配件库排第一），图片来自 SIS。两个系统各自登录，过期了在这里重新登录
function loginPrompt(el, what, apiName, hint, onDone) {
  el.innerHTML = `<div class="check warn-box">${esc(t('{{what}} 未登录或登录已过期（{{hint}}）。点「登录 {{what}}」会打开登录窗口，请在窗口里登录，登录后窗口会自动关闭。', {what, hint}))}</div>
    <div class="row"><button class="primary" data-login>${ic('login')}${esc(t('登录 {{what}}', {what}))}</button></div>`;
  $('[data-login]', el).onclick = async () => {
    const b = $('[data-login]', el);
    b.disabled = true; b.textContent = t('请在弹出的窗口里登录 {{what}}…', {what});
    const r = await safe(() => api(apiName));
    if (r && r.logged_in) { toast(t('{{what}} 已登录', {what}) + (r.expires ? t('（{{time}} 前有效）', {time: r.expires}) : '')); onDone(); }
    else { b.disabled = false; b.textContent = t('登录 {{what}}', {what}); }
  };
}

function stockHtml(r) {
  const ws = r.warehouses.filter(w => w.main || w.total > 0);
  if (!ws.some(w => w.total > 0)) return `<div class="muted">${esc(t('英国各仓都没有 {{no}} 的库存', {no: r.part_no}))}</div>`;
  return ws.map(w => `<div class="stock-wh ${w.main ? 'main' : ''}">
    <div class="row"><b>${esc(w.name)}</b>${w.total > 0
      ? `<span class="${w.available > 0 ? 'good' : 'warn'}">${t('可用')} <b>${qty(w.available)}</b> ${esc(w.unit)}</span>
         ${w.total !== w.available ? `<span class="muted small">${t('共 {{n}}（含收货 / 发货区或锁定）', {n: qty(w.total)})}</span>` : ''}`
      : `<span class="muted">${t('没有库存')}</span>`}</div>
    ${w.locations.length ? `<div class="locs">${w.locations.map(l => `<span class="loc ${l.store && !l.locked ? '' : 'muted'}" title="${esc(tt(l.type))}${l.received ? ' · ' + esc(t('收货 {{d}}', {d: l.received})) : ''}">
      ${t('库位')} <b class="mono">${esc(l.location)}</b> × ${qty(l.qty)}${l.store ? '' : ' · ' + esc(tt(l.type))}${l.locked ? ' · ' + t('锁定') : ''}</span>`).join('')}</div>` : ''}
  </div>`).join('');
}

// 选中配件时的一行库存摘要（英格兰配件库）
async function stockSummary(el, no) {
  el.innerHTML = `<span class="muted small">${t('正在查 iWMS 库存…')}</span>`;
  const r = await api('part_stock', no).catch(() => null);
  if (!el.isConnected) return;
  if (!r) { el.innerHTML = `<span class="muted small">${t('iWMS 库存没查到')}</span>`; return; }
  if (r.need_login) { el.innerHTML = `<span class="muted small">${t('iWMS 未登录：点「库存/图片」登录后可看库存')}</span>`; return; }
  const w = r.warehouses.find(x => x.main) || r.warehouses[0];
  const others = r.warehouses.filter(x => !x.main && x.available > 0);
  const sep = LANG === 'en' ? ', ' : '、';
  el.innerHTML = `<span class="small">${w ? `${esc(w.name)}: ${w.available > 0
    ? `<b class="good">${t('可用')} ${qty(w.available)} ${esc(w.unit)}</b> · ${t('库位')} ${w.locations.filter(l => l.store && !l.locked).map(l => `<b class="mono">${esc(l.location)}</b>`).join(sep)}`
    : `<b class="warn">${t('没有可用库存')}</b>`}` : ''}${others.length ? `<span class="muted"> · ${t('其它仓')}: ${others.map(x => `${esc(x.name)} ${qty(x.available)}`).join(sep)}</span>` : ''}</span>`;
}

// 配件价格（D365 Price Inquiry，英国销售组织、英镑）：客户组价、渠道价、价格类型价，过期 / 未生效的灰显
const PRICE_KIND = {1: '价格类型价', 2: '渠道价', 3: '客户组价'};
const priceText = p => `${p.price == null ? '—' : Number(p.price).toLocaleString(LANG === 'en' ? 'en-GB' : 'zh-CN', {style: 'currency', currency: p.currency || 'GBP'})}${p.unit ? ' / ' + (p.per && p.per !== 1 ? qty(p.per) + ' ' : '') + esc(p.unit) : ''}`;
function mainPrice(rows) { return (rows || []).find(p => p.valid) || null; }
function priceHtml(r) {
  if (!r.rows.length) return `<div class="muted">${t('D365 里这个配件没有英国销售价格')}</div>`;
  return `<table class="grid compact"><thead><tr><th>${t('价格')}</th><th>${t('类型')}</th><th>${t('适用')}</th><th>${t('有效期')}</th></tr></thead><tbody>
    ${r.rows.map(p => `<tr class="${p.valid ? '' : 'muted'}"><td class="nowrap"><b>${priceText(p)}</b></td>
      <td>${esc(t(PRICE_KIND[p.kind] || ''))}${p.tag ? ` <span class="muted small">${esc(p.tag)}</span>` : ''}</td>
      <td>${p.common ? t('所有客户') : esc([p.group && t('客户组 {{g}}', {g: p.group}), p.channel && t('渠道 {{c}}', {c: p.channel})].filter(Boolean).join(' · ')) || '—'}</td>
      <td class="small nowrap">${esc(p.start)} ~ ${p.end ? esc(p.end) : t('长期')}${p.valid ? '' : ' · ' + t('不在有效期内')}</td></tr>`).join('')}
    </tbody></table><div class="muted small">${t('同 D365「Price Inquiry」：英国销售组织，{{time}} 查询', {time: r.checked})}</div>`;
}

// 一个配件的价格（D365）、英国仓库存（iWMS）和图片（SIS），显示在 el 里。弹窗和「配件 → 查价格/库存/图片」共用
function partInfo(el, no) {
  el.innerHTML = `<div class="sec small">${t('价格')} <span class="muted">· D365</span></div><div data-pi-price></div>
    <div class="sec small">${t('英国仓库存')} <span class="muted">· iWMS</span></div><div data-pi-stock></div>
    <div class="sec small">${t('替代件')} <span class="muted">· SIS</span></div><div data-pi-repl></div>
    <div class="sec small">${t('图片')} <span class="muted">· SIS</span></div><div data-pi-ph></div>`;
  const sisAgain = () => { loadRepl(); loadPhotos(); };  // SIS 登录后替代件和图片一起重查
  const loadStock = async () => {
    const box = $('[data-pi-stock]', el);
    box.innerHTML = `<div class="empty">${t('正在查 iWMS…')}</div>`;
    const r = await safe(() => api('part_stock', no));
    if (!box.isConnected) return;
    if (!r) { box.innerHTML = `<div class="empty">${t('没查到，稍后再试')}</div>`; return; }
    if (r.need_login) { loginPrompt(box, 'iWMS', 'iwms_login', t('三一统一登录，约 24 小时有效'), loadStock); return; }
    box.innerHTML = stockHtml(r);
  };
  const loadPhotos = async () => {
    const body = $('[data-pi-ph]', el);
    body.innerHTML = `<div class="empty">${t('正在查 SIS…')}</div>`;
    const r = await safe(() => api('part_photos', no));
    if (!body.isConnected) return;
    if (!r) { body.innerHTML = `<div class="empty">${t('没查到，稍后再试')}</div>`; return; }
    if (r.need_login) { loginPrompt(body, 'SIS', 'sis_login', t('SIS 登录 12 小时有效'), sisAgain); return; }
    if (!r.photos.length) { body.innerHTML = `<div class="empty">${ic('photo')}${t('SIS 里这个配件没有图片')}</div>`; return; }
    let cur = 0;
    body.innerHTML = `<div class="ph-big" title="${t('点击放大查看')}"><img class="ph-img" alt="${esc(no)}"></div>
      ${r.photos.length > 1 ? `<div class="ph-thumbs">${r.photos.map((p, i) => `<img src="${esc(p.thumb)}" data-fallback="${esc(p.full)}" data-i="${i}" loading="lazy" alt="">`).join('')}</div>` : ''}
      <div class="row"><span class="muted small" data-ph-n></span><span class="muted small">${t('点图片可放大、拖动、旋转')}</span>
        <button class="link" data-ph-open style="margin-left:auto">${t('在浏览器打开原图')} ${ic('external-link', 'sm')}</button></div>`;
    const show = i => {
      cur = i;
      $('.ph-img', body).dataset.fallback = r.photos[i].full;
      $('.ph-img', body).src = r.photos[i].preview || r.photos[i].thumb;
      $$('.ph-thumbs img', body).forEach(x => x.classList.toggle('on', +x.dataset.i === i));
      $('[data-ph-n]', body).textContent = `${i + 1} / ${r.photos.length}`;
    };
    body.onclick = e => {
      const th = e.target.closest('[data-i]');
      if (th) show(+th.dataset.i); else if (e.target.classList.contains('ph-img')) viewPhotos(r.photos, cur, no);
    };
    $('[data-ph-open]', body).onclick = () => api('open_url', r.photos[cur].full);
    show(0);
  };
  const loadRepl = async () => {
    const box = $('[data-pi-repl]', el);
    box.innerHTML = `<div class="empty">${t('正在查 SIS 替代件…')}</div>`;
    const r = await safe(() => api('part_replacements', no));
    if (!box.isConnected) return;
    if (!r) { box.innerHTML = `<div class="empty">${t('没查到，稍后再试')}</div>`; return; }
    if (r.need_login) { loginPrompt(box, 'SIS', 'sis_login', t('SIS 登录 12 小时有效'), sisAgain); return; }
    replHtml(box, r.rows);
  };
  const loadPrice = async () => {
    const box = $('[data-pi-price]', el);
    box.innerHTML = `<div class="empty">${t('正在查 D365 价格…')}</div>`;
    let r = null, err = '';
    try { r = await api('part_prices', no); } catch (e) { err = e.message || String(e); }
    if (!box.isConnected) return;
    if (r && !r.need_login) { box.innerHTML = priceHtml(r); return; }
    box.innerHTML = `<div class="row"><span class="muted">${r ? t('D365 未登录：点左下角「同步 D365」登录后再查') : esc(t('价格没查到：{{e}}', {e: err}))}</span>
      <button class="link" data-again>${t('重查')}</button></div>`;
    $('[data-again]', box).onclick = loadPrice;
  };
  loadPrice();
  loadStock();
  loadRepl();
  loadPhotos();
}

// 替代件：每组写明替代成哪个物料号、数量、关系、方向、是否强制、适用的主机 / 产品组；每个替代件下面查英格兰配件库库存，
// 点物料号看它的完整库存和图片。名称 SIS 只有中文，D365 有英文名时一起显示
const REPL_DIR = {单向: '单向：可以用替代件代替这个配件，反过来不行', 双向: '双向：两个配件可以互相代替'};
function replHtml(box, rows) {
  if (!rows.length) { box.innerHTML = `<div class="muted">${t('SIS 里这个配件没有替代件')}</div>`; return; }
  const nos = [...new Set(rows.flatMap(g => g.parts.map(x => x.no)))];
  const sep = LANG === 'en' ? ', ' : '、';
  box.innerHTML = rows.map(g => `<div class="repl">
    ${g.parts.map(x => `<div class="row"><button class="link mono" data-repl-no="${esc(x.no)}" data-name="${esc(x.name)}" title="${t('看这个替代件的库存和图片')}">${esc(x.no)}</button>
      <span><span data-raw>${esc(x.name)}</span><span class="muted" data-repl-en="${esc(x.no)}"></span></span>${x.qty && x.qty !== '1' ? `<b>× ${esc(x.qty)}</b>` : ''}</div>`).join('')}
    <div class="row small"><span class="tag" style="margin:0">${esc(tt(g.relation || '替换'))}</span>
      ${g.direction ? `<span class="tag" title="${esc(t(REPL_DIR[g.direction] || ''))}">${esc(tt(g.direction))}</span>` : ''}
      ${g.forced ? `<span class="tag ship-wait" title="${t('SIS 标为强制替代')}">${t('强制替代')}</span>` : ''}
      <span class="muted" title="${esc(g.machines.join('\n'))}">${esc(g.scope.map(tt).join(' / '))}${g.machines.length ? ': ' + esc(g.machines.slice(0, 2).join(sep))
        + (g.machines.length > 2 ? ' ' + t('等 {{n}} 个', {n: g.machines.length}) : '') : ''}</span></div>
    ${g.parts.map(x => `<div data-repl-stock="${esc(x.no)}"></div>`).join('')}</div>`).join('');
  box.onclick = e => { const b = e.target.closest('[data-repl-no]'); if (b) partInfoDialog(b.dataset.replNo, b.dataset.name); };
  $$('[data-repl-stock]', box).forEach(x => stockSummary(x, x.dataset.replStock));
  api('part_names', nos).then(m => $$('[data-repl-en]', box).forEach(x => {
    if (m[x.dataset.replEn]) x.textContent = ' · ' + m[x.dataset.replEn];
  })).catch(() => {});
}

function partInfoDialog(no, name) {
  modal(`<h2>${LANG === 'en' ? 'Part' : '配件'} <span class="mono">${esc(no)}</span></h2>
    <div class="muted small">${esc(name || '')}</div>
    <div data-pi class="pi"></div>
    <div class="actions"><button data-close>${t('关闭')}</button></div>`, (box, close) => {
    $('[data-close]', box).onclick = close;
    partInfo($('[data-pi]', box), no);
  });
}

// 配件 → 查价格/库存：输入物料号或英文名称，先在 D365 物料主数据里找；输入的正好是完整物料号时直接显示。
// D365 没登录或没找到时，按输入的物料号直接查 iWMS 和 SIS（这两个系统不需要 D365）。
// 输入多个物料号（空格、逗号或换行隔开）时批量查，见 lookupBatch
function showPartInfo(no, name) {
  $$('#lk-list tr[data-no]').forEach(tr => tr.classList.toggle('sel', tr.dataset.no === no));
  const info = $('#lk-info');
  info.innerHTML = `<div class="row"><h2 style="margin:0">${LANG === 'en' ? 'Part' : '配件'} <span class="mono">${esc(no)}</span></h2><span class="muted">${esc(name || '')}</span></div>
    <div data-pi class="pi"></div>`;
  partInfo($('[data-pi]', info), no);
}

async function lookupPart() {
  const kw = $('#lk-kw').value.trim();
  if (kw.length < 2) { toast(t('至少输入 2 个字符'), true); return; }
  S.lookupKw = kw;
  // 好几个、每个都带数字的就当作物料号清单（英文名称里一般没有数字，如 Fuel Filter）
  const nos = [...new Set(kw.split(/[\s,，;；、]+/).filter(Boolean).map(x => x.toUpperCase()))];
  if (nos.length > 1 && nos.every(x => /\d/.test(x))) return lookupBatch(nos);
  const list = $('#lk-list'), info = $('#lk-info');
  list.innerHTML = `<div class="empty">${t('正在查 D365 物料…')}</div>`; info.innerHTML = '';
  let rows = null, err = '';
  try { rows = await api('search_parts', kw); } catch (e) { err = e.message || String(e); }
  if (S.lookupKw !== kw) return;  // 已经在查别的了
  const looksLikeNo = /\d/.test(kw) && !/\s/.test(kw);
  const exact = (rows || []).find(r => r.no.toUpperCase() === kw.toUpperCase());
  const pick = showPartInfo;
  list.innerHTML = rows && rows.length
    ? `<div class="table-wrap" style="max-height:30vh"><table class="grid compact"><thead><tr><th>${t('物料号')}</th><th>${t('名称')}</th><th></th></tr></thead><tbody>` +
      rows.map(r => `<tr data-no="${esc(r.no)}" data-name="${esc(r.name)}"><td class="mono">${esc(r.no)}</td><td>${esc(r.name)}</td>
        <td><button class="link">${t('查看价格和库存')}</button></td></tr>`).join('') + '</tbody></table></div>'
    : `<div class="muted small">${err ? esc(t('D365 物料没查成（{{err}}）', {err})) : t('D365 物料主数据里没有找到')} ${looksLikeNo ? t('下面直接按这个物料号查 iWMS 和 SIS。') : t('换个关键字试试。')}</div>`;
  list.onclick = e => { const tr = e.target.closest('tr[data-no]'); if (tr) pick(tr.dataset.no, tr.dataset.name); };
  if (exact) pick(exact.no, exact.name);
  else if (rows && rows.length === 1) pick(rows[0].no, rows[0].name);
  else if (looksLikeNo && !(rows && rows.length)) pick(kw.toUpperCase(), '');
}

// 批量查：每个物料号一行，英格兰配件库可用数量和库位、其它仓可用数量、图片；查到一个填一行。
// 同时只查 3 个（不占满到本地服务的连接）。iWMS / SIS 没登录时停下这一项，表格上方给登录按钮，登录后重查
const BATCH_MAX = 50;
async function lookupBatch(nos) {
  const list = $('#lk-list'), info = $('#lk-info'), key = S.lookupKw;
  info.innerHTML = '';
  if (nos.length > BATCH_MAX) { list.innerHTML = `<div class="check bad">${t('一次最多查 {{max}} 个物料号，这次有 {{n}} 个，请分几次查', {max: BATCH_MAX, n: nos.length})}</div>`; return; }
  const rows = nos.map(no => ({no, name: '', price: null, stock: null, repl: null, photos: null}));  // price / stock / repl / photos：null 在查，'login' 未登录，'err' 没查到
  list.innerHTML = `<div class="row"><span class="muted small" id="lk-prog"></span>
      <button id="lk-copy" style="margin-left:auto" disabled>${ic('copy')}${t('复制结果')}</button></div>
    <div id="lk-login-d365"></div><div id="lk-login-iwms"></div><div id="lk-login-sis"></div>
    <div class="table-wrap" style="max-height:52vh"><table class="grid compact"><thead><tr><th>${t('物料号')}</th><th>${t('名称')}</th><th>${t('价格')}</th>
      <th>${t('英格兰配件库可用')}</th><th>${t('库位')}</th><th>${t('其它仓可用')}</th><th>${t('替代件')}</th><th>${t('图片')}</th></tr></thead>
      <tbody>${nos.map((no, i) => `<tr data-no="${esc(no)}" data-k="${i}"></tr>`).join('')}</tbody></table></div>`;
  const main = r => r.stock.warehouses.find(w => w.main);
  const bins = w => w ? w.locations.filter(l => l.store && !l.locked).map(l => `${l.location}×${qty(l.qty)}`) : [];
  const others = r => r.stock.warehouses.filter(w => !w.main && w.available > 0).map(w => `${w.name} ${qty(w.available)}`);
  const repls = r => [...new Set(r.repl.flatMap(g => g.parts.map(x => x.no)))];
  const wait = v => v === null ? '<span class="muted">…</span>' : v === 'login' ? `<span class="muted">${t('未登录')}</span>` : `<span class="muted">${t('没查到')}</span>`;
  const sep = LANG === 'en' ? ', ' : '、';
  const draw = i => {
    const r = rows[i], tr = $(`#lk-list tr[data-k="${i}"]`);
    if (!tr) return;
    const ok = r.stock && typeof r.stock === 'object', w = ok && main(r);
    const ph = Array.isArray(r.photos) ? (r.photos.length
      ? `<img class="lk-thumb" src="${esc(r.photos[0].thumb)}" data-fallback="${esc(r.photos[0].full)}" loading="lazy" alt="">${r.photos.length > 1 ? ` <span class="muted small">${t('共 {{n}}', {n: r.photos.length})}</span>` : ''}`
      : `<span class="muted">${t('无')}</span>`) : wait(r.photos);
    const pr = Array.isArray(r.price) ? mainPrice(r.price) : null;
    tr.innerHTML = `<td class="mono">${esc(r.no)}</td><td>${esc(r.name)}</td>
      <td class="nowrap">${Array.isArray(r.price) ? (pr ? priceText(pr) : `<span class="muted">${t('无')}</span>`) : wait(r.price)}</td>
      <td>${ok ? (w && w.available > 0 ? `<b class="good">${qty(w.available)}</b> ${esc(w.unit)}` : '<b class="warn">0</b>') : wait(r.stock)}</td>
      <td class="mono small">${ok ? esc(bins(w).join(sep)) || '—' : ''}</td>
      <td class="small">${ok ? esc(others(r).join(sep)) || '—' : ''}</td>
      <td class="mono small">${Array.isArray(r.repl) ? esc(repls(r).join(sep)) || `<span class="muted">${t('无')}</span>` : wait(r.repl)}</td><td>${ph}</td>`;
  };
  rows.forEach((_, i) => draw(i));
  list.onclick = e => {
    if (e.target.closest('#lk-copy')) return copyBatch();
    const tr = e.target.closest('tr[data-no]'); if (tr) showPartInfo(tr.dataset.no, rows[+tr.dataset.k].name);
  };
  const copyBatch = async () => {
    const line = r => {
      const ok = r.stock && typeof r.stock === 'object', w = ok && main(r);
      const pr = Array.isArray(r.price) ? mainPrice(r.price) : null;
      return [r.no, r.name, pr ? pr.price : '', ok ? qty(w ? w.available : 0) : '', ok ? bins(w).join(' ') : '', ok ? others(r).join('; ') : '',
        Array.isArray(r.repl) ? repls(r).join(' ') : '', Array.isArray(r.photos) ? r.photos.length : ''].join('\t');
    };
    const ta = document.createElement('textarea');
    ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    ta.value = [['物料号', '名称', '价格（GBP）', '英格兰配件库可用', '库位', '其它仓可用', '替代件', '图片数'].map(x => t(x)).join('\t'), ...rows.map(line)].join('\n');
    document.body.appendChild(ta);
    const ok = await copyText(ta);
    ta.remove();
    toast(ok ? t('已复制 {{n}} 个配件的结果，可以粘贴到邮件或 Excel', {n: rows.length}) : t('复制失败，请手动选中表格复制'), !ok);
  };
  api('part_names', nos).then(m => {
    if (S.lookupKw !== key) return;
    rows.forEach((r, i) => { if (m[r.no]) { r.name = m[r.no]; draw(i); } });
  }).catch(() => {});
  // 逐个查库存和图片
  const login = {price: false, stock: false, repl: false, photos: false};
  const jobs = rows.flatMap((r, i) => [[i, 'price'], [i, 'stock'], [i, 'repl'], [i, 'photos']]);
  const API = {price: 'part_prices', stock: 'part_stock', repl: 'part_replacements', photos: 'part_photos'};
  const total = jobs.length;
  let done = 0;
  const prog = () => { const el = $('#lk-prog'); if (el) el.textContent = done < total ? t('正在查 {{n}} 个配件… {{p}}%', {n: nos.length, p: Math.round(done * 100 / total)}) : t('共 {{n}} 个配件，点一行看详细价格、库存和图片', {n: nos.length}); };
  prog();
  const worker = async () => {
    while (jobs.length && S.lookupKw === key) {
      const [i, kind] = jobs.shift(), r = rows[i];
      if (login[kind]) r[kind] = 'login';
      else {
        const res = await api(API[kind], r.no).catch(() => null);
        if (res && res.need_login) { login[kind] = true; r[kind] = 'login'; }
        else r[kind] = !res ? 'err' : kind === 'stock' ? res : kind === 'photos' ? res.photos : res.rows;
      }
      if (S.lookupKw !== key) return;
      done++; draw(i); prog();
    }
  };
  await Promise.all([worker(), worker(), worker()]);
  if (S.lookupKw !== key) return;
  done = total; prog();
  $('#lk-copy').disabled = false;
  const again = () => { if (S.lookupKw === key) lookupBatch(nos); };
  if (login.price) $('#lk-login-d365').innerHTML = `<div class="check warn-box">${t('D365 未登录，价格没查：点左下角「同步 D365」登录后再查')}</div>`;
  if (login.stock) loginPrompt($('#lk-login-iwms'), 'iWMS', 'iwms_login', t('三一统一登录，约 24 小时有效'), again);
  if (login.photos || login.repl) loginPrompt($('#lk-login-sis'), 'SIS', 'sis_login', t('SIS 登录 12 小时有效'), again);
}

// 缩小的配件图片（地址带 imageMogr2，由 SIS 的图片服务器缩小）万一打不开，就退回原图
document.addEventListener('error', e => {
  const i = e.target;
  if (i.tagName === 'IMG' && i.dataset.fallback && i.src !== i.dataset.fallback) i.src = i.dataset.fallback;
}, true);

// 全屏看原图（Viewer.js）：滚轮缩放、拖动、旋转，左右键切换，Esc 关闭
// retype：给了就在工具栏多一个「修改分类」，点了关掉大图、回调当前这张的序号
function viewPhotos(photos, index, no, retype) {
  const list = document.createElement('div');
  list.innerHTML = photos.map((p, i) => `<img src="${esc(p.thumb)}" data-full="${esc(p.full)}" alt="${esc(no)}  ${i + 1} / ${photos.length}${p.title ? '  ' + esc(p.title) : ''}">`).join('');
  const v = new Viewer(list, {
    url: 'data-full', zIndex: 80, title: [1, img => img.alt], navbar: photos.length > 1, hidden: () => v.destroy(),
    toolbar: {zoomIn: 1, zoomOut: 1, oneToOne: 1, reset: 1, prev: photos.length > 1, next: photos.length > 1, rotateLeft: 1, rotateRight: 1,
      ...(retype ? {retype: {show: 1, click: () => { const i = v.index; v.hide(); retype(i); }}} : {})},
    ready: () => { const b = $('.viewer-retype', v.viewer); if (b) b.textContent = t('修改分类'); },
  });
  v.view(index);
}

// 工单详情里的配件部分
// 添加配件：在 D365 物料主数据里搜物料号 / 名称，点「加入」放进待添加清单（可以换关键字多次搜），
// 填好数量后一次性新增到工单的服务配件里
// 批量的物料号清单：空格、逗号、换行隔开，数量写成「物料号*2」（也可以从 Excel 复制「物料号、数量」两列粘贴）。
// 好几个、每个都带数字的才当作清单（英文名称里一般没有数字，如 Fuel Filter）；不是清单返回 null。同一物料号数量相加
function parsePartList(text) {
  const items = String(text || '').split(/[\s,，;；、]+/).filter(Boolean).map(tok => {
    const m = tok.match(/^(.+?)[*×](\d+(?:\.\d+)?)$/);
    return m ? {no: m[1].toUpperCase(), qty: Number(m[2])} : {no: tok.toUpperCase(), qty: 1};
  });
  if (!items.length || !items.every(x => /\d/.test(x.no))) return null;
  if (items.length === 1 && !/[*×]/.test(text)) return null;  // 一个物料号、没写数量：按普通搜索（开头匹配）
  const merged = new Map();
  items.forEach(x => merged.set(x.no, (merged.get(x.no) || 0) + x.qty));
  return [...merged].map(([no, qty]) => ({no, qty}));
}

// 从 Excel 粘贴「物料号 ⇥ 数量」两列：换成「物料号*数量」，免得换行在单行输入框里被吞掉、数量被当成物料号
function pasteAsPartList(e) {
  const text = (e.clipboardData || window.clipboardData).getData('text');
  if (!/[\n\t]/.test(text)) return;
  e.preventDefault();
  const list = text.split(/\r?\n/).map(line => line.split('\t').map(x => x.trim()).filter(Boolean))
    .filter(c => c.length).map(([no, q]) => q && /^\d+(\.\d+)?$/.test(q) ? `${no}*${q}` : no);
  const el = e.target, v = el.value;
  el.value = (v.slice(0, el.selectionStart) + ' ' + list.join(' ') + ' ' + v.slice(el.selectionEnd)).trim();
}

function addPartDialog(oid) {
  modal(`<h2>添加配件</h2>
    <p class="muted small" style="margin:0">从 D365 物料主数据里查找。物料号按开头匹配（如 A8201），名称按包含匹配（英文，如 Filter）。可以换关键字多次搜索，把要的配件都加入下面的清单，再一起添加。添加后配件是「待申请」，再点「申请借料」生成借料单。</p>
    <p class="muted small" style="margin:0">${t('批量加：输入多个完整物料号（空格或逗号隔开），数量写成「物料号*2」，按搜索后直接加进清单；也可以从 Excel 复制「物料号、数量」两列粘贴进来。')}</p>
    <div class="row"><input id="ap-kw" placeholder="${t('物料号或名称；多个物料号可批量加，如 A820101*2 B222100000640')}" style="flex:1"><button id="ap-go">搜索</button></div>
    <div id="ap-msg"></div>
    <div id="ap-list" class="table-wrap" style="max-height:34vh;min-height:80px"><div class="empty">输入物料号或名称后搜索</div></div>
    <div class="sec small">待添加 <span class="muted" id="ap-n">· 还没选</span></div>
    <div id="ap-cart"></div>
    <div class="actions"><button data-close>取消</button><button class="primary" id="ap-ok" disabled>添加到 D365 工单</button></div>`, (box, close) => {
    let rows = [];
    const cart = [];  // [{part: {id, no, name}, qty}]
    const inCart = id => cart.findIndex(c => c.part.id === id);
    $('[data-close]', box).onclick = close;
    const renderRows = () => {
      $('#ap-list', box).innerHTML = rows.length ? `<table class="grid compact"><thead><tr><th>物料号</th><th>名称</th><th></th></tr></thead><tbody>` +
        rows.map((r, i) => `<tr><td class="mono">${esc(r.no)}</td><td>${esc(r.name)}</td>
          <td class="nowrap"><button class="link" data-ph="${i}">库存/图片</button> ${inCart(r.id) >= 0
            ? '<span class="muted small">已加入</span>' : `<button class="link" data-i="${i}">加入</button>`}</td></tr>`).join('') + '</tbody></table>'
        : '<div class="empty">没有找到，换个关键字试试</div>';
    };
    const renderCart = () => {
      $('#ap-n', box).textContent = cart.length ? '· ' + t('{{n}} 个', {n: cart.length}) : '· ' + t('还没选');
      $('#ap-ok', box).disabled = !cart.length;
      $('#ap-ok', box).textContent = cart.length > 1 ? t('添加 {{n}} 个配件到 D365 工单', {n: cart.length}) : t('添加到 D365 工单');
      const el = $('#ap-cart', box);
      if (!cart.length) { el.innerHTML = '<div class="empty">在上面的搜索结果里点「加入」</div>'; return; }
      el.innerHTML = `<table class="grid compact"><thead><tr><th>物料号</th><th>名称 / 英格兰配件库</th><th>数量</th><th></th></tr></thead><tbody>` +
        cart.map((c, i) => `<tr><td class="mono">${esc(c.part.no)}</td>
          <td>${esc(c.part.name)} <button class="link" data-cph="${i}">库存/图片</button><div data-stock="${i}"></div></td>
          <td><input type="number" min="1" step="1" value="${c.qty}" data-q="${i}" style="width:70px"></td>
          <td><button class="link" data-rm="${i}" title="从清单移除">移除</button></td></tr>`).join('') + '</tbody></table>';
      cart.forEach((c, i) => {  // 每个配件只查一次库存，清单变动时用查过的结果
        const s = $(`[data-stock="${i}"]`, el);
        if (c.stock) s.innerHTML = c.stock; else stockSummary(s, c.part.no).then(() => { if (s.isConnected) c.stock = s.innerHTML; });
      });
    };
    const load = async () => {
      const kw = $('#ap-kw', box).value.trim();
      if (kw.length < 2) { toast(t('至少输入 2 个字符'), true); return; }
      $('#ap-msg', box).innerHTML = '';
      $('#ap-list', box).innerHTML = `<div class="empty">${t('正在查 D365…')}</div>`;
      const list = parsePartList(kw);
      if (list) return loadBatch(list);
      rows = await safe(() => api('search_parts', kw)) || [];
      renderRows();
    };
    // 批量加：按完整物料号查，查到的直接加进清单（已在清单里的数量相加），没查到的列出来
    const loadBatch = async list => {
      const r = await safe(() => api('find_parts', list.map(x => x.no)));
      if (!r) { renderRows(); return; }
      const qtyOf = no => list.find(x => x.no === no.toUpperCase()).qty;
      r.found.forEach(p => {
        const i = inCart(p.id);
        if (i >= 0) cart[i].qty += qtyOf(p.no); else cart.push({part: p, qty: qtyOf(p.no)});
      });
      rows = r.found;
      renderRows(); renderCart();
      $('#ap-msg', box).innerHTML = (r.found.length ? `<div class="check"><span class="ok">${esc(t('已加入清单 {{n}} 个配件', {n: r.found.length}))}</span> ${t('核对数量后点下面的「添加到 D365 工单」。')}</div>` : '') +
        (r.missing.length ? `<div class="check bad" style="margin-top:6px">${esc(t('D365 物料主数据里没有这些物料号：{{x}}', {x: r.missing.join(LANG === 'en' ? ', ' : '、')}))}</div>` : '');
      if (r.found.length) $('#ap-kw', box).value = '';
    };
    $('#ap-kw', box).addEventListener('paste', pasteAsPartList);
    $('#ap-go', box).onclick = load;
    $('#ap-kw', box).onkeydown = e => { if (e.key === 'Enter') load(); };
    $('#ap-list', box).onclick = e => {
      const ph = e.target.closest('[data-ph]');
      if (ph) { const r = rows[+ph.dataset.ph]; partInfoDialog(r.no, r.name); return; }
      const b = e.target.closest('[data-i]'); if (!b) return;
      const r = rows[+b.dataset.i];
      if (inCart(r.id) < 0) cart.push({part: r, qty: 1});
      renderRows(); renderCart();
      const q = $(`[data-q="${inCart(r.id)}"]`, box); q.focus(); q.select();
    };
    $('#ap-cart', box).oninput = e => { const q = e.target.dataset.q; if (q != null) cart[+q].qty = Number(e.target.value); };
    $('#ap-cart', box).onclick = e => {
      const ph = e.target.closest('[data-cph]');
      if (ph) { const c = cart[+ph.dataset.cph]; partInfoDialog(c.part.no, c.part.name); return; }
      const rm = e.target.closest('[data-rm]'); if (!rm) return;
      cart.splice(+rm.dataset.rm, 1);
      renderRows(); renderCart();
    };
    // 数量框里按回车回到搜索框，方便接着搜下一个
    $('#ap-cart', box).onkeydown = e => { if (e.key === 'Enter' && e.target.dataset.q != null) { $('#ap-kw', box).focus(); $('#ap-kw', box).select(); } };
    $('#ap-ok', box).onclick = async () => {
      const bad = cart.find(c => !(c.qty > 0));
      if (bad) { toast(t('{{no}} 的数量要大于 0', {no: bad.part.no}), true); return; }
      $('#ap-ok', box).disabled = true; $('#ap-ok', box).textContent = t('正在添加…');
      const res = await safe(() => api('add_order_parts', oid, cart.map(c => ({part: c.part, qty: c.qty}))));
      if (!res) { renderCart(); return; }
      if (res.added.length) loadOrderParts(oid);
      if (!res.failed.length) {
        close();
        toast(res.added.length === 1 ? t('已添加到 D365：{{x}}', {x: `${res.added[0].no} ${res.added[0].name} × ${res.added[0].qty}`})
          : t('已添加 {{n}} 个配件到 D365：{{x}}', {n: res.added.length, x: res.added.map(a => `${a.no} × ${a.qty}`).join(', ')}));
        return;
      }
      // 部分失败：加上的从清单去掉，失败的留着可以重试
      const ok = new Set(res.added.map(a => a.id));
      cart.splice(0, cart.length, ...cart.filter(c => !ok.has(c.part.id)));
      renderRows(); renderCart();
      toast((res.added.length ? t('已添加 {{n}} 个；', {n: res.added.length}) : '') + t('{{n}} 个没加上：', {n: res.failed.length}) +
        res.failed.map(f => `${f.no} (${f.error})`).join('; '), true);
    };
    renderCart();
    $('#ap-kw', box).focus();
  }, {sticky: true});
}

// 申请借料：同 D365 工单上的「申请备件」。先检查（状态、超期未核销等）并核对收货信息，再生成借料单
// only：只预选这几个配件（如「重新申请」时只勾那一个），不给就全选
function applyDialog(oid, only) {
  modal(`<h2>申请借料</h2><div id="aa-body"><div class="empty">正在检查…</div></div>
    <div class="actions"><button data-close>取消</button><button class="primary" id="aa-ok" disabled>申请借料</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const c0 = await safe(() => api('apply_check', oid));
    if (!c0) { close(); return; }
    const picked = new Set(c0.pending.map(p => p.id).filter(id => !only || only.includes(id)));  // 默认全选；重新检查后保留勾选
    const opts = (list, cur) => `<option value="">${t('不填')}</option>` + list.map(o => `<option value="${o.value}" ${o.value === cur ? 'selected' : ''}>${esc(o.label)}</option>`).join('');
    const render = c => {
    // 已经填的收货信息在重新检查后保留
    const keep = id => $(id, box) ? $(id, box).value : null;
    const rc = keep('#aa-rc') ?? c.receiver, ph = keep('#aa-ph') ?? c.phone, ad = keep('#aa-ad') ?? c.address;
    const f = c.fault;
    $('#aa-body', box).innerHTML = `
      ${c.blockers.length ? `<div class="check bad">${c.blockers.map(esc).join('<br>')}</div>` : ''}
      ${f ? `<div class="card act" style="padding:10px 12px">
        <div class="row"><b>改为「存在故障」</b><span class="muted small">D365 要求工单「是否存在故障」为是才能申请备件；改了会写回 D365 工单</span></div>
        <div class="form two">
          <label>故障级别（选填）<select id="aa-fl">${opts(f.levels, f.level)}</select></label>
          <label>故障优先级（选填）<select id="aa-fp">${opts(f.priorities, f.priority)}</select></label>
          <label>故障确认时间（选填）<input id="aa-ft" type="datetime-local" value="${esc((f.confirm_time || '').replace(' ', 'T'))}"></label>
          <label>&nbsp;<button class="primary" id="aa-fault">改为存在故障</button></label>
        </div></div>` : ''}
      ${(c.warnings || []).length ? `<div class="check warn-box">${c.warnings.map(esc).join('<br>')}</div>` : ''}
      <div class="sec small">这次申请的配件 <span class="muted" id="aa-n"></span></div>
      ${c.pending.length ? `<table class="grid compact"><thead><tr><th><input type="checkbox" id="aa-all" title="全选 / 全不选"></th><th>物料号</th><th>名称</th><th>数量</th></tr></thead><tbody>` +
        c.pending.map(p => `<tr><td><input type="checkbox" class="aa-pk" value="${esc(p.id)}" ${picked.has(p.id) ? 'checked' : ''}></td>
          <td class="mono">${esc(p.part_no)}</td><td>${esc(p.name)}</td><td>${qty(p.quantity)}</td></tr>`).join('') + '</tbody></table>'
        : '<div class="muted small">没有</div>'}
      <p class="muted small" style="margin:0" id="aa-pk-hint"></p>
      <div class="sec small">收货信息（写在 D365 工单上，申请必填）</div>
      <div class="form">
        <label>收货人<input id="aa-rc" value="${esc(rc)}"></label>
        <label>收货电话<input id="aa-ph" value="${esc(ph)}"></label>
        <label>收货地址<textarea id="aa-ad" rows="3">${esc(ad)}</textarea></label>
      </div>
      <p class="muted small" style="margin:0">确认后调用 D365「申请备件」，生成「向子公司借料」单（已创建状态），之后在配件区点「提交审批」。</p>`;
    const sync = () => {
      const n = $$('.aa-pk:checked', box).length, all = c.pending.length;
      picked.clear(); $$('.aa-pk:checked', box).forEach(x => picked.add(x.value));
      if ($('#aa-all', box)) { $('#aa-all', box).checked = n === all; $('#aa-all', box).indeterminate = n > 0 && n < all; }
      $('#aa-n', box).textContent = t('（勾选 {{n}} / {{all}} 个待申请的）', {n, all});
      $('#aa-pk-hint', box).textContent = n && n < all
        ? t('D365 的申请备件会把全部待申请配件放进新借料单，软件会随后把没勾选的 {{n}} 个移出，它们仍是「待申请」，以后可以再申请。', {n: all - n}) : '';
      $('#aa-ok', box).disabled = !!c.blockers.length || !n;
      $('#aa-ok', box).textContent = n && n < all ? t('申请借料（{{n}} 个）', {n}) : t('申请借料');
    };
    if ($('#aa-all', box)) $('#aa-all', box).onchange = e => { $$('.aa-pk', box).forEach(x => (x.checked = e.target.checked)); sync(); };
    $$('.aa-pk', box).forEach(x => (x.onchange = sync));
    sync();
    if ($('#aa-fault', box)) $('#aa-fault', box).onclick = async () => {
      if (!await ask(t('把这张工单的「是否存在故障」改为「是」，写回 D365？'), t('改为存在故障'))) return;
      $('#aa-fault', box).disabled = true;
      const nc = await safe(() => api('set_existfault', oid, {level: $('#aa-fl', box).value, priority: $('#aa-fp', box).value, confirm_time: $('#aa-ft', box).value}));
      if (!nc) { $('#aa-fault', box).disabled = false; return; }
      toast(t('已写回 D365：工单改为存在故障'));
      render(nc);
    };
    };
    render(c0);
    $('#aa-ok', box).onclick = async () => {
      const receiver = {receiver: $('#aa-rc', box).value, phone: $('#aa-ph', box).value, address: $('#aa-ad', box).value};
      const miss = [['收货人', 'receiver'], ['收货电话', 'phone'], ['收货地址', 'address']].filter(([, k]) => !receiver[k].trim()).map(x => t(x[0]));
      if (miss.length) { toast(t('请先填写{{x}}', {x: miss.join(LANG === 'en' ? ', ' : '、')}), true); return; }
      $('#aa-ok', box).disabled = true; $('#aa-ok', box).textContent = t('正在提交 D365…');
      const res = await safe(() => api('apply_parts', oid, receiver, [...picked]));
      if (!res) { $('#aa-ok', box).disabled = false; $('#aa-ok', box).textContent = t('申请借料'); return; }
      close();
      await loadOrderParts(oid);
      if (res.release_failed.length) {
        // 借料单已生成，但有没勾选的配件没能移出：提交审批前要处理，否则会一起借出
        await new Promise(done => modal(`<h2>${esc(t('借料单 {{code}} 已生成，但有配件没能移出', {code: res.material.code || ''}))}</h2>
          <div class="check bad">${t('这些没勾选的配件还在借料单上：')}<br>${res.release_failed.map(esc).join('<br>')}</div>
          <p>${t('提交审批前，请在工单详情的配件表里点它们旁边的「移出」再试，或到 D365 借料单里移除；否则会和勾选的配件一起借出。')}</p>
          <div class="actions"><button class="primary" data-close>${t('知道了')}</button></div>`,
          (b, c) => { $('[data-close]', b).onclick = () => { c(); done(); }; }, {sticky: true}));
      } else {
        toast(t('已在 D365 生成借料单 {{code}}。', {code: res.material.code || ''}) + (res.released.length ? ' ' + t('没勾选的 {{n}} 个配件已移出、仍是待申请。', {n: res.released.length}) : '') + ' ' + t('请核对借料单信息后提交审批。'));
      }
      materialDialog(oid, res.material.id);
    };
  }, {sticky: true});
}

// 配件核销：列表来自 D365（Service_GetServicePartListApi），勾选后免费核销 / 报单核销
function writeoffDialog(oid) {
  modal(`<h2>配件核销</h2><div id="wo-body"><div class="empty">正在从 D365 读取可核销的配件…</div></div>
    <div class="actions" id="wo-actions"><button data-close>关闭</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const r = await safe(() => api('writeoff_list', oid));
    if (!r) { close(); return; }
    if (r.blocker || !r.items.length) {
      $('#wo-body', box).innerHTML = `<div class="check ${r.blocker ? 'bad' : ''}">${esc(r.blocker || t('D365 里这单没有可核销的配件（已核销过，或借料还没发货 / 没有消耗）'))}</div>`;
      return;
    }
    $('#wo-body', box).innerHTML = `<p class="muted small" style="margin:0">勾选要核销的配件。英国这边一般用「免费核销」；核销后 D365 生成核销单并同步 ERP。</p>
      <table class="grid compact"><thead><tr><th><input type="checkbox" id="wo-all" checked></th><th>行号</th><th>配件号</th><th>名称</th><th>消耗数量</th></tr></thead><tbody>` +
      r.items.map(x => `<tr><td><input type="checkbox" class="wo-ck" value="${esc(x.id)}" checked></td><td class="mono">${esc(x.line)}</td>
        <td class="mono">${esc(x.part_no)}</td><td>${esc(x.name)}</td><td>${esc(x.qty)}</td></tr>`).join('') + '</tbody></table>';
    $('#wo-actions', box).innerHTML = `<button data-close>取消</button><button id="wo-report">报单核销</button><button class="primary" id="wo-free">免费核销</button>`;
    $('[data-close]', box).onclick = close;
    $('#wo-all', box).onchange = e => $$('.wo-ck', box).forEach(c => (c.checked = e.target.checked));
    const go = async (kind, label) => {
      const ids = $$('.wo-ck:checked', box).map(c => c.value);
      if (!ids.length) { toast(t('请选择要核销的配件'), true); return; }
      if (!await ask(t('把选中的 {{n}} 个配件在 D365 里做「{{label}}」？', {n: ids.length, label}) + '\n' + t('核销后不能再改这些配件的消耗。'), label)) return;
      const res = await safe(() => api('writeoff_parts', oid, ids, kind));
      if (!res) return;
      close(); toast(t('{{label}}：{{n}} 个配件，D365 已生成核销单', {label, n: res.written_off}));
      loadOrderParts(oid); if (S.view === 'parts') loadParts();
    };
    $('#wo-free', box).onclick = () => go(1, t('免费核销'));
    $('#wo-report', box).onclick = () => go(2, t('报单核销'));
  }, {sticky: true});
}

// 借料单的 ERP 信息：审批后同步 ERP 得到 ERP 文档编号
const erpHtml = m => m.sap_number ? `<div class="small">ERP <b class="mono">${esc(m.sap_number)}</b>${m.erp_status && m.erp_status !== '同步成功' ? ` <span class="muted">${esc(tt(m.erp_status))}</span>` : ''}</div>`
  : m.erp_status && [20, 30, 50].includes(m.status_code) ? `<div class="small muted">ERP ${esc(tt(m.erp_status))}${m.erp_message ? `: <span data-raw>${esc(m.erp_message.slice(0, 80))}</span>` : ''}</div>` : '';

// 已有的借料单变更单（BCG，含已完成 / 已取消）：状态、审批、原因、标了删除 / 调减的行
const CHANGE_BADGE = {10: '<span class="badge b-待处理">', 20: '<span class="badge b-处理中">', 30: '<span class="badge bs-已用完">'};
function changeHtml(c) {
  const lines = c.lines.map(l => `<div class="small"><span class="tag">${l.type_code === 2 ? t('删除') : t('调减')}</span>
    <span class="mono">${esc(l.line)} ${esc(l.part_no)}</span> ${esc(l.name)} · ${l.type_code === 2
      ? t('原数量 {{n}}', {n: qty(l.qty)}) : t('原数量 {{n}}，当前数量 {{m}}', {n: qty(l.qty), m: qty(l.new_qty)})}</div>`).join('');
  return `<div class="mc-hist"><div class="row">
      ${CHANGE_BADGE[c.status_code] || '<span class="badge">'}${esc(tt(c.status || ''))}</span>
      <a class="lnk mono" data-open="${esc(c.d365_link || '')}">${esc(c.no)} ${ic('external-link', 'sm')}</a>
      ${c.scrap ? `<span class="tag warn">${t('作废整张借料单')}</span>` : ''}
      <span class="muted small">${t('借料单')} <span class="mono">${esc(c.material_code)}</span>${c.approval ? ' · ' + esc(tt(c.approval)) : ''}${c.sync_status ? ' · ' + esc(tt(c.sync_status)) : ''} · ${esc(c.created)}${c.owner ? ' · ' + esc(c.owner) : ''}</span></div>
    ${c.reason ? `<div class="small"><span class="muted">${t('变更原因')}:</span> <span data-raw>${esc(c.reason)}</span></div>` : ''}
    ${lines || (c.scrap ? '' : `<div class="small muted">${t('没有标删除或调减的行')}</div>`)}</div>`;
}

// 借料单变更：删减还没发货的配件。同 D365 借料单上的「变更」→ 变更明细里点「删除」→ Submit Approval；
// 提交后走 BPP 审批，批准后 D365 从借料单上删掉这些配件
function materialChangeDialog(oid, mid) {
  modal(`<h2>${t('申请变更借料单')}</h2><div id="mc-body"><div class="empty">${t('正在从 D365 读取借料单…')}</div></div>
    <div class="actions"><button data-close>${t('取消')}</button><button class="primary" id="mc-ok" disabled>${t('提交变更审批')}</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const info = await safe(() => api('material_change_info', oid, mid));
    if (!info) { close(); return; }
    const marked = new Set((info.draft || {}).marked || []);
    $('#mc-body', box).innerHTML = `
      <p class="muted small" style="margin:0">${t('借料单')} <b class="mono">${esc(info.code)}</b> · ${esc(tt(info.status))} · ${esc(tt(info.shipment))}。
        ${t('勾选要删掉的配件、填变更原因，提交后走 D365 的 BPP 审批，批准后 D365 从借料单上删掉这些配件。已发货的不能删；全部删掉等于整张借料单取消。')}</p>
      ${info.blockers.length ? `<div class="check warn-box">${info.blockers.map(esc).join('<br>')}</div>` : ''}
      ${info.draft ? `<div class="muted small">${ic('info-circle', 'sm')} ${esc(t('这张借料单已有还没提交的变更单 {{no}}，会接着用它', {no: info.draft.no}))}</div>` : ''}
      <table class="grid compact mc-tb"><thead><tr><th></th><th>${t('行号')}</th><th>${t('配件')}</th><th>${t('数量')}</th><th>${t('发货')}</th></tr></thead><tbody>
      ${info.lines.map(l => `<tr class="${l.deletable ? '' : 'muted'}"><td><input type="checkbox" data-line="${esc(l.line)}" ${l.deletable ? '' : 'disabled'} ${marked.has(l.line) ? 'checked' : ''}></td>
        <td class="mono small">${esc(l.line)}</td><td><span class="mono small">${esc(l.part_no)}</span><div>${esc(l.name)}</div></td>
        <td>${qty(l.qty)}</td><td class="small">${l.shipped ? esc(t('已发 {{n}}', {n: qty(l.shipped)})) : `<span class="muted">${t('未发货')}</span>`}</td></tr>`).join('')}</tbody></table>
      <div class="form"><label>${t('变更原因')}<textarea id="mc-reason" rows="2" maxlength="500" placeholder="${t('例如：更换替代件 / 客户取消维修')}"></textarea></label></div>`;
    const ok = $('#mc-ok', box);
    const picked = () => [...box.querySelectorAll('[data-line]:checked')].map(c => c.dataset.line);
    const refresh = () => {
      const n = picked().length;
      ok.disabled = !!info.blockers.length || !n || !$('#mc-reason', box).value.trim();
      ok.textContent = n ? t('提交变更审批（删 {{n}} 个配件）', {n}) : t('提交变更审批');
    };
    box.addEventListener('input', refresh); box.addEventListener('change', refresh); refresh();
    ok.onclick = async () => {
      const lines = picked(), reason = $('#mc-reason', box).value.trim();
      const names = info.lines.filter(l => lines.includes(l.line)).map(l => `${l.line} ${l.part_no} ${l.name} × ${qty(l.qty)}`);
      const all = lines.length === info.lines.length;
      if (!await ask(t('在 D365 申请变更借料单 {{code}}，删掉这些配件？', {code: info.code}) + '\n\n' + names.join('\n') + '\n\n' +
        t('变更原因：{{r}}', {r: reason}) + '\n' + (all ? t('全部配件都删掉，审批通过后整张借料单会取消。') + '\n' : '') +
        t('提交后走 BPP 审批，批准前借料单不变。'), t('提交变更审批'))) return;
      ok.disabled = true; ok.textContent = t('正在建变更单并提交…（D365 生成明细要几秒）');
      const res = await safe(() => api('request_material_change', oid, mid, lines, reason));
      if (!res) { refresh(); return; }
      const c = res.change;
      loadOrderParts(oid);
      $('#mc-body', box).innerHTML = `<div class="check ok-box">${ic('circle-check')} ${esc(t('已提交变更单 {{no}}：{{s}} · {{a}}', {no: c.no, s: tt(c.status), a: tt(c.approval)}))}
        <div class="small">${esc(t('删掉的配件：{{x}}', {x: c.deleted.join('、')}))}</div>
        <div class="small muted">${t('审批通过后 D365 会从借料单上删掉这些配件，配件页刷新后可以看到。')}</div></div>
        <button class="link" id="mc-open">${ic('external-link', 'sm')} ${t('在 D365 打开变更单')}</button>`;
      $('#mc-open', box).onclick = () => api('open_url', c.link);
      ok.hidden = true; $('[data-close]', box).textContent = t('关闭');
    };
  }, {sticky: true});
}

// 借料单信息：同 D365 借料单「常规」页。已创建 / 已拒绝时可改订单类型、订单原因、仓库、出库方式、接受部分装运、
// 申请原因，然后提交审批。前四项必填，空着的按英国通常的填法预选（向子公司借料 / 紧急备件 / England Parts WH / 子公司出库）
function materialDialog(oid, mid) {
  modal(`<h2>借料单信息</h2><div id="md-body"><div class="empty">正在从 D365 读取借料单…</div></div>
    <div class="actions" id="md-actions"><button data-close>关闭</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const m = await safe(() => api('material_form', oid, mid));
    if (!m) { close(); return; }
    // 当前值为空时加一个「请选择」，否则浏览器会默认选中第一项、保存时误写进 D365
    const sel = (id, opts, cur, dis) => `<select id="${id}" ${dis ? 'disabled' : ''}>${cur == null || cur === ''
      ? `<option value="" selected>${t('请选择')}</option>` : ''}${opts.map(o =>
      `<option value="${esc(o.value ?? o.id)}" ${String(o.value ?? o.id) === String(cur) ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>`;
    const ro = (l, v) => `<label>${t(l)}<input value="${esc(v || '—')}" disabled></label>`;
    const ed = m.editable;
    const whs = m.warehouses.length ? m.warehouses : (m.warehouse_id ? [{id: m.warehouse_id, label: m.warehouse}] : []);
    // 可编辑时，空着的必填项用默认值预选，并提示是预选的
    const prefilled = [];
    const pick = (cur, def, label) => {
      if (!ed || (cur != null && cur !== '') || def == null || def === '') return cur;
      prefilled.push(label);
      return def;
    };
    const type = pick(m.type, m.defaults.type, '订单类型'), reason = pick(m.orderreason, m.defaults.orderreason, '订单原因');
    const wh = pick(m.warehouse_id, m.defaults.warehouse_id, '仓库');  // 锁定时默认值就是同工单其它借料单的仓库
    const outbound = pick(m.outbound_code, m.defaults.outbound, '出库方式');
    $('#md-body', box).innerHTML = `
      <div class="row"><b class="mono">${esc(m.code)}</b><span class="badge b-待处理">${esc(m.status)}</span>
        ${m.sap_number ? `<span>${t('ERP 文档编号')} <b class="mono">${esc(m.sap_number)}</b></span>` : ''}
        ${m.erp_status ? `<span class="muted small">${esc(t('同步 ERP：{{x}}', {x: tt(m.erp_status)}))}</span>` : ''}</div>
      ${m.erp_message && !m.sap_number ? `<div class="check bad">${esc(m.erp_message)}</div>` : ''}
      ${ed ? '' : '<p class="muted small" style="margin:0">借料单已提交，只能查看；要改请在 D365 里撤回审批。</p>'}
      ${prefilled.length ? `<div class="check warn-box">${esc(t('D365 里{{x}}还空着，已按通常的填法预选，点保存后写入 D365，不对可以先改。', {x: prefilled.map(x => t(x)).join(LANG === 'en' ? ', ' : '、')}))}</div>` : ''}
      <div class="form two">
        <label>订单类型 *${sel('md-ty', m.types, type, !ed)}</label>
        <label>订单原因 *${sel('md-or', m.orderreasons, reason, !ed)}</label>
        <label>仓库 *${sel('md-wh', whs, wh, !ed || !!m.warehouse_lock)}${m.warehouse_lock ? `<span class="muted small">${esc(m.warehouse_lock)}</span>` : ''}</label>
        <label>出库方式 *${sel('md-ob', m.outbounds, outbound, !ed)}</label>
        <label>接受部分装运${sel('md-pa', m.partials, m.partial, !ed)}</label>
        <label>申请原因<input id="md-rs" value="${esc(m.reason)}" ${ed ? '' : 'disabled'} placeholder="如 Repairs on site"></label>
        ${ro('卖方', m.seller)}${ro('发货工厂', m.factory)}${ro('客户', m.customer)}${ro('成本中心', m.costcenter)}
        ${ro('供应方式', m.supply)}
        ${m.approval_time ? ro('审批通过时间', m.approval_time) : ''}
      </div>`;
    searchable(box);
    if (!ed) return;
    $('#md-actions', box).innerHTML = `<button data-close>取消</button><button id="md-save">只保存</button><button class="primary" id="md-submit">保存并提交审批</button>`;
    $('[data-close]', box).onclick = close;
    const data = () => ({type: $('#md-ty', box).value, orderreason: $('#md-or', box).value, warehouse_id: $('#md-wh', box).value,
      outbound_code: $('#md-ob', box).value, partial: $('#md-pa', box).value, reason: $('#md-rs', box).value.trim()});
    const save = async () => {
      const d = data();
      const miss = [['type', '订单类型'], ['orderreason', '订单原因'], ['warehouse_id', '仓库'], ['outbound_code', '出库方式']]
        .filter(([k]) => !d[k]).map(([, l]) => l);
      if (miss.length) { toast(t('请选择{{x}}', {x: miss.map(x => t(x)).join(LANG === 'en' ? ', ' : '、')}), true); return null; }
      const r = await safe(() => api('save_material', oid, mid, data()));
      if (r) toast(r.saved.changed ? t('已保存到 D365：借料单 {{code}}', {code: r.saved.code}) : t('没有改动'));
      return r;
    };
    $('#md-save', box).onclick = async () => { if (await save()) { close(); loadOrderParts(oid); } };
    $('#md-submit', box).onclick = async () => {
      if (!await save()) return;
      close(); await loadOrderParts(oid);
      submitMaterial(oid, mid);
    };
  }, {sticky: true});
}

// 借料单提交审批：同 D365 借料单上的「提交审批」，先给出 D365 的配件替换提醒
async function submitMaterial(oid, mid) {
  toast(t('正在检查借料单…'));
  const c = await safe(() => api('material_check', oid, mid));
  if (!c) return;
  if (c.blockers.length) { toast(c.blockers.join('；'), true); return; }
  const warn = c.warnings.length ? `${t('D365 提醒：')}\n${c.warnings.join('\n')}\n\n` : '';
  if (!await ask(warn + t('把借料单 {{code}}（{{n}} 个配件）提交审批？', {code: c.code, n: c.parts}), t('提交审批'))) return;
  const res = await safe(() => api('submit_material', oid, mid));
  if (res) { toast(t('借料单 {{code}} 已提交审批', {code: res.submitted})); loadOrderParts(oid); if (S.view === 'parts') loadParts(); }
}

// 打开详情后在后台读 D365 最新数据。同一时间只发一个：D365 请求在后台排队执行、一单要好几秒，
// 连点多单时排队的请求会占满浏览器到本地服务的连接（同一地址最多 6 个），连打开工单都卡住；
// 所以连点时只刷新最后打开、还开着的那一单
function autoRefreshOrder(oid) {
  S.autoNext = oid;
  if (S.autoBusy) return;
  S.autoBusy = true;
  (async () => {
    try {
      while (S.autoNext != null) {
        const id = S.autoNext;
        S.autoNext = null;
        if ((S.curOrder || {}).id === id && !$('#drawer').hidden) await loadOrderParts(id, 'auto');
      }
    } finally { S.autoBusy = false; }
  })();
}

// refresh：true 手动从 D365 刷新；'auto' 打开详情后在后台读 D365 最新数据（失败不打扰，保留本地数据）
async function loadOrderParts(oid, refresh) {
  let box = $('#od-parts'); if (!box) return;
  const auto = refresh === 'auto';
  if (auto) {
    const tip = $('#od-parts-sync'); if (tip) tip.textContent = t('正在读取 D365 最新数据…');
  } else box.innerHTML = `<div class="muted small">${refresh ? t('正在从 D365 读取…') : t('读取中…')}</div>`;
  const r = auto ? await api('refresh_order_parts', oid, true).catch(() => null)
    : await safe(() => api(refresh ? 'refresh_order_parts' : 'order_parts', oid));
  box = $('#od-parts');
  if (auto) {
    // 详情已关闭/换了一单，或用户正在改消耗，就不覆盖
    if (!box || (S.curOrder || {}).id !== oid || $$('[data-save-cq]:not([hidden])', box).length) return;
    if (!r) { const tip = $('#od-parts-sync'); if (tip) tip.textContent = ''; return; }
  }
  if (!box) return;
  if (!r) { box.innerHTML = ''; return; }
  // D365 里这单本身变了（改派、状态、时间等）：重新显示详情；正在改本地记录时不打断，只提示
  if (r.order_changed && (S.curOrder || {}).id === oid) {
    refreshView();
    const form = $('#od-form');
    if (!form || !form.dataset.dirty) { openOrder(oid); return; }
    toast(t('D365 里这单有更新（如工程师、状态），保存本地记录后重新打开详情即可看到'));
  }
  if ($('#od-progress')) $('#od-progress').innerHTML = (r.progress || []).length ? r.progress.map(x => `<div class="prog">
      <div class="muted small"><b>${esc(x.time)}</b> · ${esc(x.owner)} · <span class="mono">${esc(x.code)}</span></div>
      <div class="prog-text" data-raw>${esc(x.text)}</div></div>`).join('')
    : `<div class="muted small">${t('D365 里还没有处理进度')}</div>`;
  const charged = r.parts.filter(p => p.is_charge);
  const orderLock = CONSUMPTION_LOCKED.includes((S.curOrder || {}).d365_status_code)
    ? t('工单状态为「{{s}}」，不能改消耗', {s: (S.curOrder || {}).d365_status}) : '';
  const lockOf = p => p.writeoff_doc ? t('已核销（{{doc}}）', {doc: p.writeoff_doc}) : p.return_order ? t('已在归还单 {{doc}} 上', {doc: p.return_order}) : orderLock;
  // 加配件 / 申请借料：工单还没完工、没取消时可以（D365 会再按自己的规则检查一遍）
  const partsWritable = !PARTS_LOCKED.includes((S.curOrder || {}).d365_status_code) && !r.stale;
  const pending = r.parts.filter(p => !p.material_id);
  // 借料单还没提交（已创建 / 已拒绝）或已取消，配件没消耗、没核销：可以从借料单上移出。
  // D365 取消借料单后配件仍挂在已取消的单上，不算待申请，所以已取消的显示「重新申请」
  const matOf = p => r.materials.find(x => x.id === p.material_id);
  const releasable = p => { const m = matOf(p);
    return m && [10, 40, 60].includes(m.status_code) && !p.writeoff_doc && !(p.consumption_qty > 0); };
  // 配件核销：同 D365，工单「服务完工」且不是服务代理商模式时才有按钮（能核销哪些由 D365 判断）
  const canWriteoff = (S.curOrder || {}).d365_status_code === 110 && !r.stale;
  // 「申请备件」生成的借料单订单类型可能还空着，也要能填写提交
  const toSubmit = r.materials.filter(m => (m.type_code == null || [10, 20, 40].includes(m.type_code)) && [10, 40].includes(m.status_code));
  // 借料单变更（删减配件）：同 D365，借料单已批准、上面还有没发货的配件
  const changes = r.changes || [];
  const changeMats = r.stale ? [] : r.materials.filter(m => m.status_code === 30 && r.parts.some(p => p.material_id === m.id && !p.shipped_qty));
  box.innerHTML = `
    <div class="row"><span class="muted small">${t('共 {{n}} 个配件 · 收费 {{c}} 个，合计', {n: r.parts.length, c: charged.length})} <b>${money(r.charge_total, r.currency)}</b></span>
      <span id="od-parts-sync" class="muted small ${r.stale ? 'warn' : ''}" title="${esc(r.stale_detail || '')}">${esc(r.stale || '')}</span>
      <button class="link" id="od-parts-refresh" style="margin-left:auto">${ic('refresh', 'sm')} ${t('从 D365 刷新')}</button></div>
    ${partsWritable ? `<div class="row">
      <button id="od-part-add">${ic('plus')}${t('添加配件')}</button>
      <button id="od-apply" class="primary" ${pending.length ? '' : `disabled title="${t('没有待申请的配件')}"`}>${pending.length ? t('申请借料（{{n}} 个配件）', {n: pending.length}) : t('申请借料')}</button>
      <span class="muted small">新加的配件先是「待申请」，点申请借料后由 D365 生成向子公司借料单</span></div>` : ''}
    ${canWriteoff ? `<div class="row"><button id="od-writeoff" class="primary">配件核销</button>
      <span class="muted small">工单已服务完工：把已消耗的借料配件核销（同 D365 工单上的「配件核销」）</span></div>` : ''}
    ${r.parts.length ? `<table class="grid compact parts-tb"><thead><tr><th>配件</th><th title="确认数量">确认</th><th>消耗</th><th>剩余</th><th>收费</th><th>金额</th><th>借料单</th></tr></thead><tbody>` +
      r.parts.map(p => { const lock = lockOf(p); return `<tr data-part="${esc(p.id)}">
        <td><span class="mono small">${esc(p.part_no)}</span> <button class="link small" data-ph-no="${esc(p.part_no)}">库存/图片</button><div>${esc(p.name)}</div></td><td>${qty(p.confirm_qty)}</td>
        <td class="nowrap">${lock ? `${qty(p.consumption_qty)} <span class="muted small" title="${esc(lock)}">🔒</span>`
          : `<input type="number" class="cq" min="0" max="${p.confirm_qty}" step="1" value="${qty(p.consumption_qty)}" data-old="${p.consumption_qty}" title="${t('消耗')}">
             <button class="link" data-save-cq hidden>保存</button>`}</td>
        <td class="${p.remaining_qty > 0 ? 'warn' : ''}">${qty(p.remaining_qty)}</td>
        <td>${p.is_charge ? `<span class="badge b-处理中">${t('收费')}</span>` : `<span class="muted">${t('否')}</span>`}</td>
        <td class="nowrap">${esc(p.total_text)}</td><td class="mono small nowrap">${p.material_id ? esc(p.material_code)
          + lineShipHtml(p, matOf(p))
          + ((matOf(p) || {}).status_code === 60 ? ' <span class="tag">借料单已取消</span>' : '') + (partsWritable && releasable(p)
          ? ((matOf(p) || {}).status_code === 60
            ? ` <button class="link" data-release-part="${esc(p.id)}" data-code="${esc(p.material_code)}" data-reapply title="借料单已取消：把配件放回待申请，再申请借料">重新申请</button>`
            : ` <button class="link" data-release-part="${esc(p.id)}" data-code="${esc(p.material_code)}" title="借料单还没提交审批：把这个配件从借料单上移出，回到待申请">移出</button>`) : '')
          : `<span class="tag">待申请</span>${partsWritable ? ` <button class="link danger" data-del-part="${esc(p.id)}" title="从 D365 删除这条配件">删除</button>` : ''}`}</td></tr>`; }).join('') + '</tbody></table>' +
      '<div class="muted small">改「消耗」后点保存，直接写入 D365；剩余数量 = 确认 − 消耗，由 D365 重新计算。</div>'
      : '<div class="muted small">这单没有配件（或还没同步）</div>'}
    ${r.borrows.length ? `<div class="sec small row">借料归还${r.borrows.some(hasErp)
      ? '<button id="od-borrow-email" style="margin-left:auto" title="借料单已拿到 ERP 号，生成发给仓库的邮件">借料邮件</button>' : ''}</div>` + r.borrows.map(b => `<div class="row">${stateBadge(b.state)}
      <a class="lnk mono" data-open="${esc((r.materials.find(m => m.id === b.id) || {}).d365_link || '')}">${esc(b.code)} ${ic('external-link', 'sm')}</a>${shipHtml(b)}
      <span class="muted small">${t('剩余 {{n}} 件', {n: qty(b.remaining)})} · ${esc(tt(b.return_status || ''))}${b.returns.length ? ' · ' + t('归还单') + ' ' + b.returns.map(x => esc(x.code) + ' (' + esc(x.status) + ')').join(', ') : ''}</span>${erpHtml(b)}</div>`).join('') : ''}
    ${changeMats.length || changes.length ? `<div class="sec small">${t('借料单变更')}</div>` : ''}${changeMats.map(m => `<div class="row">
      <span class="badge b-处理中">${esc(tt(m.status))}</span><a class="lnk mono" data-open="${esc(m.d365_link || '')}">${esc(m.code)} ${ic('external-link', 'sm')}</a>
      <span class="muted small">${t('{{n}} 个配件还没发货，可以申请删减（走 D365 借料单变更 + BPP 审批）', {n: r.parts.filter(p => p.material_id === m.id && !p.shipped_qty).length})}</span>
      ${(pend => pend ? `<span class="small warn" style="margin-left:auto">${esc(t('变更单 {{no}} 在审批中', {no: pend.no}))}</span>`
        : `<button data-change-mat="${esc(m.id)}" style="margin-left:auto">${t('申请变更')}</button>`)(changes.find(c => c.material_id === m.id && c.status_code === 20))}</div>`).join('')}
    ${changes.map(changeHtml).join('')}
    ${(r.writeoffs || []).length ? '<div class="sec small">核销单</div>' + r.writeoffs.map(w => `<div class="row">
      <span class="badge bs-已用完">${esc(w.type || '核销')}</span><span class="mono">${esc(w.code)}</span>
      <span class="muted small">${esc((w.created || '').slice(0, 10))}${w.material_code ? ' · ' + t('借料单') + ' ' + esc(w.material_code) : ''}</span>
      ${w.erp_code ? `<span class="small">ERP <b class="mono">${esc(w.erp_code)}</b></span>` : `<span class="small muted">ERP ${esc(tt(w.erp_status || '未同步'))}${w.erp_message ? ': <span data-raw>' + esc(w.erp_message.slice(0, 80)) + '</span>' : ''}</span>`}</div>`).join('') : ''}
    ${toSubmit.length ? '<div class="sec small">待提交的借料单</div>' + toSubmit.map(m => `<div class="row">
      <span class="badge b-待处理">${esc(m.status)}</span><a class="lnk mono" data-open="${esc(m.d365_link || '')}">${esc(m.code || t('新借料单'))} ${ic('external-link', 'sm')}</a>
      <span class="muted small">${esc(m.type)}</span>
      <button class="primary" data-edit-mat="${esc(m.id)}" style="margin-left:auto">填写并提交审批</button></div>`).join('') : ''}`;
  $('#od-parts-refresh').onclick = () => loadOrderParts(oid, true);
  if ($('#od-part-add')) $('#od-part-add').onclick = () => addPartDialog(oid);
  if ($('#od-apply')) $('#od-apply').onclick = () => applyDialog(oid);
  if ($('#od-writeoff')) $('#od-writeoff').onclick = () => writeoffDialog(oid);
  if ($('#od-borrow-email')) $('#od-borrow-email').onclick = () => {
    const list = r.borrows.filter(hasErp);
    borrowEmailDialog(list, list.map(b => b.id));
  };
  // 改消耗：数值变了才显示「保存」；确认后写回 D365
  box.oninput = e => {
    if (!e.target.matches('input.cq')) return;
    const btn = e.target.parentElement.querySelector('[data-save-cq]');
    btn.hidden = Number(e.target.value) === Number(e.target.dataset.old);
  };
  box.onclick = async e => {
    if (e.target.dataset.phNo) { partInfoDialog(e.target.dataset.phNo, $('td div', e.target.closest('tr')).textContent); return; }
    if (e.target.dataset.releasePart) {
      const tr = e.target.closest('tr'), name = $('td div', tr).textContent, {code, releasePart: pid} = e.target.dataset;
      const again = 'reapply' in e.target.dataset;
      if (!await ask(again
        ? t('重新申请「{{name}}」？', {name}) + '\n' + t('借料单 {{code}} 已取消，配件还挂在那张单上。先把它放回「待申请」（写入 D365），然后打开申请借料，只勾选这个配件。', {code})
        : t('把「{{name}}」从借料单 {{code}} 上移出？', {name, code}) + '\n' + t('配件会回到「待申请」，以后可以再申请；借料单上的其它配件不受影响。会写入 D365。'), again ? t('重新申请') : t('移出'))) return;
      const res = await safe(() => api('release_order_part', oid, pid));
      if (!res) return;
      await loadOrderParts(oid);
      if (again) { toast(t('{{name}} 已回到待申请', {name: res.released})); applyDialog(oid, [pid]); }
      else toast(t('已从借料单移出：{{name}}（回到待申请）', {name: res.released}));
      return;
    }
    if (e.target.dataset.delPart) {
      const name = $('td div', e.target.closest('tr')).textContent;
      if (!await ask(t('从 D365 删除这条还没申请的配件「{{name}}」？', {name}), t('删除'))) return;
      const res = await safe(() => api('delete_order_part', oid, e.target.dataset.delPart));
      if (res) { toast(t('已从 D365 删除：{{name}}', {name: res.deleted})); loadOrderParts(oid); }
      return;
    }
    if (e.target.dataset.submitMat) { submitMaterial(oid, e.target.dataset.submitMat); return; }
    if (e.target.dataset.changeMat) { materialChangeDialog(oid, e.target.dataset.changeMat); return; }
    if (e.target.dataset.editMat) { materialDialog(oid, e.target.dataset.editMat); return; }
    if (!e.target.matches('[data-save-cq]')) return;
    const tr = e.target.closest('tr[data-part]'), inp = $('input.cq', tr);
    const v = Number(inp.value), max = Number(inp.max), old = Number(inp.dataset.old);
    if (!(v >= 0 && v <= max)) { toast(t('消耗只能在 0 到确认数量 {{max}} 之间', {max}), true); return; }
    const name = $('td div', tr).textContent;
    if (!await ask(t('把「{{name}}」的消耗数量从 {{old}} 改为 {{v}}？', {name, old, v}) + '\n' + t('剩余数量会变为 {{n}}，直接写入 D365。', {n: max - v}), t('写入 D365'))) return;
    const res = await safe(() => api('set_part_consumption', oid, tr.dataset.part, v));
    if (!res) return;
    toast(t('已写入 D365：{{name}} 消耗 {{old}} → {{new}}，剩余 {{left}}', {name: res.changed.name, old: res.changed.old, new: res.changed.new, left: res.changed.remaining ?? '—'}));
    loadOrderParts(oid);
    if (S.view === 'parts') loadParts();
  };
  $$('[data-open]', box).forEach(a => (a.onclick = () => a.dataset.open && api('open_url', a.dataset.open)));
}

// ======================= 工单详情：服务项目 → 其他费用（工时费、路途时间费、里程费等） =======================
// 直接读写 D365：选费用类型、填数量，单价和金额由 D365 按价格表算。能加的状态同 D365：已派工之后、现场完工及以前
const feeName = f => (LANG === 'en' ? f.name_en || f.name_zh : f.name_zh || f.name_en) || f.code || f.type || '';
const feesOpen = code => code > 20 && code <= 100;          // 能新增：同 D365 子表「新建」按钮
const feesEditable = code => code !== 15 && code <= 100;     // 能改数量 / 单价：同 D365 费用表单（取消或服务完工后只读）

async function loadOrderFees(oid) {
  const box = $('#od-fees'); if (!box) return;
  box.innerHTML = `<div class="muted small">${t('正在从 D365 读取…')}</div>`;
  const r = await api('order_fees', oid).catch(e => ({error: e.message}));
  if (!box.isConnected || (S.curOrder || {}).id !== oid) return;
  if (r.error || r.need_login) { box.innerHTML = `<div class="muted small">${esc(r.error || r.message)}</div>`; return; }
  const code = (S.curOrder || {}).d365_status_code;
  (S.fees ||= {})[oid] = r.fees;
  const cur = (r.fees.find(f => f.amount_text) || {}).amount_text?.match(/^\D*/)[0] || '';
  const total = r.fees.reduce((a, f) => a + Number(f.amount || 0), 0);
  const wrongNames = r.fees.filter(f => f.name_wrong);
  box.innerHTML = `<div class="row"><span class="muted small">${t('共 {{n}} 项，合计', {n: r.fees.length})} <b>${esc(cur)}${total.toFixed(2)}</b></span>
      <button class="link" id="od-fees-refresh" style="margin-left:auto">${ic('refresh', 'sm')} ${t('从 D365 刷新')}</button></div>
    ${feesOpen(code) ? `<div class="row"><button id="od-fee-add">${ic('plus')}${t('添加费用')}</button>
      <span class="muted small">${t('单价默认按 D365 价格表；数量、单价、是否收费可以直接改，改完点保存，金额由 D365 重算；删除请到 D365 里操作')}</span></div>`
      : `<div class="muted small">${esc(t('当前状态 D365 不允许加其他费用（派工之后、现场完工及以前才可以）'))}</div>`}
    ${feesEditable(code) && wrongNames.length ? `<div class="row"><span class="small warn">${ic('alert-triangle', 'sm')} ${esc(t('{{n}} 项费用的名称是空的或不是英文（D365 / 服务报告上显示不对）', {n: wrongNames.length}))}</span>
      <button class="link" id="od-fee-names">${t('名称改成英文')}</button></div>` : ''}
    ${r.fees.length ? `<table class="grid compact fees-tb"><thead><tr><th>${t('费用')}</th><th>${t('数量')}</th><th>${t('单价')}</th><th>${t('金额')}</th><th>${t('收费')}</th><th></th></tr></thead><tbody>` +
      r.fees.map(f => `<tr data-fee="${esc(f.id)}" data-name="${esc(feeName(f))}"><td><span class="tag" style="margin:0 4px 0 0">${esc(f.type)}</span>${esc(feeName(f))}${f.description ? `<div class="sub-line" data-raw>${esc(f.description)}</div>` : ''}</td>
        ${feesEditable(code)
          ? `<td><input type="number" class="fq" min="0" step="0.01" value="${f.qty}" data-old="${f.qty}" title="${t('数量')}"></td>
             <td class="nowrap">${esc(cur)}<input type="number" class="fp" min="0" step="0.01" value="${f.price}" data-old="${f.price}" title="${t('单价')}"></td>`
          : `<td class="num">${qty(f.qty)}</td><td class="num nowrap">${esc(f.price_text)}</td>`}
        <td class="num nowrap"><b>${esc(f.amount_text)}</b></td>
        <td>${feesEditable(code)
          ? `<label class="nowrap small"><input type="checkbox" class="fc" ${f.is_charge ? 'checked' : ''} data-old="${f.is_charge ? 1 : 0}"> ${t('收费')}</label>`
          : f.is_charge ? `<span class="badge b-处理中">${t('收费')}</span>` : `<span class="muted">${t('否')}</span>`}</td>
        <td>${feesEditable(code) ? `<button class="link" data-save-fee hidden>${t('保存')}</button>` : ''}</td></tr>`).join('') + '</tbody></table>'
      : `<div class="muted small">${t('这单还没有其他费用')}</div>`}`;
  $('#od-fees-refresh').onclick = () => loadOrderFees(oid);
  // 名称空着 / 是中文的费用：改成费用类型的英文名（同工程师 App）
  if ($('#od-fee-names')) $('#od-fee-names').onclick = async () => {
    if (!await ask(t('把这些费用的名称改成英文名，写入 D365？') + '\n\n' + wrongNames.map(f => `${f.type}  ${f.cur_name || t('（空）')} → ${f.std_name}`).join('\n'), t('写入 D365'))) return;
    const res = await safe(() => api('fix_order_fee_names', oid));
    if (res) { toast(t('已改 {{n}} 项费用的名称', {n: res.fixed.length})); loadOrderFees(oid); }
  };
  // 改数量 / 单价 / 是否收费：变了才显示「保存」；确认后写回 D365，金额由 D365 重算
  const chargeChanged = tr => $('.fc', tr).checked !== ($('.fc', tr).dataset.old === '1');
  const changed = tr => ['.fq', '.fp'].some(c => Number($(c, tr).value) !== Number($(c, tr).dataset.old)) || chargeChanged(tr);
  box.oninput = box.onchange = e => { const tr = e.target.closest('tr[data-fee]'); if (tr && $('.fq', tr)) $('[data-save-fee]', tr).hidden = !changed(tr); };
  box.onclick = async e => {
    if (!e.target.matches('[data-save-fee]')) return;
    const tr = e.target.closest('tr[data-fee]'), q = $('.fq', tr), pr = $('.fp', tr);
    const nq = Number(q.value), np = Number(pr.value);
    if (!(nq > 0)) { toast(t('数量要大于 0'), true); return; }
    if (!(np >= 0) || pr.value === '') { toast(t('单价不能小于 0'), true); return; }
    const parts = [];
    if (nq !== Number(q.dataset.old)) parts.push(t('数量 {{a}} → {{b}}', {a: q.dataset.old, b: nq}));
    if (np !== Number(pr.dataset.old)) parts.push(t('单价 {{a}} → {{b}}', {a: cur + pr.dataset.old, b: cur + np}));
    const ch = $('.fc', tr).checked;
    if (chargeChanged(tr)) parts.push(t('是否收费 {{a}} → {{b}}', {a: ch ? t('否') : t('是'), b: ch ? t('是') : t('否')}));
    if (!await ask(t('把「{{name}}」改为：', {name: tr.dataset.name}) + '\n' + parts.join('\n') + '\n\n' + t('直接写入 D365，金额由 D365 重算。'), t('写入 D365'))) return;
    e.target.disabled = true;
    const res = await safe(() => api('update_order_fee', oid, tr.dataset.fee,
      nq !== Number(q.dataset.old) ? nq : null, np !== Number(pr.dataset.old) ? np : null, chargeChanged(tr) ? ch : null));
    if (res) toast(t('已写入 D365'));
    loadOrderFees(oid);
  };
  if ($('#od-fee-add')) $('#od-fee-add').onclick = () => addFeeDialog(oid);
}

// ---------- 节点时间：D365 状态变更记录；按节点算路途（出发 → 到达）和现场（到达 → 暂停维修 / 现场完工）小时数 ----------
const durText = ms => { const m = Math.round(ms / 60000); return m < 60 ? t('{{m}} 分', {m}) : m < 1440 ? t('{{h}} 小时 {{m}} 分', {h: Math.floor(m / 60), m: m % 60}) : t('{{d}} 天 {{h}} 小时', {d: Math.floor(m / 1440), h: Math.floor(m % 1440 / 60)}); };
const NODE_CLASS = {73: 'n-pause', 96: 'n-pause', 15: 'n-bad', 100: 'n-done', 110: 'n-done', 130: 'n-done', 140: 'n-bad'};
async function loadOrderNodes(oid) {
  const box = $('#od-nodes'); if (!box) return;
  box.innerHTML = `<div class="muted small">${t('正在从 D365 读取…')}</div>`;
  $('#od-nodes-refresh').onclick = () => loadOrderNodes(oid);
  const r = await api('order_nodes', oid).catch(e => ({error: e.message}));
  if (!box.isConnected || (S.curOrder || {}).id !== oid) return;
  if (r.error || r.need_login) { box.innerHTML = `<div class="muted small">${esc(r.error || r.message)}</div>`; return; }
  (S.nodes ||= {})[oid] = r;
  const at = s => new Date(s.replace(' ', 'T'));
  const day = s => s.slice(5, 10), hm = s => s.slice(11, 16);
  const items = r.nodes.map((n, i) => {
    const prev = r.nodes[i - 1];
    const gap = prev && prev.time && n.time ? `<span class="node-gap">${esc(durText(at(n.time) - at(prev.time)))}</span>` : '';
    const sameDay = prev && prev.time && n.time && day(prev.time) === day(n.time);
    return gap + `<span class="node ${NODE_CLASS[n.code] || ''}" title="${esc(n.time)}${n.operator ? ' · ' + esc(n.operator) : ''}">
      <b>${esc(t(n.name))}</b><span>${sameDay ? esc(hm(n.time)) : esc(n.time.slice(5))}</span></span>`;
  }).join('');
  const open = {travel: t('工程师还在路上，这一段没算'), work: t('工程师还在现场，这一段没算')}[r.open] || '';
  box.innerHTML = r.nodes.length ? `<div class="node-line">${items}</div>
    <div class="row small node-sum"><span>${t('路途')} <b>${r.travel_hours}</b> h <span class="muted">${t('（出发 → 到达）')}</span></span>
      <span>${t('现场')} <b>${r.work_hours}</b> h <span class="muted">${t('（到达 → 暂停维修 / 现场完工）')}</span></span>
      ${r.trips > 1 ? `<span>${t('上门 {{n}} 次，已累加', {n: r.trips})}</span>` : ''}
      ${open ? `<span class="muted">${esc(open)}</span>` : ''}</div>`
    : `<div class="muted small">${t('还没有节点记录')}</div>`;
}

// 费用按节点带入数量：路途费 YSST = 路途小时，标准工时费 YSS = 现场小时
const feeHourKind = f => /^YSST$/i.test(f.code) ? 'travel' : /^YSS$/i.test(f.code) ? 'work'
  : /travel time|路途/i.test(`${f.name_en} ${f.name_zh}`) ? 'travel' : /working hours|工时/i.test(`${f.name_en} ${f.name_zh}`) ? 'work' : '';

// 添加费用：常用的费用类型（这些币种的工单上最近用得最多的）是快捷按钮，其它在下拉框里搜；可以一次加好几项
function addFeeDialog(oid) {
  modal(`<h2>${t('添加费用')}</h2>
    <p class="muted small" style="margin:0">${t('同 D365 工单「服务项目 → 其他费用」：选费用类型、填数量（工时、路途按小时，里程按英里）。单价不填就按 D365 价格表，填了就用你填的；金额由 D365 算。')}</p>
    <div id="af-body"><div class="empty">${t('正在从 D365 读取费用类型…')}</div></div>
    <div class="actions"><button data-close>${t('取消')}</button><button class="primary" id="af-ok" disabled>${t('添加到 D365 工单')}</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const [types, nodes] = await Promise.all([safe(() => api('fee_types', oid)),
      (S.nodes || {})[oid] || api('order_nodes', oid).catch(() => null)]);
    if (!types) { close(); return; }
    const hours = {travel: nodes?.travel_hours || 0, work: nodes?.work_hours || 0};
    const existing = (S.fees || {})[oid] || [];
    const byId = Object.fromEntries(types.map(f => [f.id, f]));
    const lines = [];  // [{fee, qty, description}]
    const common = types.filter(f => f.common);
    $('#af-body', box).innerHTML = `
      ${common.length ? `<div class="row chips">${common.map(f => `<button class="chip" data-quick="${esc(f.id)}">${ic('plus', 'sm')}<span class="mono">${esc(f.code)}</span> ${esc(feeName(f))}</button>`).join('')}</div>` : ''}
      <div class="row"><select id="af-type" style="flex:1"><option value="">${t('其它费用类型…')}</option>
        ${types.map(f => `<option value="${esc(f.id)}">${esc(f.code)} · ${esc(feeName(f))}</option>`).join('')}</select>
        <button id="af-add">${t('加入')}</button></div>
      ${hours.travel || hours.work ? `<div class="muted small">${ic('clock', 'sm')} ${t('按节点时间：路途 {{a}} h，现场 {{b}} h。加路途费（YSST）、标准工时费（YSS）时自动带入数量，可以改。', {a: hours.travel, b: hours.work})}</div>` : ''}
      <div id="af-lines"></div>`;
    searchable($('#af-type', box));
    const render = () => {
      $('#af-ok', box).disabled = !lines.length;
      $('#af-ok', box).textContent = lines.length > 1 ? t('添加 {{n}} 项费用到 D365 工单', {n: lines.length}) : t('添加到 D365 工单');
      $('#af-lines', box).innerHTML = lines.length ? `<table class="grid compact"><thead><tr><th style="min-width:220px">${t('费用')}</th><th style="width:90px">${t('数量')}</th><th style="width:110px">${t('单价')}</th><th>${t('描述（选填）')}</th><th></th></tr></thead><tbody>` +
        lines.map((l, i) => `<tr><td><span class="mono small">${esc(l.fee.code)}</span> ${esc(feeName(l.fee))}
            ${l.auto ? `<div class="sub-line">${ic('clock', 'sm')} ${esc(l.auto === 'travel' ? t('按节点：出发 → 到达') : t('按节点：到达 → 现场完工'))}</div>` : ''}
            ${l.dup ? `<div class="sub-line warn-text">${esc(t('这单已有 {{code}} 数量 {{q}}（App 到达时会自动加路途费），注意别重复', {code: l.fee.code, q: l.dup}))}</div>` : ''}</td>
          <td><input type="number" min="0" step="0.01" value="${l.qty ?? ''}" data-q="${i}" placeholder="${t('数量')}"></td>
          <td><input type="number" min="0" step="0.01" value="${l.price ?? ''}" data-p="${i}" placeholder="${t('按价格表')}" title="${t('留空 = 按 D365 价格表')}"></td>
          <td><input value="${esc(l.description)}" data-d="${i}" maxlength="100"></td>
          <td><button class="link" data-rm="${i}">${t('移除')}</button></td></tr>`).join('') + '</tbody></table>'
        : `<div class="empty">${t('点上面的常用费用，或在下拉框里选，再填数量')}</div>`;
    };
    const add = id => {
      const fee = byId[id]; if (!fee) return;
      const kind = feeHourKind(fee);
      const dup = existing.filter(f => f.type === fee.code).reduce((a, f) => a + Number(f.qty || 0), 0);
      lines.push({fee, qty: kind && hours[kind] ? hours[kind] : null, auto: kind && hours[kind] ? kind : '', dup: dup ? qty(dup) : '', price: null, description: ''});
      render();
      const q = $(`[data-q="${lines.length - 1}"]`, box); q.focus();
    };
    box.addEventListener('click', e => {
      const b = e.target.closest('[data-quick]'); if (b) { add(b.dataset.quick); return; }
      if (e.target.closest('#af-add')) { add($('#af-type', box).value); return; }
      const rm = e.target.closest('[data-rm]'); if (rm) { lines.splice(+rm.dataset.rm, 1); render(); }
    });
    $('#af-lines', box).oninput = e => {
      if (e.target.dataset.q != null) lines[+e.target.dataset.q].qty = e.target.value === '' ? null : Number(e.target.value);
      if (e.target.dataset.p != null) lines[+e.target.dataset.p].price = e.target.value === '' ? null : Number(e.target.value);
      if (e.target.dataset.d != null) lines[+e.target.dataset.d].description = e.target.value;
    };
    $('#af-ok', box).onclick = async () => {
      const bad = lines.find(l => !(l.qty > 0));
      if (bad) { toast(t('{{name}} 的数量要大于 0', {name: bad.fee.code}), true); return; }
      const badP = lines.find(l => l.price != null && !(l.price >= 0));
      if (badP) { toast(t('单价不能小于 0'), true); return; }
      const list = lines.map(l => `${l.fee.code} ${feeName(l.fee)} × ${l.qty}` + (l.price != null ? ` @ ${l.price}` : '')).join('\n');
      if (!await ask(t('把这些费用加到 D365 工单？') + '\n\n' + list + '\n\n' + t('没填单价的按 D365 价格表算，金额由 D365 算。'), t('添加到 D365 工单'))) return;
      $('#af-ok', box).disabled = true; $('#af-ok', box).textContent = t('正在添加…');
      const res = await safe(() => api('add_order_fees', oid, lines.map(l => ({fee: l.fee, qty: l.qty, price: l.price, description: l.description}))));
      if (!res) { render(); return; }
      if (res.added.length) loadOrderFees(oid);
      if (!res.failed.length) { close(); toast(t('已添加 {{n}} 项费用到 D365', {n: res.added.length})); return; }
      const ok = new Set(res.added.map(a => a.id));
      lines.splice(0, lines.length, ...lines.filter(l => !ok.has(l.fee.id)));
      render();
      toast((res.added.length ? t('已添加 {{n}} 个；', {n: res.added.length}) : '') + t('{{n}} 个没加上：', {n: res.failed.length}) +
        res.failed.map(f => `${f.code} (${f.error})`).join('; '), true);
    };
    render();
  }, {sticky: true});
}

// ======================= 工单详情：故障诊断 → 故障代码（故障部位从 SIS 整机结构里选） =======================
// 同工程师 App：故障部位是 SIS 整机结构上的一条路径（最多 4 级），再选故障模式、归属、处理方式，填补充描述（英文）。
// 维修代码由 D365 按处理方式自动匹配。能加的条件同 D365：「是否存在故障」不是否，派工之后、现场完工及以前
const nodeName = n => (LANG === 'en' ? n.name_en || n.name_zh : n.name_zh || n.name_en) || n.code;

// 工单附件（D365 附件页）：照片按附件类型分组显示缩略图，点开用大图查看器，可以改分类；其他文件点名字用浏览器打开
// 类型代码和名字同 D365 语言包 mcs_serviceorder_filetype_*，按 D365 附件页的顺序
const FILE_TYPES = [['001', '铭牌号'], ['002', '整机远照'], ['003', '工时小时照'], ['004', '故障近照'], ['005', '故障远照'],
  ['006', '换件新旧对比照'], ['007', '出发前里程照'], ['008', '到达后里程照'], ['009', '服务工作单照'], ['010', '拆机设备完工照'],
  ['011', '其他照片'], ['012', '随机附件'], ['013', '与客户合影'], ['014', '收货确认'], ['015', 'OA 报告'], ['016', '客户留言'],
  ['017', '人机合影'], ['101', '电子工单'], ['100', '完工佐证'], ['098', '设备运转时长'], ['099', '免费更换证明单'],
  ['114', 'FIR'], ['115', 'TSI'], ['116', '来料检验报告'], ['117', '开机报告'], ['118', 'Service Ticket'], ['000', '未分类']];
const fileTypeName = code => { const f = FILE_TYPES.find(x => x[0] === code); return f ? t(f[1]) : code || t('未分类'); };
async function loadOrderFiles(oid) {
  const box = $('#od-files'); if (!box) return;
  box.innerHTML = `<div class="muted small">${t('正在从 D365 读取…')}</div>`;
  $('#od-files-refresh').onclick = () => loadOrderFiles(oid);
  const r = await api('order_files', oid).catch(e => ({error: e.message}));
  if (!box.isConnected || (S.curOrder || {}).id !== oid) return;
  showOrderFiles(oid, r);
}

function showOrderFiles(oid, r) {
  const box = $('#od-files');
  if (r.error || r.need_login) { box.innerHTML = `<div class="muted small">${esc(r.error || r.message)}</div>`; return; }
  const photos = r.files.filter(f => f.image && f.url), docs = r.files.filter(f => !f.image && f.url);
  const canAdd = r.editable && r.types.length;
  S.photoDrop = canAdd ? {oid, types: r.types} : null;
  const addBtn = canAdd ? `<button class="link" id="od-files-add">${ic('plus', 'sm')} ${t('添加照片')}</button>
    <span class="muted">${t('也可以把照片直接拖到这里，拖到某一类上就归到那一类')}</span>` : '';
  if (!photos.length && !docs.length) {
    box.innerHTML = `<div class="row small"><span class="muted">${t('这单还没有附件')}</span>${addBtn}</div>`;
    if (canAdd) $('#od-files-add').onclick = () => pickPhotos(fs => photoUploadDialog(oid, r.types, fs));
    return;
  }
  const codes = FILE_TYPES.map(x => x[0]);
  const rank = c => { const i = codes.indexOf(c); return i < 0 ? codes.length - 1 : i; };
  const groups = [...new Set(photos.map(f => f.type))].sort((a, b) => rank(a) - rank(b));
  const list = groups.flatMap(g => photos.filter(f => f.type === g));  // 查看器按分组后的顺序翻页，和缩略图一致
  const label = f => `${fileTypeName(f.type)} · ${f.time}${f.user ? ' · ' + f.user.replace(/@.*/, '') : ''}`;
  const thumbs = g => list.map((f, i) => f.type === g ? `<img src="${esc(f.url)}" data-i="${i}" loading="lazy" alt="" title="${esc(label(f))}">` : '').join('');
  const canEdit = r.editable && photos.length && r.types.length;
  box.innerHTML = `<div class="row small"><span class="muted">${t('{{n}} 张照片', {n: photos.length})}${docs.length ? ' · ' + t('{{n}} 个文件', {n: docs.length}) : ''}</span>
      ${canEdit ? `<button class="link" id="od-files-edit">${t('修改分类')}</button>` : ''}${addBtn}</div>
    <div class="row small file-edit" id="od-files-bar" hidden><span id="od-files-n"></span>
      <button class="primary" id="od-files-next" disabled>${t('选择新分类')}</button><button id="od-files-cancel">${t('取消')}</button></div>
    <div class="file-groups">${groups.map(g => `<div class="file-group" data-type="${esc(g)}"><span class="lbl small">${esc(fileTypeName(g))}</span><div class="ph-thumbs">${thumbs(g)}</div></div>`).join('')}</div>
    ${docs.length ? `<div class="file-group file-docs"><span class="lbl small">${t('其他文件')}</span><div>${docs.map((f, i) =>
      `<div class="small"><button class="link" data-doc="${i}">${ic('file-type-doc', 'sm')} ${esc(f.name)}</button>
        <span class="muted">${esc(fileTypeName(f.type))} · ${esc(f.size)} · ${esc(f.time)}</span></div>`).join('')}</div></div>` : ''}`;
  let picked = null;  // 改分类时选中的照片序号；null 是平时，点照片看大图
  const retype = files => fileTypeDialog(oid, files, r.types);
  const pickMode = on => {
    picked = on ? new Set() : null;
    box.classList.toggle('picking', on);
    $('#od-files-bar').hidden = !on; $('#od-files-edit').hidden = on;
    $$('img.picked', box).forEach(x => x.classList.remove('picked'));
    showPicked();
  };
  const showPicked = () => {
    $('#od-files-n').textContent = picked && picked.size ? t('已选 {{n}} 张', {n: picked.size}) : t('点照片选中，可以选多张');
    $('#od-files-next').disabled = !(picked && picked.size);
  };
  if (canAdd) $('#od-files-add').onclick = () => pickPhotos(fs => photoUploadDialog(oid, r.types, fs));
  if (canEdit) {
    $('#od-files-edit').onclick = () => pickMode(true);
    $('#od-files-cancel').onclick = () => pickMode(false);
    $('#od-files-next').onclick = () => retype([...picked].map(i => list[i]));
  }
  box.onclick = e => {
    const img = e.target.closest('img[data-i]');
    if (img && picked) {
      const i = +img.dataset.i;
      if (!picked.delete(i)) picked.add(i);
      img.classList.toggle('picked', picked.has(i)); showPicked();
      return;
    }
    if (img) {
      viewPhotos(list.map(f => ({thumb: f.url, full: f.url, title: label(f)})), +img.dataset.i, (S.curOrder || {}).service_order_no || '',
        canEdit ? i => retype([list[i]]) : null);
      return;
    }
    const doc = e.target.closest('[data-doc]');
    if (doc) api('open_url', docs[+doc.dataset.doc].url);
  };
  $$('img', box).forEach(img => { img.onerror = () => { img.classList.add('broken'); img.title = t('照片打不开（链接可能已过期，点「从 D365 刷新」）'); }; });
}

// ---------- 上传照片到 D365 附件：拖进工单详情，或点「添加照片」选 ----------
function pickPhotos(done) {
  const inp = document.createElement('input');
  inp.type = 'file'; inp.accept = 'image/*,.heic,.heif'; inp.multiple = true; inp.hidden = true;
  document.body.appendChild(inp);  // 要在页面里，Mac 窗口才会弹出选择框
  inp.onchange = () => { const fs = [...inp.files]; inp.remove(); if (fs.length) done(fs); };
  inp.click();
}

// 浏览器能打开的图片都行；大照片（手机原图）缩到长边 2048、存成 JPG，免得电子工单太大。小的 JPG / PNG 原样上传
const PHOTO_KEEP = 1.5 * 1024 * 1024, PHOTO_SIDE = 2048;
async function preparePhoto(file) {
  const url = URL.createObjectURL(file), img = new Image();
  try {
    await new Promise((ok, bad) => { img.onload = ok; img.onerror = bad; img.src = url; });
  } catch (_) {
    URL.revokeObjectURL(url);
    throw new Error(/\.hei[cf]$/i.test(file.name) ? t('「{{name}}」是 iPhone 的 HEIC 格式，这台电脑打不开，请先转成 JPG', {name: file.name})
      : t('「{{name}}」不是照片，或者文件坏了', {name: file.name}));
  }
  if (/^image\/(jpeg|png)$/.test(file.type) && file.size <= PHOTO_KEEP) return {name: file.name, blob: file, url};
  const k = Math.min(1, PHOTO_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
  const c = document.createElement('canvas');
  c.width = Math.round(img.naturalWidth * k); c.height = Math.round(img.naturalHeight * k);
  const g = c.getContext('2d');
  g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height); g.drawImage(img, 0, 0, c.width, c.height);
  URL.revokeObjectURL(url);
  const blob = await new Promise(ok => c.toBlob(ok, 'image/jpeg', .88));
  return {name: file.name.replace(/\.[^.]*$/, '') + '.jpg', blob, url: URL.createObjectURL(blob)};
}
const blobBase64 = blob => new Promise((ok, bad) => {
  const rd = new FileReader();
  rd.onload = () => ok(rd.result.split(',')[1]); rd.onerror = () => bad(rd.error);
  rd.readAsDataURL(blob);
});

// 选好每张照片的分类再上传；窗口开着时还能继续拖照片进来。某张失败留在窗口里，可以再点上传
function photoUploadDialog(oid, types, files, type = '') {
  const items = [];
  let busy = false, done = 0;
  const opts = cur => `<option value="">${t('请选择')}</option>` + FILE_TYPES.filter(x => types.includes(x[0]))
    .map(x => `<option value="${x[0]}" ${x[0] === cur ? 'selected' : ''}>${esc(t(x[1]))}</option>`).join('');
  modal(`<h2>${t('上传照片到 D365')} <span class="mono">${esc((S.curOrder || {}).service_order_no || '')}</span></h2>
    <div class="row small" id="pu-allrow"><span>${t('全部设为')}</span><select id="pu-all">${opts('')}</select></div>
    <div id="pu-list" class="pu-list"></div>
    <p class="muted small" style="margin:0">${t('文件名会换成分类的英文名，同 D365（换件新旧对比照、服务工作单照、OA 报告保留原文件名）。大照片会先缩小到长边 2048 像素。')}</p>
    <div class="actions"><button id="pu-more" style="margin-right:auto">${ic('plus')}${t('再加照片')}</button>
      <button id="pu-cancel">${t('取消')}</button><button class="primary" id="pu-ok" disabled></button></div>`, (box, close) => {
    const list = $('#pu-list', box), ok = $('#pu-ok', box);
    const finish = () => { items.forEach(x => URL.revokeObjectURL(x.url)); S.photoDialog = null; close(); };
    const state = () => {
      ok.disabled = busy || !items.length || items.some(x => !x.type);
      ok.textContent = busy ? t('正在上传 {{i}} / {{n}}…', {i: Math.min(done + 1, items.total), n: items.total}) : t('上传 {{n}} 张', {n: items.length});
      $('#pu-cancel', box).disabled = $('#pu-more', box).disabled = $('#pu-all', box).disabled = busy;
      $('#pu-allrow', box).hidden = items.length < 2;
    };
    const draw = () => {
      list.innerHTML = items.length ? items.map((x, i) => `<div class="pu-item" data-i="${i}"><img src="${x.url}" alt="" draggable="false">
        <div class="pu-main"><div class="small pu-name" data-raw>${esc(x.name)}</div><select ${busy ? 'disabled' : ''}>${opts(x.type)}</select>
          ${x.error ? `<div class="small pu-err">${esc(x.error)}</div>` : ''}</div>
        <button class="icon subtle" data-rm title="${t('移除')}" ${busy ? 'disabled' : ''}>${ic('x')}</button></div>`).join('')
        : `<div class="empty">${ic('photo')}${t('把照片拖到这里')}</div>`;
      state();
    };
    const add = async (fs, ty = '') => {
      if (busy) return;
      const bad = [];
      for (const f of fs) {
        try { items.push({...await preparePhoto(f), type: types.includes(ty) ? ty : ''}); } catch (e) { bad.push(e.message); }
        if (!box.isConnected) return;
        draw();
      }
      if (bad.length) toast(bad.join('；'), true);
      if (!items.length) finish();
    };
    S.photoDialog = {add, box};
    list.onchange = e => { const it = e.target.closest('.pu-item'); if (it) { items[+it.dataset.i].type = e.target.value; state(); } };
    list.onclick = e => {
      if (!e.target.closest('[data-rm]')) return;
      URL.revokeObjectURL(items.splice(+e.target.closest('.pu-item').dataset.i, 1)[0].url); draw();
    };
    $('#pu-all', box).onchange = e => { if (e.target.value) { items.forEach(x => { x.type = e.target.value; }); draw(); } };
    $('#pu-more', box).onclick = () => pickPhotos(fs => add(fs));
    $('#pu-cancel', box).onclick = finish;
    ok.onclick = async () => {
      busy = true; done = 0; items.total = items.length;
      items.forEach(x => { x.error = ''; }); draw();
      const left = [];
      for (const x of [...items]) {
        try { await api('add_order_photo', oid, x.name, await blobBase64(x.blob), x.type); URL.revokeObjectURL(x.url); }
        catch (e) { x.error = e.message || String(e); left.push(x); }
        done++; items.splice(items.indexOf(x), 1); draw();
      }
      const sent = items.total - left.length;
      busy = false; items.push(...left); draw();
      if (sent) toast(t('已上传 {{n}} 张照片到 D365', {n: sent}));
      if (sent && (S.curOrder || {}).id === oid) loadOrderFiles(oid);
      if (!left.length) finish();
    };
    draw();
    add(files, type);
  }, {sticky: true});
}

// 拖文件进窗口：开着上传窗口就加进去；开着能传照片的工单详情，拖到详情里任何地方都行。别处松手什么也不做（默认会把页面换成那张图）
function initPhotoDrop() {
  let inner = false;  // 页面里自己的图片被拖动时，浏览器也说带着文件，不算
  const hasFiles = e => !inner && e.dataTransfer && [...e.dataTransfer.types].includes('Files');
  const target = e => {
    if (S.photoDialog) return {el: S.photoDialog.box, drop: fs => S.photoDialog.add(fs)};
    const d = $('#drawer'), p = S.photoDrop;
    if ($('.modal') || d.hidden || !p || (S.curOrder || {}).id !== p.oid || !e.target.closest || !e.target.closest('#drawer')) return null;
    const g = e.target.closest('.file-group[data-type]');
    return {el: d, group: g, drop: fs => photoUploadDialog(p.oid, p.types, fs, g ? g.dataset.type : '')};
  };
  let mark = [];
  const show = tg => { mark.forEach(x => x.classList.remove('drop-on')); mark = tg ? [tg.el, tg.group].filter(Boolean) : []; mark.forEach(x => x.classList.add('drop-on')); };
  addEventListener('dragstart', () => { inner = true; });
  addEventListener('dragend', () => { inner = false; });
  addEventListener('mousedown', () => { inner = false; });  // 被拖的图片中途刷新掉了就收不到 dragend
  addEventListener('dragover', e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    const tg = target(e);
    e.dataTransfer.dropEffect = tg ? 'copy' : 'none';
    show(tg);
  });
  addEventListener('dragleave', e => { if (!e.relatedTarget) show(null); });
  addEventListener('drop', e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    const tg = target(e), fs = [...e.dataTransfer.files];
    show(null);
    if (tg && fs.length) tg.drop(fs);
  });
}
initPhotoDrop();

// 改照片分类：files 是选中的照片，types 是这张工单在 D365 里能选的类型
function fileTypeDialog(oid, files, types) {
  const cur = files.every(f => f.type === files[0].type) ? files[0].type : '';
  modal(`<h2>${t('修改照片分类')}</h2>
    <div class="ph-thumbs">${files.map(f => `<img src="${esc(f.url)}" alt="" title="${esc(fileTypeName(f.type))}">`).join('')}</div>
    ${cur ? `<div class="small muted">${t('现在的分类')}: ${esc(fileTypeName(cur))}</div>` : ''}
    <div class="form"><label>${t('新分类')}<select id="ft-type"><option value="">${t('请选择')}</option>${FILE_TYPES.filter(x => types.includes(x[0]) && x[0] !== cur)
      .map(x => `<option value="${x[0]}">${esc(t(x[1]))}</option>`).join('')}</select></label></div>
    <p class="muted small" style="margin:0">${t('同 D365 附件页：改分类时文件名也会换成该分类的英文名，电子工单上印的就是这个名字（换件新旧对比照、服务工作单照、OA 报告保留原文件名）。')}</p>
    <div class="actions"><button data-close>${t('取消')}</button><button class="primary" id="ft-ok" disabled>${t('保存到 D365')}</button></div>`, (box, close) => {
    const sel = $('#ft-type', box), ok = $('#ft-ok', box);
    $('[data-close]', box).onclick = close;
    sel.onchange = () => { ok.disabled = !sel.value; };
    ok.onclick = async () => {
      ok.disabled = sel.disabled = true; ok.textContent = t('正在写入 D365…');
      const r = await safe(() => api('set_file_type', oid, files.map(f => f.id), sel.value));
      if (!r) {  // 可能已经改了一部分，重新读一遍
        ok.disabled = sel.disabled = false; ok.textContent = t('保存到 D365');
        if ((S.curOrder || {}).id === oid) loadOrderFiles(oid);
        return;
      }
      close();
      toast(t('已改 {{n}} 张照片的分类', {n: r.changed}));
      if ((S.curOrder || {}).id === oid && $('#od-files')) showOrderFiles(oid, r);
    };
  });
}

async function loadOrderFaults(oid) {
  const box = $('#od-faults'); if (!box) return;
  box.innerHTML = `<div class="muted small">${t('正在从 D365 读取…')}</div>`;
  const r = await api('order_faults', oid).catch(e => ({error: e.message}));
  if (!box.isConnected || (S.curOrder || {}).id !== oid) return;
  if (r.error || r.need_login) { box.innerHTML = `<div class="muted small">${esc(r.error || r.message)}</div>`; return; }
  const code = (S.curOrder || {}).d365_status_code;
  box.innerHTML = `<div class="row"><span class="muted small">${t('共 {{n}} 条', {n: r.faults.length})}</span>
      <button class="link" id="od-faults-refresh" style="margin-left:auto">${ic('refresh', 'sm')} ${t('从 D365 刷新')}</button></div>
    ${feesOpen(code) ? `<div class="row"><button id="od-fault-add">${ic('plus')}${t('添加故障代码（SIS）')}</button>
      <span class="muted small">${t('故障部位从 SIS 整机结构里选，维修代码由 D365 自动匹配')}</span></div>` : ''}
    ${r.faults.length ? r.faults.map(f => `<div class="prog">
      <div class="row small"><b class="mono">${esc(f.no)}</b>${f.source ? `<span class="tag">${esc(f.source.toUpperCase())}</span>` : ''}
        <span class="muted">${esc(f.created)}</span></div>
      <div>${f.path.map(n => esc(n.name || n.code)).join(' <span class="muted">›</span> ')}</div>
      <div class="small muted">${[f.mode && t('故障模式') + ': ' + esc(tt(f.mode)), f.handling && t('处理方式') + ': ' + esc(tt(f.handling)),
        f.attribution && t('故障归属') + ': ' + esc(tt(f.attribution)), f.repair_code && t('维修代码') + ': ' + esc(tt(f.repair_code))].filter(Boolean).join(' · ')}</div>
      ${f.description ? `<div class="prog-text" data-raw>${esc(f.description)}</div>` : ''}</div>`).join('')
      : `<div class="muted small">${t('这单还没有故障代码')}</div>`}`;
  $('#od-faults-refresh').onclick = () => loadOrderFaults(oid);
  if ($('#od-fault-add')) $('#od-fault-add').onclick = () => addFaultDialog(oid);
}

function addFaultDialog(oid) {
  modal(`<h2>${t('添加故障代码（SIS）')}</h2>
    <p class="muted small" style="margin:0">${t('同工程师 App：在 SIS 里按这台机器的整机结构一级级选到出故障的部位（至少选到系统，最多 4 级），再选故障模式、故障归属、处理方式，补充描述用英文写。维修代码由 D365 按处理方式自动匹配。')}</p>
    <div id="fa-body"><div class="empty">${t('正在从 D365 读取…')}</div></div>
    <div class="actions"><button data-close>${t('取消')}</button><button class="primary" id="fa-ok" disabled>${t('添加到 D365 工单')}</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const opt = await safe(() => api('fault_options', oid));
    if (!opt) { close(); return; }
    if (opt.blocker) { $('#fa-body', box).innerHTML = `<div class="check bad">${esc(opt.blocker)}</div>`; return; }
    const eq = opt.equipment || (S.curOrder || {}).serial || '';
    const path = [];     // 选中的部位：[{node, kids}]，第一个是整机
    let level = [];      // 当前这一级可以选的
    const lbl = o => LANG === 'en' ? o.en : o.zh;
    $('#fa-body', box).innerHTML = `
      <div class="row small"><span class="muted">${t('设备')}</span><b class="mono">${esc(eq) || '—'}</b></div>
      <div id="fa-sis"></div>
      <div class="sec small">${t('故障部位')}</div>
      <div id="fa-crumb" class="row small"></div>
      <div class="row"><input id="fa-filter" type="search" placeholder="${t('在这一级里筛选')}" style="flex:1"></div>
      <div id="fa-level" class="table-wrap" style="max-height:30vh;min-height:60px"></div>
      <div class="form two">
        <label>${t('故障模式')} *<select id="fa-mode"><option value="">${t('请选择')}</option>
          ${opt.modes.map(m => `<option value="${esc(m.id)}">${m.common ? '★ ' : ''}${esc(m.code)} · ${esc(m.name)}</option>`).join('')}</select></label>
        <label>${t('处理方式')} *<select id="fa-hm" data-plain><option value="">${t('请选择')}</option>
          ${opt.handlings.map(o => `<option value="${o.value}">${esc(lbl(o))}</option>`).join('')}</select></label>
        <label class="wide">${t('故障归属')} *<select id="fa-at" data-plain><option value="">${t('请选择')}</option>
          ${opt.attributions.map(o => `<option value="${o.value}">${esc(lbl(o))}</option>`).join('')}</select></label>
        <label class="wide">${t('故障补充描述（英文）')}<textarea id="fa-desc" rows="3" maxlength="2000"></textarea></label>
      </div>`;
    searchable($('#fa-mode', box));
    const sync = () => {
      const ok = path.length >= 2 && $('#fa-mode', box).value && $('#fa-hm', box).value && $('#fa-at', box).value;
      $('#fa-ok', box).disabled = !ok;
    };
    const drawCrumb = () => {
      $('#fa-crumb', box).innerHTML = path.length ? path.map((p, i) => `<button class="link" data-crumb="${i}">${esc(nodeName(p.node))}</button>`).join(' <span class="muted">›</span> ')
        : `<span class="muted">${t('还没选')}</span>`;
    };
    const drawLevel = () => {
      const f = $('#fa-filter', box).value.trim().toLowerCase();
      const rows = level.filter(n => !f || (n.name_en + ' ' + n.name_zh + ' ' + n.code).toLowerCase().includes(f));
      $('#fa-level', box).innerHTML = path.length >= 4 ? `<div class="empty">${t('已经选到第 4 级（D365 最多记 4 级）')}</div>`
        : rows.length ? `<table class="grid compact"><tbody>${rows.map(n => `<tr class="click" data-node="${esc(n.id)}"><td class="mono small nowrap">${esc(n.code)}</td>
            <td>${esc(nodeName(n))}${LANG === 'en' || !n.name_en ? '' : `<span class="muted small"> · ${esc(n.name_en)}</span>`}</td></tr>`).join('')}</tbody></table>`
        : `<div class="empty">${level.length ? t('没有符合的') : t('这一级下面没有更细的部位了，可以直接提交')}</div>`;
      drawCrumb(); sync();
    };
    const loading = () => { $('#fa-level', box).innerHTML = `<div class="empty">${t('正在查 SIS…')}</div>`; };
    const sisFail = r => {
      if (r && r.need_login) { loginPrompt($('#fa-sis', box), 'SIS', 'sis_login', t('SIS 登录 12 小时有效'), start); $('#fa-level', box).innerHTML = ''; return true; }
      return false;
    };
    const start = async () => {
      $('#fa-sis', box).innerHTML = '';
      if (!eq) { $('#fa-level', box).innerHTML = `<div class="check bad">${t('这单没有设备编号，查不了 SIS')}</div>`; return; }
      loading();
      const r = await api('sis_structure', eq).catch(e => ({error: e.message}));
      if (sisFail(r)) return;
      if (r.error) { $('#fa-level', box).innerHTML = `<div class="check bad">${esc(r.error)}</div>`; return; }
      const root = r.nodes.find(n => n.level === 1);
      if (!root) { $('#fa-level', box).innerHTML = `<div class="check bad">${t('SIS 里没有这台机器的整机结构，不能按 SIS 选故障部位（请到 D365 里加）')}</div>`; return; }
      path.splice(0, path.length, {node: root, kids: r.nodes.filter(n => n.level === 2)});
      level = path[0].kids; drawLevel();
    };
    const pick = async node => {
      path.push({node, kids: []});
      $('#fa-filter', box).value = '';
      if (path.length >= 4) { level = []; drawLevel(); return; }
      loading();
      const r = await api('sis_children', eq, node).catch(e => ({error: e.message}));
      if (sisFail(r)) return;
      path[path.length - 1].kids = level = (r.nodes || []);
      drawLevel();
      if (r.error) toast(r.error, true);
    };
    box.addEventListener('click', e => {
      const tr = e.target.closest('[data-node]');
      if (tr) { const n = level.find(x => x.id === tr.dataset.node); if (n) pick(n); return; }
      const c = e.target.closest('[data-crumb]');
      if (c) { path.splice(+c.dataset.crumb + 1); level = path[path.length - 1].kids; $('#fa-filter', box).value = ''; drawLevel(); }
    });
    $('#fa-filter', box).oninput = drawLevel;
    ['#fa-mode', '#fa-hm', '#fa-at'].forEach(id => ($(id, box).onchange = sync));
    $('#fa-ok', box).onclick = async () => {
      const mode = opt.modes.find(m => m.id === $('#fa-mode', box).value);
      const hm = opt.handlings.find(o => String(o.value) === $('#fa-hm', box).value);
      const summary = path.map(p => nodeName(p.node)).join(' › ') + '\n' + t('故障模式') + ': ' + mode.code + ' ' + mode.name + '\n' + t('处理方式') + ': ' + lbl(hm);
      if (!await ask(t('在 D365 工单上加这条故障代码？') + '\n\n' + summary, t('添加到 D365 工单'))) return;
      $('#fa-ok', box).disabled = true; $('#fa-ok', box).textContent = t('正在提交 D365…');
      const res = await safe(() => api('add_order_fault', oid, {
        path: path.map(p => ({code: p.node.code, name_en: p.node.name_en, name_zh: p.node.name_zh})),
        mode: mode.id, attribution: $('#fa-at', box).value, handling: $('#fa-hm', box).value, description: $('#fa-desc', box).value}));
      $('#fa-ok', box).textContent = t('添加到 D365 工单');
      if (!res) { sync(); return; }
      close();
      toast(t('已在 D365 加故障代码 {{no}}', {no: res.added.no}) + (res.added.repair_code_matched ? '' : ' ' + t('（维修代码没有自动匹配上，可以到 D365 里补）')));
      loadOrderFaults(oid);
    };
    drawCrumb();
    start();
  }, {sticky: true});
}

// ======================= 工作量 =======================
// 预设时间段 → [起, 止]
function workloadRange(p) {
  const today = S.boot.today, d = new Date(today + 'T00:00:00'), wd = (d.getDay() + 6) % 7;
  const mon = addDays(today, -wd), ym = today.slice(0, 8);
  const lastMonthEnd = addDays(ym + '01', -1);
  return ({
    week: [mon, addDays(mon, 6)], lastweek: [addDays(mon, -7), addDays(mon, -1)],
    month: [ym + '01', addDays(fmtDate(new Date(d.getFullYear(), d.getMonth() + 1, 1)), -1)],
    lastmonth: [lastMonthEnd.slice(0, 8) + '01', lastMonthEnd], 30: [addDays(today, -29), today], year: [today.slice(0, 5) + '01-01', today],
  })[p];
}
const hrs = v => v == null ? '<span class="muted">—</span>' : `${v}`;
const SCHED_ORDER = ['外出', '驻点', '在岗', '空闲', '休假', '培训', '休息'];

async function loadWorkload() {
  if (!$('#w-from').value) { const [a, b] = workloadRange('month'); $('#w-from').value = a; $('#w-to').value = b; }
  const from = $('#w-from').value, to = $('#w-to').value;
  if (!from || !to) return;
  const r = await safe(() => api('workload', from, to));
  if (!r) return;
  S.wl = r;
  $('#w-help').textContent = t('回看任意时间段每位工程师的排班和工单。上门按 实际到达 → 出发 → 计划上门 算日期（和排班表一致）；现场工时 = 到达 → 现场完工，单次超过 {{h}} 小时的多半是完工没及时提交，不计入工时、单独计数；响应 = 派工 → 到达；超期 = 到达晚于预约上门（考核截止）。排班只算工作日、按整天算：当天有派单算外出，否则看排班表；周末的上门工单照样计入工单数和工时。点一行看这位工程师的排班日历和工单明细。', {h: r.max_onsite_h});
  const tot = r.total;
  $('#w-kpis').innerHTML = kpiHtml(t('上门工单'), tot.visits, '{{n}} 单') + kpiHtml(t('完工'), tot.completed, '{{n}} 单') +
    kpiHtml(t('现场工时'), tot.onsite_h, '{{n}} 小时', {extra: tot.onsite_long ? `<span class="muted small">${t('另有 {{n}} 单超 {{h}}h 未计', {n: tot.onsite_long, h: r.max_onsite_h})}</span>` : ''}) +
    kpiHtml(t('超期'), tot.late, '{{n}} 单', {cls: tot.late ? 'z' : ''}) +
    kpiHtml(t('周末上门'), tot.weekend_visits, '{{n}} 单', {extra: `<span class="muted small">${t('已含在上门工单里')}</span>`}) +
    kpiHtml(t('配件消耗'), qty(tot.parts_used), '{{n}} 件') + kpiHtml(t('收费配件'), money(tot.charge, r.currency), '');
  const days = n => t('{{n}} 天', {n});
  $('#w-table').innerHTML = `<thead><tr><th>${t('工程师')}</th><th>${t('类型')}</th><th>${t('上门工单')}</th><th>${t('上门天数')}</th><th>${t('完工')}</th>
    <th title="${t('到达 → 现场完工')}">${t('现场工时 (h)')}</th><th>${t('单均 (h)')}</th><th title="${t('派工 → 到达')}">${t('平均响应 (h)')}</th><th>${t('超期')}</th>
    <th title="${t('已含在上门工单里')}">${t('周末上门')}</th><th>${t('配件消耗')}</th><th>${t('收费金额')}</th>
    <th title="${t('只算工作日，按整天算')}">${t('排班（{{n}} 个工作日）', {n: r.workdays})}</th></tr></thead><tbody>` + (r.rows.length ? r.rows.map(g => {
      const bar = g.in_table ? `<div class="wl-bar">${SCHED_ORDER.filter(s => g.sched[s]).map(s =>
        `<span class="st-${s}" style="flex:${g.sched[s]}" title="${esc(tt(s))} ${days(g.sched[s])}"></span>`).join('')}</div>
        <div class="muted small">${SCHED_ORDER.filter(s => g.sched[s]).map(s => `${esc(tt(s))} ${days(g.sched[s])}`).join(' · ')}</div>`
        : `<span class="muted small">${t('人员表外（没有排班）')}</span>`;
      return `<tr class="click ${S.wlKey === g.key ? 'sel' : ''}" data-wk="${esc(g.key)}">
        <td class="nowrap"><b>${esc(g.name)}</b>${g.active ? '' : `<span class="tag">${t('已停用')}</span>`}${g.in_table ? '' : `<span class="tag">${t('人员表外')}</span>`}</td>
        <td>${esc(tt(g.type))}</td><td><b>${g.visits}</b></td><td>${g.visit_days}</td><td>${g.completed}</td>
        <td>${g.onsite_h}${g.onsite_long ? ` <span class="muted small" title="${esc(t('单次超过 {{h}} 小时，未计入', {h: r.max_onsite_h}))}">${t('+{{n}} 单未计', {n: g.onsite_long})}</span>` : ''}</td>
        <td>${hrs(g.onsite_avg)}</td><td>${hrs(g.response_avg)}</td><td class="${g.late ? 'bad' : ''}">${g.late}</td>
        <td>${g.weekend_visits || '<span class="muted">0</span>'}</td>
        <td>${qty(g.parts_used)}</td><td class="nowrap">${g.charge ? money(g.charge, r.currency) : '<span class="muted">—</span>'}</td>
        <td style="min-width:220px">${bar}</td></tr>`;
    }).join('') : `<tr><td class="empty" colspan="13">${t('这段时间没有数据')}</td></tr>`) + '</tbody>';
  if (S.wlKey && r.rows.some(g => g.key === S.wlKey)) loadWorkloadDetail(S.wlKey); else { S.wlKey = null; $('#w-detail').innerHTML = ''; }
}

async function loadWorkloadDetail(key) {
  S.wlKey = key;
  $$('#w-table tr[data-wk]').forEach(tr => tr.classList.toggle('sel', tr.dataset.wk === key));
  const r = await safe(() => api('workload_detail', key, $('#w-from').value, $('#w-to').value));
  if (!r) return;
  // 排班日历：一行一周，只列工作日，每天一格
  let cal = '';
  if (r.calendar.length) {
    const weeks = [];
    for (const c of r.calendar) {
      const mon = addDays(c.day, -c.weekday);
      if (!weeks.length || weeks[weeks.length - 1].mon !== mon) weeks.push({mon, days: Array(5).fill(null)});
      weeks[weeks.length - 1].days[c.weekday] = c;
    }
    cal = `<table class="wl-cal"><thead><tr>${[1, 2, 3, 4, 5].map(w => `<th>${weekday(w)}</th>`).join('')}</tr></thead><tbody>` +
      weeks.map(w => '<tr>' + w.days.map(c => c ? `<td class="${c.day === S.boot.today ? 'today' : ''}">
        <div class="d">${esc(c.day.slice(5).replace('-', '/'))}</div>
        <div class="half st-${esc(c.status)}" title="${esc(tt(c.status))}${c.n ? ', ' + esc(t('{{n}} 单', {n: c.n})) : ''}">${esc(tt(c.status))}${c.n ? ` · ${esc(t('{{n}} 单', {n: c.n}))}` : ''}</div></td>`
        : '<td class="blank"></td>').join('') + '</tr>').join('') + '</tbody></table>';
  }
  const rows = r.orders;
  $('#w-detail').innerHTML = `<header class="bar sub"><h2>${esc(r.name)} · ${esc($('#w-from').value)} ${t('至')} ${esc($('#w-to').value)}</h2>
      <span class="muted small">${t('点工单查看详情；排班表也可以往前翻到任意一周')}</span></header>
    ${cal || `<p class="muted small">${t('人员表外的工程师没有排班记录，只统计工单。')}</p>`}
    <div class="table-wrap"><table class="grid compact"><thead><tr><th>${t('上门')}</th><th>${t('服务订单号')}</th><th>${t('Udesk 工单号')}</th><th>${t('客户')}</th><th>${t('D365 状态')}</th>
      <th>${t('派工')}</th><th>${t('到达')}</th><th>${t('现场完工')}</th><th>${t('现场工时 (h)')}</th><th>${t('响应 (h)')}</th><th>${t('预约上门（截止）')}</th><th>${t('配件消耗')}</th><th>${t('收费')}</th></tr></thead><tbody>` +
    (rows.length ? rows.map(o => `<tr class="click" data-order="${o.id}">
      <td class="nowrap">${o.visit_in ? visitText(o.visit) : `<span class="muted small">${t('只算完工')}</span>`}</td>
      <td class="mono nowrap">${esc(o.service_order_no)}</td><td class="mono nowrap">${esc(o.udesk_no)}</td><td>${esc(o.customer)}</td>
      <td class="nowrap">${esc(o.d365_status)}</td><td class="nowrap small">${esc(o.dispatch_time)}</td>
      <td class="nowrap small">${esc(o.arrival_time)}</td><td class="nowrap small">${esc(o.complete_time)}</td>
      <td>${o.onsite_h == null ? '<span class="muted">—</span>' : o.onsite_long ? `<span class="warn" title="${esc(t('超过 {{h}} 小时，未计入工时', {h: r.max_onsite_h}))}">${o.onsite_h}</span>` : o.onsite_h}</td>
      <td>${hrs(o.response_h)}</td><td class="nowrap">${esc(o.appointment)}${o.late ? ' ' + riskBadge(o.risk) : ''}</td>
      <td>${o.parts_used ? qty(o.parts_used) : '<span class="muted">—</span>'}</td>
      <td class="nowrap">${o.charge ? money(o.charge, o.currency) : '<span class="muted">—</span>'}</td></tr>`).join('')
      : `<tr><td class="empty" colspan="13">${t('这段时间没有工单')}</td></tr>`) + '</tbody></table></div>';
}

// 导出：桌面模式已保存到文件；网页模式由浏览器下载
function saveFile(r) {
  if (r.saved) { toast(t('已导出到 {{path}}', {path: r.path})); return; }
  if (!r.b64) return;
  const a = document.createElement('a');
  const mime = /\.docx$/i.test(r.name) ? 'wordprocessingml.document' : 'spreadsheetml.sheet';
  a.href = `data:application/vnd.openxmlformats-officedocument.${mime};base64,` + r.b64;
  a.download = r.name; a.click();
}

// ======================= 人员 =======================
async function loadPeople() {
  await refreshEngineers();
  const rows = S.engineers;
  $('#p-table').innerHTML = `<thead><tr><th style="width:50px">${t('序号')}</th><th>${t('姓名')}</th><th style="width:120px">${t('类型')}</th><th>${t('联系电话')}</th>
    <th>${t('备注')}</th><th>${t('D365 别名')}</th><th style="width:170px"></th></tr></thead><tbody>` + rows.map((e, i) => `<tr data-id="${e.id}">
    <td>${i + 1}</td><td><input data-k="name" value="${esc(e.name)}"></td>
    <td><select data-k="type"><option value="外勤" ${e.type === '外勤' ? 'selected' : ''}>${t('外勤')}</option><option value="驻点" ${e.type === '驻点' ? 'selected' : ''}>${t('驻点')}</option></select></td>
    <td><input data-k="phone" value="${esc(e.phone)}"></td><td><input data-k="remark" value="${esc(e.remark)}"></td>
    <td><input data-k="aliases" value="${esc(e.aliases)}" placeholder="如 Lee Ryan"></td>
    <td class="nowrap"><button class="link" data-mv="-1">上移</button><button class="link" data-mv="1">下移</button>
      <button class="link danger" data-rm>删除</button></td></tr>`).join('') + '</tbody>';
  // 已停用（有历史排班的人删除后会停用，保留历史，可恢复）
  const off = (await api('list_engineers', true)).filter(e => !e.active);
  $('#p-off').innerHTML = off.length ? `<header class="bar sub"><h2>已停用</h2>
      <span class="muted small">不再出现在排班表、今日查询里；历史排班和工作量仍保留（工作量页、往前翻排班表都能看到）</span></header>
    <div class="row chips">${off.map(e => `<span class="off-chip">${esc(e.name)} <span class="muted small">${esc(tt(e.type))}</span>
      <button class="link" data-restore="${e.id}">恢复</button></span>`).join('')}</div>` : '';
}

async function savePersonRow(tr) {
  const data = {id: +tr.dataset.id};
  $$('[data-k]', tr).forEach(i => (data[i.dataset.k] = i.value));
  await safe(async () => { await api('save_engineer', data); await refreshEngineers(); toast(t('已保存')); });
}

// ======================= 设置 =======================
async function loadSettings() {
  const b = await api('bootstrap');
  S.boot = b;
  const f = $('#set-form');
  for (const el of f.elements) {
    if (!el.name || !(el.name in b.settings)) continue;
    if (el.type === 'checkbox') el.checked = !!b.settings[el.name]; else el.value = b.settings[el.name];
  }
  renderSites();
  updateSyncState();
  // iWMS、SIS 查得快，打开设置就看一下；D365 看同步状态，要确认点「检查」
  checkSite('iwms');
  checkSite('sis');
  checkSite('gsc');
  checkSite('wp');
}

async function saveSettings(e) {
  e.preventDefault();
  const data = {};
  for (const el of e.target.elements) {
    if (!el.name) continue;
    data[el.name] = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value.trim();
  }
  await safe(async () => { S.boot.settings = await api('save_settings', data); toast(t('设置已保存')); });
}

function setLogin(ok, msg) {
  const p = $('#login-state');
  p.className = 'pill ' + (ok === true ? 'ok' : ok === false ? 'bad' : '');
  p.textContent = ok === true ? t('D365：已登录') : ok === false ? t('D365：未登录') : t('D365：未检查');
  setSite('d365', ok, msg);
}

// 设置页「系统登录」：各系统都由本人在软件的浏览器窗口里登录
const SITES = [
  {key: 'd365', name: 'D365', use: '同步工单、派工、配件和借料', hint: '公司账号 + MFA；没登录时点「同步 D365」也会弹出登录窗口'},
  {key: 'iwms', name: 'iWMS', use: '查英国各仓的配件库存和库位', hint: '三一统一登录，约 24 小时有效；登录后自动切到「海外iWMS查询」角色'},
  {key: 'sis', name: 'SIS', use: '查配件图片', hint: '账号 + 验证码，12 小时有效'},
  {key: 'gsc', name: 'GSC', use: '维修三快（GSC 指挥中心的维修调度）', hint: '三一统一登录'},
  {key: 'wp', name: 'WorkPal', use: 'WorkPal 同步（工程师只用 WorkPal）', hint: 'WorkPal 账号密码；登录后自动续期'},
];

function renderSites() {
  if ($('#sites').childElementCount) return;
  $('#sites').innerHTML = SITES.map(s => `<div class="site" data-site="${s.key}">
    <div class="row"><b>${s.name}</b><span class="muted small">${esc(t(s.use))}</span>
      <span class="pill" data-st style="margin-left:auto">${t('未检查')}</span></div>
    <div class="row"><span class="muted small" data-msg>${esc(t(s.hint))}</span>
      <button data-check style="margin-left:auto">${t('检查')}</button><button class="primary" data-login>${esc(t('登录 {{what}}', {what: s.name}))}</button></div>
  </div>`).join('');
  $('#sites').onclick = e => {
    const el = e.target.closest('[data-site]'); if (!el) return;
    if (e.target.closest('[data-check]')) checkSite(el.dataset.site);
    if (e.target.closest('[data-login]')) loginSite(el.dataset.site);
  };
}

// ok：true 已登录 / false 未登录 / null 没查到（网络等）/ undefined 未检查
function setSite(key, ok, msg) {
  const el = $(`#sites [data-site="${key}"]`); if (!el) return;
  const st = $('[data-st]', el);
  st.className = 'pill ' + (ok === true ? 'ok' : ok === false ? 'bad' : '');
  st.textContent = ok === true ? t('已登录') : ok === false ? t('未登录') : ok === null ? t('没查到') : t('未检查');
  if (msg !== undefined) $('[data-msg]', el).textContent = msg;
}

async function checkSite(key) {
  const el = $(`#sites [data-site="${key}"]`);
  $('[data-msg]', el).textContent = t('检查中…');
  const r = await safe(() => api('site_status', key));
  if (!r) { $('[data-msg]', el).textContent = ''; return; }
  if (key === 'd365') setLogin(r.ok, r.message); else setSite(key, r.ok, r.message);
}

async function loginSite(key) {
  const el = $(`#sites [data-site="${key}"]`), b = $('[data-login]', el);
  if (key === 'd365') {
    // D365 登录走同步流程：登录成功后自动关窗并同步一次
    if (!await safe(() => api('login_d365'))) { toast(t('正在同步或登录中，请稍候')); return; }
    $('[data-msg]', el).textContent = t('已弹出登录窗口，登录成功后会自动关闭并开始同步。');
    S.wasRunning = true;
    updateSyncState();
    return;
  }
  const label = b.textContent;
  b.disabled = true; b.textContent = t('请在弹出的窗口里登录…');
  $('[data-msg]', el).textContent = t('已弹出登录窗口，登录成功后会自动关闭。');
  const r = await safe(() => api(`${key}_login`));
  b.disabled = false; b.textContent = label;
  if (r && r.logged_in) toast(t('{{what}} 已登录', {what: SITES.find(s => s.key === key).name}));
  checkSite(key);
}

// ======================= WorkPal 同步 =======================
const WP_STATE = {open: '同步中', done: '已完工', cancelled: '已取消', handed_off: '已停止', error: '出错暂停'};
let wpTimer;

async function loadWp(checkAccounts = true) {
  const st = await safe(() => api('wp_state'));
  if (!st) return;
  const f = $('#wp-form');
  if (!f.dataset.filled) {  // 本机的设置（服务器地址、常驻）
    const set = (await api('bootstrap')).settings;
    for (const el of $$('[data-local]', f)) el.type === 'checkbox' ? (el.checked = !!set[el.name]) : (el.value = set[el.name] || '');
    $('#wp-autostart').hidden = !set.autostart_supported;
    f.dataset.filled = '1';
  }
  if (st.settings && f.dataset.syncFrom !== (st.remote || 'local')) fillWpSync(st.settings, st.remote || 'local');
  renderWp(st);
  if (checkAccounts && !st.remote_error) checkWp();
  clearTimeout(wpTimer);
  const waiting = st.d365_login && st.d365_login.state === 'waiting';
  wpTimer = setTimeout(() => S.view === 'wp' && loadWp(waiting), st.running || waiting ? 2500 : 15000);
}

function fillWpSync(set, from) {
  const f = $('#wp-form');
  for (const el of f.elements) {
    if (!el.name || el.hasAttribute('data-local') || !(el.name in set)) continue;
    if (el.type === 'checkbox') el.checked = !!set[el.name]; else el.value = set[el.name] ?? '';
  }
  f.dataset.syncFrom = from;
}

// D365 / WorkPal 能不能用（连着服务器时是服务器上的）
async function checkWp() {
  const r = await api('wp_check').catch(() => null);
  S.wpCheck = r;
  if (S.wpState) renderWhere(S.wpState);
}

function renderWhere(st) {
  const el = $('#wp-where'), c = S.wpCheck || {};
  if (st.remote_error) {
    el.innerHTML = `<div class="check warn-box" style="white-space:pre-wrap">${esc(st.remote_error)}</div>`;
    return;
  }
  const mark = x => !x ? `<span class="pill">${t('未检查')}</span>` : x.ok ? `<span class="pill ok">${t('已登录')}</span>`
    : x.ok === false ? `<span class="pill bad">${t('未登录')}</span>` : `<span class="pill" title="${esc(x.message || '')}">${t('没查到')}</span>`;
  const flow = st.d365_login || {};
  el.innerHTML = `<div class="row"><b>${st.remote ? esc(t('在服务器 {{target}} 上同步', {target: st.remote})) : esc(t('在这台电脑上同步'))}</b>
      ${st.remote ? `<span class="muted small">${esc(t('服务端 v{{v}} · {{time}} 启动', {v: st.version, time: (st.started || '').slice(5, 16)}))}</span>` : ''}</div>
    <div class="row"><span>D365</span>${mark(c.d365)}<button data-wp-login="d365">${esc(t('登录 {{what}}', {what: 'D365'}))}</button>
      <span style="margin-left:16px">WorkPal</span>${mark(c.wp)}<button data-wp-login="wp">${esc(t('登录 {{what}}', {what: 'WorkPal'}))}</button></div>
    ${flow.state === 'waiting' && flow.message ? `<div class="check warn-box">${esc(flow.message)}</div>` : ''}
    ${flow.state === 'failed' ? `<div class="check warn-box">${esc(t('D365 登录失败：{{e}}', {e: flow.message}))}</div>` : ''}
    ${st.need_login ? `<div class="check warn-box">${esc(t('{{system}} 未登录或登录已过期，同步暂停，请点上面的登录。', {system: st.need_login}))}</div>` : ''}`;
}

function renderWp(st) {
  S.wpState = st;
  const errors = (st.links || []).filter(x => x.state === 'error').length;
  $('#wp-badge').hidden = !errors; $('#wp-badge').textContent = errors;
  $('#wp-run').disabled = !!st.running || !!st.remote_error;
  $('#wp-msg').textContent = st.running ? t('同步中…') : (st.last_run ? st.last_run.slice(5, 16) + ' ' : '') + (st.message || '');
  renderWhere(st);
  $('#wp-table').innerHTML = st.links.length ? `<thead><tr><th>${t('D365 订单号')}</th><th>${t('WorkPal 工单')}</th><th>${t('工程师')}</th>
    <th>${t('客户')}</th><th>${t('D365 状态')}</th><th>${t('同步')}</th><th>${t('更新时间')}</th><th></th></tr></thead><tbody>` + st.links.map(x => `
    <tr><td class="nowrap"><button class="link mono" data-wp-d365="${esc(x.d365_id)}" title="${esc(t('查看 D365 订单信息'))}">${esc(x.order_no)}</button></td>
      <td class="nowrap">${x.wp_job_id ? `<button class="link mono" data-wp-job="${esc(x.d365_id)}" title="${esc(t('查看 WorkPal 工单信息'))}">${esc(x.wp_job_ref || x.wp_job_id)}</button>` : ''}</td>
      <td class="nowrap">${esc(x.engineer)}</td><td class="cust"><div class="clamp" title="${esc(x.customer)}">${esc(x.customer)}</div></td>
      <td class="nowrap">${esc(x.d365_status_name || '')}</td>
      <td><span class="badge wp-state-${esc(x.state)}">${esc(t(WP_STATE[x.state] || x.state))}</span>${x.error ? `<div class="muted small wrap" data-raw>${esc(x.error)}</div>` : ''}</td>
      <td class="nowrap small">${esc((x.updated_at || '').slice(5, 16))}</td>
      <td class="nowrap">${x.state === 'error' ? `<button data-wp-retry="${esc(x.d365_id)}">${t('重试')}</button>` : ''}${
        x.state === 'open' || x.state === 'error' ? `<button data-wp-stop="${esc(x.d365_id)}" title="${esc(t('这单不再同步，之后在 D365 里自己处理'))}">${t('停止同步')}</button>` : ''}</td></tr>`).join('') + '</tbody>'
    : `<tr><td class="empty">${ic('arrows-exchange')}${t('还没有同步的单。启用同步后，D365 派给试点工程师的新单会出现在这里。')}</td></tr>`;
  renderWpLog();
}

// 同步日志：按分类筛选（需要处理 = 警告和错误）、点订单号只看这一单，按天分组
const WP_LOG_KINDS = [['order', '工单'], ['status', '状态'], ['parts', '配件'], ['note', '备注'], ['photo', '照片'], ['van', '用车'], ['system', '系统']];
function renderWpLog() {
  const all = (S.wpState && S.wpState.log) || [], f = S.wpLogFilter || (S.wpLogFilter = {kind: '', order: ''});
  const byOrder = all.filter(l => !f.order || l.order_no === f.order);
  const attention = l => l.level === 'warn' || l.level === 'error';
  const count = k => byOrder.filter(l => k === 'attention' ? attention(l) : !k || l.kind === k).length;
  const chip = (k, label) => `<button class="chip ${f.kind === k ? 'on' : ''}" data-log-kind="${k}">${esc(t(label))} <b>${count(k)}</b></button>`;
  $('#wp-log-chips').innerHTML = chip('', '全部') + chip('attention', '需要处理')
    + WP_LOG_KINDS.filter(([k]) => count(k)).map(([k, label]) => chip(k, label)).join('');
  $('#wp-log-order').innerHTML = f.order ? `<button class="chip on" data-log-order="">${esc(t('只看 {{no}}', {no: f.order}))} ✕</button>` : '';
  const rows = byOrder.filter(l => f.kind === 'attention' ? attention(l) : !f.kind || l.kind === f.kind);
  const kindName = Object.fromEntries(WP_LOG_KINDS);
  let day = '';
  $('#wp-log').innerHTML = rows.map(l => {
    const d = (l.at || '').slice(5, 10), head = d !== day ? `<div class="wl-day">${esc(d)}</div>` : '';
    day = d;
    return head + `<div class="wl wl-${esc(l.level)}"><span class="wl-time">${esc((l.at || '').slice(11, 16))}</span>
      <span class="wl-kind wl-k-${esc(l.kind || '')}">${esc(t(kindName[l.kind] || '其他'))}</span>
      ${l.order_no ? `<button class="wl-order mono" data-log-order="${esc(l.order_no)}" title="${esc(t('只看这一单'))}">${esc(l.order_no)}</button>` : '<span></span>'}
      <span class="wl-msg">${esc(l.msg)}</span></div>`;
  }).join('') || `<div class="muted">${esc(t('（暂无）'))}</div>`;
}

async function wpLogin(which) {
  if (which === 'wp') {
    toast(t('请在弹出的窗口里登录 {{what}}…', {what: 'WorkPal'}));
    const r = await safe(() => api('wp_login'));
    if (r && r.logged_in) toast(t('{{what}} 已登录', {what: 'WorkPal'}));
  } else if (S.wpState && S.wpState.remote) {
    await safe(() => api('wp_d365_login'));  // 服务器上的设备代码登录：代码显示在页面上
  } else {
    await safe(() => api('login_d365'));
    toast(t('已弹出登录窗口，登录成功后会自动关闭并开始同步。'));
  }
  loadWp();
}

async function saveWp(e) {
  e.preventDefault();
  const data = {};
  for (const el of e.target.elements) {
    if (!el.name || (el.closest('[hidden]'))) continue;
    data[el.name] = el.type === 'checkbox' ? el.checked : (el.type === 'number' || el.name === 'wp_pause_reason') ? Number(el.value) : el.value.trim();
  }
  const st = await safe(() => api('wp_save_settings', data));
  if (!st) return;
  toast(t('设置已保存'));
  S.wpCheck = null;
  if (st.settings) fillWpSync(st.settings, st.remote || 'local');
  loadWp();
}

async function wpAction(e) {
  const r = e.target.closest('[data-wp-retry]'), s = e.target.closest('[data-wp-stop]');
  const dd = e.target.closest('[data-wp-d365]'), dj = e.target.closest('[data-wp-job]');
  if (dd) return wpD365Detail(dd.dataset.wpD365);
  if (dj) return wpJobDetail(dj.dataset.wpJob);
  if (r) { const st = await safe(() => api('wp_retry', r.dataset.wpRetry)); if (st) renderWp(st); }
  if (s && confirm(t('这单不再同步，之后工程师在 WorkPal 里的操作不会写进 D365。确定？'))) {
    const st = await safe(() => api('wp_stop_link', s.dataset.wpStop)); if (st) renderWp(st);
  }
}

// 手动关联：D365 指定订单（试点之前派的、派给别的工程师的都行）接进同步；WorkPal 工单可关联已有的，也可新建
function wpLinkManual() {
  modal(`<h2>${t('手动关联')}</h2>
    <p class="muted small" style="margin:0">${t('把 D365 的一张订单接进同步。WorkPal 工单号填了就关联那张（比如工程师自己开的单），不填就在 WorkPal 按这张订单新建一张。D365 一直保持原单工程师；D365 已有的状态（接收、出发、到达等）不改，只写之后的新状态，备注、照片、表单照常补写。')}</p>
    <form class="form" id="wl-form" style="display:grid;gap:10px">
      <label>${t('D365 订单号')}<input name="order_no" placeholder="2612012136" autocomplete="off" required></label>
      <label>${t('WorkPal 工单号（不填就新建）')}<input name="job_ref" placeholder="J-02811" autocomplete="off"></label>
      <label>${t('WorkPal 工程师（谁来做，可不填）')}<input name="engineer" placeholder="Charlie Winzar" autocomplete="off"></label>
      <p class="muted small" style="margin:0">${t('工程师不填：用 WorkPal 工单上指派的人；新建的单用 D365 原单工程师的 WorkPal 账号。')}</p>
      <div class="actions"><button type="button" data-close>${t('取消')}</button><button class="primary" type="submit">${t('关联')}</button></div>
    </form>`, (box, close) => {
    $('[data-close]', box).onclick = close;
    const f = $('#wl-form', box);
    f.order_no.focus();
    f.onsubmit = async e => {
      e.preventDefault();
      const b = $('button[type=submit]', f);
      b.disabled = true; b.textContent = t('正在关联…');
      const st = await safe(() => api('wp_link_manual', f.order_no.value.trim(), f.job_ref.value.trim(), f.engineer.value.trim()));
      b.disabled = false; b.textContent = t('关联');
      if (st) { close(); renderWp(st); toast(t('已关联，正在同步')); }
    };
  });
}

// 同步列表点订单号 / 工单号：弹出 D365 订单信息、WorkPal 工单信息（连着服务器时由服务器读，只读）
const kvHtml = rows => `<dl class="kv">${rows.filter(([, v]) => v !== '' && v != null)
  .map(([k, v]) => `<dt>${esc(t(k))}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`;
const num = v => v == null || v === '' ? '' : String(+v);

function wpD365Detail(id) {
  modal(`<h2>${t('D365 订单')}</h2><div id="wd-body"><div class="empty">${t('正在从 D365 读取…')}</div></div>
    <div class="actions" id="wd-actions"><button data-close>${t('关闭')}</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const o = await safe(() => api('wp_d365_detail', id));
    if (!o) { close(); return; }
    $('h2', box).innerHTML = `${t('D365 订单')} <span class="mono">${esc(o.order_no)}</span> <span class="badge">${esc(o.status)}</span>`;
    const co = o.kind === 'co';
    $('#wd-body', box).innerHTML = kvHtml([
      ['订单类型', o.type], ['客户', o.customer], ['工程师', o.engineer], ['机型', o.model], ['设备编号', o.equipment_no],
      ['设备地址', o.address], ['联系人', [o.contact, o.phone].filter(Boolean).join('  ')], ['问题描述', o.description],
      ['创建时间', o.created], ['派工时间', o.dispatched], ['预约时间', o.appointment], ['出发时间', o.set_off], ['现场完工时间', o.completed],
      ['工作小时', o.hours], ...(co ? [['出行方式', o.travel_mode], ['Check Passed', o.check_passed]] : [])])
      + (o.parts && o.parts.length ? `<b>${t('配件')}</b><table class="grid compact"><thead><tr><th>${t('配件号')}</th><th>${t('名称')}</th>
        <th>${t('数量')}</th><th>${t('已发货')}</th><th>${t('借料单')}</th><th>${t('借料状态')}</th></tr></thead><tbody>` + o.parts.map(p => `<tr>
        <td class="mono nowrap">${esc(p.part_no)}</td><td>${esc(p.name)}</td><td>${esc(num(p.qty))}</td><td>${esc(num(p.shipped))}</td>
        <td class="mono nowrap">${esc(p.request)}${p.erp ? `<div class="sub-line">ERP ${esc(p.erp)}</div>` : ''}</td><td>${esc(p.status || t('待申请'))}</td></tr>`).join('') + '</tbody></table>' : '')
      + (o.parts_error ? `<div class="check warn-box">${esc(t('配件没读到：{{e}}', {e: o.parts_error}))}</div>` : '')
      + `<p class="muted small" style="margin:0">${t('时间为英国时间')}</p>`;
    const acts = $('#wd-actions', box);
    acts.insertAdjacentHTML('afterbegin', (co ? '' : `<button id="wd-full">${t('打开订单详情')}</button>`)
      + (o.url ? `<button id="wd-open">${ic('external-link')}${t('在 D365 打开')}</button>` : ''));
    if ($('#wd-open', box)) $('#wd-open', box).onclick = () => api('open_url', o.url);
    if ($('#wd-full', box)) $('#wd-full', box).onclick = async () => {
      const oid = await safe(() => api('open_d365_order', id));
      if (oid) { close(); openOrder(oid); }
    };
  });
}

const WP_PROGRESS = {not_received: '未接收', received: '已接收', travelling: '出发中', arrived: '已到达', working: '作业中', paused: '已暂停', completed: '已完成'};
function wpJobDetail(id) {
  modal(`<h2>${t('WorkPal 工单')}</h2><div id="wj-body"><div class="empty">${t('正在从 WorkPal 读取…')}</div></div>
    <div class="actions"><button data-close>${t('关闭')}</button></div>`, async (box, close) => {
    $('[data-close]', box).onclick = close;
    const j = await safe(() => api('wp_job_detail', id));
    if (!j) { close(); return; }
    $('h2', box).innerHTML = `${t('WorkPal 工单')} <span class="mono">${esc(j.job_ref)}</span> <span class="badge">${esc(t(WP_PROGRESS[j.status] || j.status))}</span>`;
    $('#wj-body', box).innerHTML = kvHtml([
      ['标题', j.title], ['工单类型', [j.job_type, j.priority].filter(Boolean).join(' · ')], ['客户', j.client], ['现场', j.site],
      ['地址', j.address !== j.site ? j.address : ''], ['联系人', [j.contact, j.phone].filter(Boolean).join('  ')],
      ['Client Reference', j.client_reference], ['要求完成', j.due], ['开始时间', j.started], ['完成时间', j.completed],
      ['照片', j.photos ? String(j.photos) : ''], ['建单人', j.creator], ['工单描述', j.description]])
      + (j.parts.length ? `<b>${t('配件')}</b><table class="grid compact"><thead><tr><th>${t('配件号')}</th><th>${t('名称')}</th>
        <th>Required</th><th>Quantity</th></tr></thead><tbody>` + j.parts.map(p => `<tr><td class="mono nowrap">${esc(p.code)}</td>
        <td>${esc(p.name)}</td><td>${esc(num(p.required))}</td><td>${esc(num(p.used))}</td></tr>`).join('') + '</tbody></table>' : '')
      + `<b>${t('操作记录')}</b><div class="wp-acts">` + (j.actions.map(a => `<div class="wl"><span class="wl-time">${esc(a.at.slice(5))}</span>
        <span class="wl-msg">${esc(a.text)}${a.note ? `<div class="wp-note">${esc(a.note)}</div>` : ''}</span></div>`).join('')
        || `<div class="muted">${esc(t('（暂无）'))}</div>`) + '</div>'
      + `<p class="muted small" style="margin:0">${t('时间为英国时间')}</p>`;
  });
}

// ======================= 同步 =======================
let pollTimer;
async function updateSyncState() {
  const st = await api('sync_state').catch(() => null);
  if (!st) return;
  $('#btn-sync').disabled = st.running;
  $('#btn-sync span').textContent = st.running ? t('同步中…') : t('同步 D365');
  $('#sync-msg').textContent = (st.last_run ? st.last_run.slice(5, 16) + ' ' : '') + (st.message || '');
  $('#sync-log').textContent = (st.log || []).slice().reverse().join('\n') || t('（暂无）');
  if (st.need_login) setLogin(false);
  else if (st.ok) setLogin(true);
  clearTimeout(pollTimer);
  if (st.running) pollTimer = setTimeout(updateSyncState, 1500);
  else if (S.wasRunning) { S.wasRunning = false; show(S.view); }
  if (st.running) S.wasRunning = true;
}

async function startSync() {
  await safe(() => api('start_sync'));
  S.wasRunning = true;
  updateSyncState();
}

// ======================= 在线更新 =======================
function showUpdatePill(st) {
  const b = $('#btn-update');
  b.hidden = !st.available;
  b.textContent = '⬆ ' + t('新版本 {{v}}', {v: st.latest});
}

async function checkUpdate(manual) {
  if (manual) $('#u-msg').textContent = t('检查中…');
  const st = await api('update_check').catch(() => null);
  if (!st) return;
  $('#u-msg').textContent = st.message || '';
  showUpdatePill(st);
  if (manual && st.available) updateDialog();
}

function updateDialog() {
  let timer;
  const close = modal(`<h2>${t('软件更新')}</h2><div id="ud-body"></div><div class="actions" id="ud-actions"></div>`, (box, close) => {
    const render = st => {
      const pct = st.progress || 0;
      $('#ud-body', box).innerHTML = `<div>${t('当前版本')} <b>${esc(st.current)}</b> → ${t('新版本')} <b>${esc(st.latest)}</b>
          ${st.size ? `<span class="muted small">(${st.size < 1048576 ? Math.max(1, Math.round(st.size / 1024)) + ' KB' : (st.size / 1048576).toFixed(0) + ' MB'})</span>` : ''}</div>
        ${st.mode === 'patch' && st.available ? `<div class="check"><span class="ok">${t('小更新')}</span> ${t('只下载改动的代码和界面，几秒钟下完，程序快速重启一下就是新版本。')}</div>` : ''}
        ${st.notes ? `<div class="sec">${t('更新内容')}</div><pre class="log notes" data-raw>${esc(st.notes)}</pre>` : ''}
        ${['downloading', 'extracting', 'ready'].includes(st.phase)
          ? `<div class="bar-outer"><div class="bar-inner" style="width:${pct}%"></div></div>` : ''}
        <div class="muted small">${esc(st.message || '')}</div>
        ${!st.can_apply ? `<div class="check"><span class="bad">${t('当前是开发模式运行，只能检查，不能自动替换程序。')}</span></div>` : ''}`;
      const a = $('#ud-actions', box);
      if (st.phase === 'ready') a.innerHTML = `<button data-close>${t('稍后')}</button><button class="primary" id="ud-apply">${t('立即重启更新')}</button>`;
      else if (st.phase === 'downloading' || st.phase === 'extracting') a.innerHTML = `<button data-close>${t('后台下载')}</button>`;
      else if (st.phase === 'restarting') a.innerHTML = '';
      else a.innerHTML = `<button data-close>${t('以后再说')}</button>${st.available && st.can_apply ? `<button class="primary" id="ud-dl">${t('下载并更新')}</button>` : ''}`;
    };
    const poll = async () => {
      const st = await api('update_state').catch(() => null);
      if (!st) return;
      render(st);
      if (['downloading', 'extracting'].includes(st.phase)) timer = setTimeout(poll, 500);
    };
    box.addEventListener('click', async e => {
      if ('close' in e.target.dataset) { clearTimeout(timer); close(); }
      if (e.target.id === 'ud-dl') { await safe(() => api('update_download')); poll(); }
      if (e.target.id === 'ud-apply') {
        if (!await safe(() => api('update_apply'))) return;
        $('#ud-body', box).innerHTML = `<div>${t('正在关闭并更新，几秒后新版本会自动打开…')}</div>`;
        $('#ud-actions', box).innerHTML = '';
        if (!isDesktop) setTimeout(() => window.close(), 1500);  // Edge 窗口：旧窗口自己关掉
      }
    });
    poll();
  });
  return close;
}

// ======================= 初始化 =======================
async function init() {
  S.boot = await api('bootstrap');
  await initI18n(S.boot);
  await refreshEngineers();
  $('#s-start').value = S.boot.settings.schedule_start;
  $('#s-days').value = String(S.boot.settings.schedule_days || 14);
  $('#t-day').value = S.boot.today;

  $('#nav').onclick = e => { const a = e.target.closest('a'); if (a) show(a.dataset.view); };
  // 界面语言：保存后重新载入页面，整个界面换成新语言
  $('#set-lang').value = S.boot.settings.ui_lang || '';
  $('#set-lang').onchange = e => safe(async () => {
    S.boot.settings = await api('save_settings', {ui_lang: e.target.value});
    location.reload();
  });
  $('#btn-sync').onclick = startSync;

  // 订单
  $('#o-status').onchange = loadOrders;
  $('#o-eng').onchange = loadOrders;
  let kwTimer; $('#o-kw').oninput = () => { clearTimeout(kwTimer); kwTimer = setTimeout(loadOrders, 250); };
  $('#o-table').onclick = e => {
    if (e.target.id === 'o-all') {
      $$('[data-ck]').forEach(c => { c.checked = e.target.checked; S.selected[c.checked ? 'add' : 'delete'](+c.dataset.ck); });
      updateBatch(); return;
    }
    if (e.target.dataset.ck) { S.selected[e.target.checked ? 'add' : 'delete'](+e.target.dataset.ck); updateBatch(); return; }
    if (e.target.closest('td.ck')) return;
    const tr = e.target.closest('tr[data-id]'); if (tr) openOrder(+tr.dataset.id);
  };
  $('#o-batch').onclick = () => assignDialog([...S.selected], loadOrders);
  $('#o-udesk').onclick = () => createOrderDialog();
  $('#f-go').onclick = runSearch;
  $('#f-kw').onkeydown = e => { if (e.key === 'Enter') runSearch(); };
  $('#o-new').onclick = () => openOrder(null);

  // 排班
  $('#s-start').onchange = loadSchedule;
  $('#s-days').onchange = loadSchedule;
  $('#s-prev').onclick = () => { $('#s-start').value = addDays($('#s-start').value, -7); loadSchedule(); };
  $('#s-next').onclick = () => { $('#s-start').value = addDays($('#s-start').value, 7); loadSchedule(); };
  $('#s-today').onclick = () => { $('#s-start').value = monday(S.boot.today); loadSchedule(); };
  $('#s-table').onclick = e => { const td = e.target.closest('td.cell'); if (td) { e.stopPropagation(); cellMenu(td, e.clientX, e.clientY); } };
  document.addEventListener('click', e => { if (!e.target.closest('#menu')) $('#menu').hidden = true; });
  // 待排期：排期按钮
  $('#s-pool').addEventListener('click', e => {
    if (!e.target.matches('[data-plan]')) return;
    const tr = e.target.closest('tr[data-pool]');
    const day = $('[data-pd]', tr).value;
    if (!day) { toast(t('请先选择日期'), true); return; }
    safe(async () => {
      const o = await api('set_plan', +tr.dataset.pool, day, '上午');
      toast(t('{{no}} 已排到 {{day}}', {no: o.service_order_no, day}) + (o.risk.level === 'plan_late' ? ' ' + t('（⚠ 晚于预约截止）') : ''));
      loadSchedule();
    });
  });
  // 今日查询的风险 / 待排期指标：点击跳到订单清单并筛选
  $('#t-kpis').addEventListener('click', e => {
    if (e.target.closest('[data-goto-parts]')) { S.borrowState = '需处理'; S.partsTab = 'borrow'; show('parts'); return; }
    const k = e.target.closest('[data-goto]'); if (!k) return;
    $('#o-status').value = k.dataset.goto; show('orders');
  });
  // 配件页
  $('#lk-go').onclick = lookupPart;
  $('#lk-kw').onkeydown = e => { if (e.key === 'Enter') lookupPart(); };
  $('#p-tabs').onclick = e => { const b = e.target.closest('[data-tab]'); if (b) { S.partsTab = b.dataset.tab; loadParts(); } };
  $('#b-email').onclick = openBorrowEmail;
  $('#q-refresh').onclick = loadQuick;
  // WorkPal 同步
  $('#wp-run').onclick = async () => { if (await safe(() => api('wp_run_now'))) setTimeout(loadWp, 500); };
  $('#wp-link').onclick = wpLinkManual;
  $('#wp-open').onclick = () => api('open_url', (S.boot && S.boot.settings.wp_url) || 'https://sanygroup.workpal.cloud');
  $('#wp-form').onsubmit = saveWp;
  $('#wp-table').onclick = wpAction;
  $('#wp-where').onclick = e => { const b = e.target.closest('[data-wp-login]'); if (b) wpLogin(b.dataset.wpLogin); };
  $('#wp-log-chips').onclick = e => { const b = e.target.closest('[data-log-kind]'); if (b) { S.wpLogFilter.kind = b.dataset.logKind; renderWpLog(); } };
  $('#wp-log').onclick = $('#wp-log-order').onclick = e => {
    const b = e.target.closest('[data-log-order]');
    if (b) { S.wpLogFilter.order = b.dataset.logOrder; renderWpLog(); }
  };
  $('#wp-quit').onclick = () => confirm(t('退出后不再同步 WorkPal，直到再次打开软件。确定退出？')) && api('quit_app').then(() => window.close());
  $('#q-open').onclick = () => api('open_url', 'https://bop-gsc.sanyglobal.com/dispath-center/scheduling-overview');
  $('#q-nodes').onclick = e => {
    const c = e.target.closest('[data-node]'); if (!c) return;
    S.quick.node = S.quick.node === c.dataset.node ? '' : c.dataset.node; renderQuick();
  };
  $('#q-chips').onclick = e => { const c = e.target.closest('[data-flag]'); if (c) { S.quick.flag = c.dataset.flag; renderQuick(); } };
  $('#q-table').onclick = async e => {
    const tr = e.target.closest('tr[data-q-open]'); if (!tr) return;
    if (tr.dataset.order) return;  // 已在本地的单由 #main 上的 data-order 处理打开
    const id = await safe(() => api('gsc_open', tr.dataset.qOpen));  // 不在本地的单：同「查工单」打开，只查看
    if (id) openOrder(id);
  };
  $('#b-chips').onclick = e => { const c = e.target.closest('[data-state]'); if (c) { S.borrowState = c.dataset.state; loadBorrows(); } };
  ['#c2-from', '#c2-to', '#c2-eng', '#c2-only'].forEach(s => ($(s).onchange = loadCharges));
  $('#c2-from').value = addDays(S.boot.today, -30);
  $('#v-parts').addEventListener('click', e => {
    const l = e.target.closest('[data-link]'); if (l) { e.stopPropagation(); api('open_url', l.dataset.link); }
  }, true);
  // 今日查询 / 派单等处带 data-order 的工单，点击打开工单详情
  $('#main').addEventListener('click', e => {
    const el = e.target.closest('[data-order]');
    if (el && !e.target.closest('#v-orders')) openOrder(+el.dataset.order);
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !$('.viewer-container') && !e.target.closest?.('.ts-wrapper')) { $('#menu').hidden = true; $('#drawer').hidden = true; } });

  // 今日
  $('#t-day').onchange = loadToday;
  $('#t-now').onclick = () => { $('#t-day').value = S.boot.today; loadToday(); };
  $('#c-from').value = addDays(S.boot.today, -7);
  $('#c-from').onchange = loadCreated;
  $('#c-status').onchange = loadCreated;
  $('#c-hint').onclick = async e => {
    if (e.target.id !== 'c-pull') return;
    if (!await safe(() => api('sync_since', $('#c-from').value))) { toast(t('正在同步中，请稍候')); return; }
    S.wasRunning = true;
    updateSyncState();
  };

  // 人员
  $('#p-add').onclick = async () => {
    const base = t('新工程师');
    let n = 1; while (S.engineers.some(e => e.name === base + n)) n++;
    await safe(() => api('save_engineer', {name: base + n, type: '外勤'}));
    loadPeople();
  };
  $('#p-off').onclick = async e => {
    const id = e.target.dataset.restore; if (!id) return;
    await safe(() => api('restore_engineer', +id)); toast(t('已恢复')); await refreshEngineers(); loadPeople();
  };
  $('#p-table').onchange = e => { const tr = e.target.closest('tr[data-id]'); if (tr) savePersonRow(tr); };
  $('#p-table').onclick = async e => {
    const tr = e.target.closest('tr[data-id]'); if (!tr) return;
    if (e.target.dataset.mv) { await safe(() => api('move_engineer', +tr.dataset.id, +e.target.dataset.mv)); loadPeople(); }
    if ('rm' in e.target.dataset) {
      if (!await ask(t('删除这位工程师？') + '\n' + t('有排班或派单历史的会改为「停用」：不再出现在排班表里，但历史排班和工作量都保留，之后可以恢复。'), t('删除'))) return;
      const res = await safe(() => api('delete_engineer', +tr.dataset.id));
      if (res) toast(res === 'deactivated' ? t('已停用，历史排班和工作量已保留') : t('已删除'));
      await refreshEngineers(); loadPeople();
    }
  };

  // 设置
  $('#set-form').onsubmit = saveSettings;
  $('#x-file').onchange = e => {
    const file = e.target.files[0]; if (!file) return;
    const rd = new FileReader();
    rd.onload = () => safe(async () => {
      $('#x-msg').textContent = t('导入中…');
      const r = await api('import_excel', rd.result.split(',')[1]);
      $('#x-msg').textContent = t('导入完成：人员 {{a}}，排班格子 {{b}}，订单 {{c}}', {a: r.engineers, b: r.schedule, c: r.orders});
      await refreshEngineers();
      e.target.value = '';
    });
    rd.readAsDataURL(file);
  };
  $('#x-export').onclick = () => safe(async () => saveFile(await api('export_excel', $('#s-start').value, Number($('#s-days').value) * 2)));

  // 工作量
  $('#w-presets').onclick = e => {
    const b = e.target.closest('[data-p]'); if (!b) return;
    $$('#w-presets button').forEach(x => x.classList.toggle('on', x === b));
    const [a, c] = workloadRange(b.dataset.p); $('#w-from').value = a; $('#w-to').value = c;
    loadWorkload();
  };
  const wCustom = () => { $$('#w-presets button').forEach(x => x.classList.remove('on')); loadWorkload(); };
  $('#w-from').onchange = wCustom;
  $('#w-to').onchange = wCustom;
  $('#w-table').onclick = e => { const tr = e.target.closest('tr[data-wk]'); if (tr) loadWorkloadDetail(tr.dataset.wk); };
  $('#w-export').onclick = () => safe(async () => saveFile(await api('export_workload', $('#w-from').value, $('#w-to').value)));
  $('#x-dir').onclick = () => api('open_data_dir');

  // 更新
  $('#app-ver').textContent = 'v' + S.boot.version;
  $('#u-cur').textContent = S.boot.version;
  $('#btn-update').onclick = updateDialog;
  $('#u-check').onclick = () => checkUpdate(true);
  if (S.boot.settings.auto_check_update) setTimeout(() => checkUpdate(false), 3000);
  if (S.boot.update_result) setTimeout(() => toast(S.boot.update_result.message, !S.boot.update_result.ok), 800);

  updateSyncState();
  setInterval(updateSyncState, 20000);
  show('orders');
}

init().catch(e => toast(t('启动失败：') + (e.message || e), true));
