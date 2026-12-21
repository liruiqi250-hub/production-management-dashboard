'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8');
function section(start, end) {
  const first = source.indexOf(start), last = source.indexOf(end, first);
  assert.ok(first >= 0 && last > first, '必须执行实际发布函数：' + start);
  return source.slice(first, last);
}
const pureSource = section('function reportPeriod(', 'function updateReportPeriod(') + '\n' +
  section('function normalizeDashboardSearch(', 'function afterSalesFilters(');
const refreshSource = section('function setDataRefreshMessage(', 'function resetDashboardViews(');
const pendingSource = section('function pendingStaffItems(', 'function renderStaffWorkload(');
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const flush = () => new Promise(resolve => setImmediate(resolve));
const ids = items => Array.from(items, item => item.id);

function data(revision = 'new') {
  return {
    snapshot: { revision, items: [{ id: 'I1', title: '虚构任务', owner: '张英', status: '待处理', priority: {} }],
      after_sales: { cases: [{ id: 'S1', owner: '张英', status: '待检查', include_in_total: true, priority: {} }] } },
    production: { revision, orders: [{ id: 'O1', pieces: [{ id: 'P1', links: [{ item_type: 'production', item_id: 'I1' }, { item_type: 'after_sales', item_id: 'S1' }] }] }] },
    epoch: 4, session: 'current-session', checkedAt: '2026-11-04T02:00:00.000Z',
  };
}
function harness() {
  const initial = data('old'), state = { user: { username: 'synthetic', role: 'editor', permissions: { can_write: true, office_name: '张英' } },
    csrf: initial.session, dataEpoch: initial.epoch, snapshot: initial.snapshot, production: initial.production };
  const elements = { 'data-refresh-status': { textContent: '' }, 'apply-data-refresh': { hidden: true } };
  const calls = [], renders = [], document = { activeElement: null };
  const context = vm.createContext({ state, document, $: id => elements[id],
    textDate: value => value ? String(value).replace('T', ' ').slice(0, 19) : '未明确',
    concise: value => String(value || ''),
    api: url => { const request = deferred(); calls.push({ url, ...request }); return request.promise; },
    initFilters: () => {}, render: productionOpenId => { renders.push({ snapshot: state.snapshot, production: state.production, productionOpenId }); document.activeElement = null; } });
  vm.runInContext(pureSource + '\n' + refreshSource + '\n' + pendingSource, context);
  const editing = key => {
    const form = { dataset: { draftKey: key } }, field = { form, name: 'closure_note', value: '虚构未提交输入', selectionStart: 4, selectionEnd: 4 };
    document.activeElement = field; return { form, field };
  };
  return { state, context, elements, calls, renders, document, editing };
}

test('报告日期有效时返回独立日报日期和含当天共7天的周报区间', () => {
  const h = harness();
  for (const [end, start] of [['2026-11-04', '2026-10-29'], ['2026-01-03', '2025-12-28'], ['2028-03-03', '2028-02-26'], ['2026-03-03', '2026-02-25']]) {
    const result = h.context.reportPeriod(end); assert.equal(result.end, end); assert.equal(result.start, start);
  }
});

test('空白、非法日期及非闰年2月29日均拒绝，避免日期悄悄滚入下月', () => {
  const h = harness();
  for (const value of ['', null, undefined, '2026-02-29', '2026-02-30', '2026-04-31', '2026-13-01', '2026-00-01', '2026-11-00', '2026-1-3', ' 2026-11-04 ', 'invalid']) {
    assert.equal(h.context.reportPeriod(value), null, String(value));
  }
  assert.equal(h.context.reportPeriod('2028-02-29').end, '2028-02-29');
});

test('通用搜索兼容全角和大小写，多关键词跨字段取AND交集', () => {
  const h = harness(), values = ['DY-2026-11', '虚构霸王龙', 'Ocean Park', '张英'];
  assert.equal(h.context.matchesDashboardSearch(values, 'ＤＹ－２０２６－１１　ＯＣＥＡＮ 霸王龙 张英'), true);
  assert.equal(h.context.matchesDashboardSearch(values, 'oceanpark'), true);
  assert.equal(h.context.matchesDashboardSearch(values, '霸王龙 缺失词'), false);
  assert.equal(h.context.matchesDashboardSearch([null, undefined, '正常'], ''), true);
  assert.equal(h.context.matchesDashboardSearch(values, '  \t\n '), true);
});

test('搜索按字面量匹配正则标点，跟进搜索覆盖单号/标题/摘要而不检索原始证据', () => {
  const h = harness();
  const item = { id: 'TEST-I1', order_no: 'A[1]+(B)', title: '虚构霸王龙', summary: '需核对动作', list_summary: '已发参考资料',
    next_step: '等现场反馈', group: '虚构群', owner: '张英', evidence: [{ text: '不进入索引的原消息暗号' }] };
  assert.equal(h.context.matchesFollowupSearch(item, 'Ａ［１］＋（Ｂ） 霸王龙 现场反馈'), true);
  assert.equal(h.context.matchesFollowupSearch(item, '张英 虚构群 参考资料'), true);
  for (const query of ['.*', '霸王.*龙', '^虚构', '不进入索引的原消息暗号']) assert.equal(h.context.matchesFollowupSearch(item, query), false, query);
});

function salesFixtures() {
  return [
    { id: 'A', source_case_id: 'DY-1', company: '大洋', owner: '张英', status: '资料已发', customer: 'Ocean Park', product: '虚构暴龙', observed: '嘴部动作需核对', include_in_total: true, priority: { urgent: true } },
    { id: 'B', company: '大洋', owner: '郭逸', status: '完成验收', customer: '虚构展馆', product: '虚构暴龙', include_in_total: true, priority: { urgent: false } },
    { id: 'C', company: '云艺', owner: '', status: '当次恢复', customer: 'Ocean Park', product: '虚构魔法树', include_in_total: true, priority: { urgent: false } },
    { id: 'D', company: '大洋', owner: '张英', status: '待并案', customer: 'Ocean Park', product: '虚构暴龙', observed: '嘴部动作需核对', include_in_total: false, priority: { urgent: true } },
  ];
}
const salesFilter = overrides => ({ company: 'all', status: 'open', owner: 'all', priority: false, query: '', ...overrides });

test('售后公司/未结/跟进人/优先/搜索同时取交集，无匹配时返回空清单', () => {
  const h = harness(), cases = salesFixtures();
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter())), ['A', 'C', 'D']);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ status: 'all' }))), ['A', 'B', 'C', 'D']);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ company: '大洋', owner: '张英', priority: true, query: 'ＯＣＥＡＮ 嘴部 暴龙' }))), ['A', 'D']);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ owner: 'unassigned' }))), ['C']);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ company: '云艺', priority: true }))), []);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ company: '大洋', owner: '郭逸' }))), []);
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ company: '大洋', query: '.*' }))), []);
});

test('待并案可以在售后明细检索，但不进入人员未结主计数；筛选不改写原记录', () => {
  const h = harness(), cases = salesFixtures(), before = JSON.stringify(cases);
  h.state.snapshot.items = [];
  h.state.snapshot.after_sales.cases = cases;
  assert.deepEqual(ids(h.context.filterAfterSalesCases(cases, salesFilter({ query: '暴龙' }))), ['A', 'D']);
  assert.deepEqual(ids(h.context.pendingStaffItems()), ['A', 'C']);
  assert.equal(JSON.stringify(cases), before);
});

test('台账与生产两个读取均成功后才可应用，同一次渲染中同时看到新版本', async () => {
  const h = harness(), fresh = data();
  const pending = h.context.readDashboardPair(h.state.dataEpoch, h.state.csrf);
  assert.deepEqual(h.calls.map(call => call.url), ['/api/dashboard', '/api/production']);
  h.calls[0].resolve(fresh.snapshot); await flush();
  assert.equal(h.state.snapshot.revision, 'old'); assert.equal(h.state.production.revision, 'old'); assert.equal(h.renders.length, 0);
  h.calls[1].resolve(fresh.production); const pair = await pending;
  assert.equal(h.context.applyDashboardPair(pair, { background: true }), true);
  assert.equal(h.state.snapshot, fresh.snapshot); assert.equal(h.state.production, fresh.production);
  assert.equal(h.renders.length, 1); assert.equal(h.renders[0].snapshot, fresh.snapshot); assert.equal(h.renders[0].production, fresh.production);
  assert.match(h.elements['data-refresh-status'].textContent, /台账与生产进度最近同步/);
});

for (const failedIndex of [0, 1]) test('任一数据读取失败保留整对旧数据，失败端=' + failedIndex, async () => {
  const h = harness(), fresh = data();
  const pending = h.context.readDashboardPair(h.state.dataEpoch, h.state.csrf);
  const rejected = assert.rejects(pending, /虚构连接失败/);
  h.calls[1 - failedIndex].resolve(failedIndex ? fresh.snapshot : fresh.production);
  h.calls[failedIndex].reject(new Error('虚构连接失败')); await rejected;
  assert.equal(h.state.snapshot.revision, 'old'); assert.equal(h.state.production.revision, 'old'); assert.equal(h.renders.length, 0);
});

for (const changed of ['epoch', 'session', 'logout']) test('一对读取迟到时忽略失效结果：' + changed, async () => {
  const h = harness(), fresh = data(), pending = h.context.readDashboardPair(h.state.dataEpoch, h.state.csrf);
  if (changed === 'epoch') h.state.dataEpoch++;
  if (changed === 'session') h.state.csrf = 'new-session';
  if (changed === 'logout') h.state.user = null;
  h.calls[0].resolve(fresh.snapshot); h.calls[1].resolve(fresh.production);
  assert.equal(await pending, null); assert.equal(h.state.snapshot.revision, 'old'); assert.equal(h.state.production.revision, 'old');
});

test('即使已读到一对数据，应用前再次校验epoch、会话与登录状态', () => {
  for (const change of [h => h.state.dataEpoch++, h => { h.state.csrf = 'new-session'; }, h => { h.state.user = null; }]) {
    const h = harness(), fresh = data(); change(h);
    assert.equal(h.context.applyDashboardPair(fresh), false);
    assert.equal(h.state.snapshot.revision, 'old'); assert.equal(h.state.production.revision, 'old'); assert.equal(h.renders.length, 0);
  }
});

test('正在编辑且权限保留时延迟整对更新，不重绘、不改文字、焦点或光标', () => {
  const h = harness(), fresh = data(), { field } = h.editing('item:I1');
  assert.equal(h.context.applyDashboardPair(fresh, { background: true }), false);
  assert.equal(h.state.pendingRefresh, fresh); assert.equal(h.state.snapshot.revision, 'old'); assert.equal(h.state.production.revision, 'old');
  assert.equal(h.renders.length, 0); assert.equal(h.document.activeElement, field); assert.equal(field.value, '虚构未提交输入'); assert.equal(field.selectionStart, 4);
  assert.equal(h.elements['apply-data-refresh'].hidden, false);
  h.context.applyPendingDataRefresh(); assert.equal(h.renders.length, 0, '仍在编辑不能提前应用');
  h.document.activeElement = null; h.context.applyPendingDataRefresh();
  assert.equal(h.state.pendingRefresh, null); assert.equal(h.state.snapshot.revision, 'new'); assert.equal(h.state.production.revision, 'new');
  assert.equal(h.renders.length, 1); assert.equal(h.elements['apply-data-refresh'].hidden, true);
});

test('中文组合输入期间即使无可识别业务表单也延迟，组合结束才自动应用', () => {
  const h = harness(), fresh = data(); h.state.businessComposing = true;
  assert.equal(h.context.applyDashboardPair(fresh, { background: true }), false);
  h.context.applyPendingDataRefresh(); assert.equal(h.renders.length, 0);
  h.state.businessComposing = false; h.context.applyPendingDataRefresh();
  assert.equal(h.renders.length, 1); assert.equal(h.state.production.revision, 'new');
});

test('明确点击更新可强制应用待更新数据，编辑保护仍由既有草稿系统接管', () => {
  const h = harness(), fresh = data(); h.editing('item:I1'); h.state.businessComposing = true;
  h.context.applyDashboardPair(fresh, { background: true }); h.context.applyPendingDataRefresh(true);
  assert.equal(h.state.snapshot.revision, 'new'); assert.equal(h.state.production.revision, 'new'); assert.equal(h.renders.length, 1);
});

test('只有生产数据发生变化同样触发成对更新；数据均未变化时不打断输入', () => {
  const h = harness(), fresh = data(); fresh.snapshot = h.state.snapshot;
  h.editing('item:I1'); h.context.applyDashboardPair(fresh, { background: true }); assert.equal(h.state.pendingRefresh, fresh);
  const stable = harness(), { field } = stable.editing('item:I1');
  assert.equal(stable.context.applyDashboardPair({ ...data(), snapshot: stable.state.snapshot, production: stable.state.production }, { background: true }), true);
  assert.equal(stable.renders.length, 0); assert.equal(stable.document.activeElement, field); assert.equal(stable.state.pendingRefresh, null);
});

test('改派导致当前员工失去编辑权限时立即重绘，不因正在输入而继续显示旧编辑入口', () => {
  const h = harness(), fresh = data(); h.editing('item:I1'); fresh.snapshot.items[0].owner = '郭逸';
  assert.equal(h.context.applyDashboardPair(fresh, { background: true }), true);
  assert.equal(h.renders.length, 1); assert.equal(h.state.pendingRefresh, null); assert.equal(h.state.snapshot.items[0].owner, '郭逸');
});

test('编辑权限按新数据精确核对本人、售后、单件全部关联及管理员主档范围', () => {
  const h = harness(), fresh = data(), form = key => ({ dataset: { draftKey: key } });
  assert.equal(h.context.refreshKeepsEditorAccess(fresh, null), true);
  for (const key of ['item:I1', 'after-sales:S1', 'stage:P1:机械图', 'delivery:P1']) assert.equal(h.context.refreshKeepsEditorAccess(fresh, form(key)), true, key);
  for (const key of ['order:O1', 'piece:P1', 'item:MISSING', 'stage:MISSING:机械图']) assert.equal(h.context.refreshKeepsEditorAccess(fresh, form(key)), false, key);
  fresh.snapshot.after_sales.cases[0].owner = '郭逸';
  assert.equal(h.context.refreshKeepsEditorAccess(fresh, form('stage:P1:机械图')), false, '任一关联已改派则单件不可继续编辑');
  assert.equal(h.context.refreshKeepsEditorAccess(fresh, form('after-sales:S1')), false);
  h.state.user = { role: 'admin', permissions: { manage_all: true, can_write: true } };
  for (const key of ['order:O1', 'piece:P1', 'stage:P1:机械图', 'after-sales:S1']) assert.equal(h.context.refreshKeepsEditorAccess(fresh, form(key)), true, key);
  assert.equal(h.context.refreshKeepsEditorAccess(fresh, form('order:MISSING')), false);
  assert.equal(h.context.refreshKeepsEditorAccess(fresh, form('piece:MISSING')), false);
});

test('使旧待更新结果失效会同时清除提示按钮，并返回本轮数据序号', () => {
  const h = harness(); h.editing('item:I1'); h.context.applyDashboardPair(data(), { background: true });
  assert.equal(h.context.invalidatePendingDataRefresh(), 5);
  assert.equal(h.state.dataEpoch, 5); assert.equal(h.state.pendingRefresh, null); assert.equal(h.elements['apply-data-refresh'].hidden, true);
});

test('保存工序后强制应用成对新数据时将指定单件直达参数传给正式渲染', () => {
  const h = harness();
  assert.equal(h.context.applyDashboardPair(data(), { force: true, productionOpenId: 'P1' }), true);
  assert.equal(h.renders.length, 1); assert.equal(h.renders[0].productionOpenId, 'P1');
  assert.equal(h.renders[0].snapshot.revision, 'new'); assert.equal(h.renders[0].production.revision, 'new');
});

test('退出清空搜索、订单选择和报告日期，收起筛选并恢复正确按钮文案', () => {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { value: 'previous', textContent: '收起筛选', hidden: false, checked: true, dataset: {orderView:'prior-session'},
      classList: { remove: name => assert.equal(name, 'is-expanded') },
      setAttribute(name, value) { this[name] = value; } });
    return elements.get(id);
  };
  const state = { dataEpoch: 3, pendingRefresh: {}, productionAttention: { orderId: 'old', status: '返工' } };
  const context = vm.createContext({ state, $: element, clear: e => {e.cleared = true;},
    invalidatePendingDataRefresh: () => { state.dataEpoch++; state.pendingRefresh = null; },
    resetProductionAttentionFilter: () => { state.productionAttention = null; } });
  vm.runInContext(section('function resetLoginLoadFeedback(', 'function loginLoadDiagnostic(') + '\n' + section('function resetDashboardViews(', 'function clearPrivateView('), context);
  context.resetDashboardViews();
  for (const id of ['followup-search', 'after-sales-search', 'quality-search', 'report-date', 'piece-order', 'completed-date']) assert.equal(element(id).value, '');
  assert.equal(element('quality-result').cleared, true);
  assert.equal(element('quality-result').dataset.orderView, undefined);
  assert.equal(state.qualityOrderId, '');
  assert.equal(element('production-filter').value, 'all');
  assert.equal(element('after-sales-owner').value, 'all');
  assert.equal(element('after-sales-status').value, 'open');
  assert.equal(element('followup-filter-toggle').textContent, '展开筛选');
  assert.equal(element('followup-filter-toggle')['aria-expanded'], 'false');
  assert.equal(state.productionAttention, null);
  assert.equal(element('login-load-retry').hidden, true);
  assert.equal(state.loginLoadStage, null);
  assert.equal(state.loginLoadRetryAvailable, false);
  assert.equal(state.loginLoadIntent, null);
  assert.equal(state.loginLoadRunning, false);
});

test('退出或换账号前排队的搜索回调不能重绘新会话或已清空的台账', () => {
  const elements = new Map(), callbacks = [], renders = [];
  const element = id => {
    if (!elements.has(id)) elements.set(id, { value: '虚构关键词', handlers: {},
      addEventListener(type, fn) { this.handlers[type] = fn; }, focus() {} });
    return elements.get(id);
  };
  const state = { user: { username: 'first' }, csrf: 'first-session', snapshot: {} };
  const context = vm.createContext({ state, $: element, setTimeout: fn => { callbacks.push(fn); return callbacks.length; }, clearTimeout() {}, showError() {} });
  vm.runInContext(section('function bindDashboardSearch(', "bindDashboardSearch('followup-search'"), context);
  context.bindDashboardSearch('search', 'clear', () => renders.push(state.user.username));
  element('search').handlers.input(); state.user = null; state.snapshot = null; callbacks.shift()();
  state.user = { username: 'second' }; state.csrf = 'second-session'; state.snapshot = {};
  element('search').handlers.input(); state.user = { username: 'third' }; callbacks.shift()();
  assert.equal(renders.length, 0);
  element('search').handlers.compositionstart(); element('search').handlers.input();
  assert.equal(callbacks.length, 0, '中文组合输入中不排队重绘');
  element('search').handlers.compositionend(); callbacks.shift()();
  assert.deepEqual(renders, ['third']);
});
