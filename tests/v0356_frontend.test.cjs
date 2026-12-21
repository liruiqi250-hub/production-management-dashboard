'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const appSource = fs.readFileSync(path.join(root, 'web', 'app.js'), 'utf8');
const prodSource = fs.readFileSync(path.join(root, 'web', 'production.js'), 'utf8');
const gatewaySource = fs.readFileSync(path.join(root, 'automation', 'company-gateway', 'gateway.mjs'), 'utf8');

function slice(src, startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  const end = src.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, '未找到代码片段: ' + startMarker);
  return src.slice(start, end);
}

function makeFakeElement(tag, attrs = {}, text) {
  const listeners = new Map();
  const children = [];
  const el = {
    tagName: String(tag).toUpperCase(),
    attributes: { ...attrs },
    dataset: {},
    className: attrs.class || '',
    name: attrs.name || '',
    value: attrs.value || '',
    type: attrs.type || '',
    disabled: false,
    hidden: false,
    open: false,
    children,
    scrollTop: 0,
    style: {},
    textContent: text !== undefined ? String(text) : '',
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') n.parentElement = el;
        children.push(n);
      }
    },
    replaceChildren(...nodes) {
      children.length = 0;
      el.append(...nodes);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of listeners.get(event.type) || []) return fn(event);
      return undefined;
    },
    querySelectorAll() { return []; },
  };
  return el;
}

test('pendingStaffItems 排除待并案售后记录不计入个人待办', () => {
  const fnCode = slice(appSource, 'function pendingStaffItems(', 'function renderStaffWorkload(');
  const ctx = vm.createContext({
    state: {
      snapshot: {
        items: [{ id: 'P1', owner: '张英', status: '待处理', title: '产线待处理' }],
        after_sales: {
          cases: [
            { id: 'A1', company: '大洋', owner: '张英', status: '待并案', include_in_total: true, observed: '应排除' },
            { id: 'A2', company: '大洋', owner: '张英', status: '待检查', include_in_total: true, observed: '应保留' },
            { id: 'A3', company: '大洋', owner: '张英', status: '完成验收', include_in_total: true, observed: '已完结' },
          ],
        },
      },
    },
    concise: v => String(v || ''),
  });
  vm.runInContext(fnCode, ctx);
  const pending = ctx.pendingStaffItems();
  assert.deepEqual(Array.from(pending, x => x.id), ['P1', 'A2']);
});

test('loadDingTalk 处理 rate_limited 回调展示限流中文提示', async () => {
  const errFnCode = slice(appSource, 'function loginReturnFailureMessage(', 'function loginLoadFailure(');
  const fnCode = slice(appSource, 'async function loadDingTalk(', 'function startDingTalk(');
  const elements = new Map();
  const getEl = id => {
    if (!elements.has(id)) elements.set(id, makeFakeElement('div', { id }));
    return elements.get(id);
  };
  const ctx = vm.createContext({
    encodeURIComponent,
    URLSearchParams,
    location: { search: '?dingtalk=rate_limited', hash: '' },
    sessionStorage: { removeItem() {} },
    history: { replaceState() {} },
    state: {},
    dingtalkInfo: {},
    dingtalkLoginReady: () => {},
    dingtalkReturnPath: () => '/',
    dingtalkStatusSequence: 0,
    updateSectionVisibility: () => {},
    rememberDashboardEntry: () => {},
    $: getEl,
    fetch: async () => ({ ok: true, json: async () => ({ enabled: false }) }),
    setTimeout,
    clearTimeout,
  });
  vm.runInContext(errFnCode + '\n' + fnCode, ctx);
  await ctx.loadDingTalk();
  assert.equal(getEl('login-error').textContent, '钉钉登录请求过于频繁，请 1 分钟后再试。');
  assert.equal(ctx.loginReturnFailureMessage('rate_limited'), '钉钉登录请求过于频繁，请 1 分钟后再试。');
});

test('confirmOwnerButton 发送 expected_updated_at 与 409 冲突刷新提示', async () => {
  const detailCode = slice(appSource, 'function confirmOwnerButton(', 'function renderDetail(');
  const apiCalls = [];
  const feedback = makeFakeElement('p');
  const ctx = vm.createContext({
    encodeURIComponent,
    node: makeFakeElement,
    state: { csrf: 'csrf-tok' },
    api: async (url, opts) => {
      apiCalls.push({ url, opts });
      const err = new Error('版本已变化');
      err.status = 409;
      throw err;
    },
    invalidatePendingDataRefresh: () => 1,
    readDashboardPair: async () => ({}),
    applyDashboardPair: () => {},
  });
  vm.runInContext(detailCode, ctx);
  const btn = ctx.confirmOwnerButton(
    { id: 'SYN-1', manual_updated_at: '2026-12-15T10:00:00+08:00' },
    { value: '张英' },
    '/api/items/',
    feedback,
  );
  await btn.dispatchEvent({ type: 'click' });
  assert.equal(apiCalls[0].opts.body.expected_updated_at, '2026-12-15T10:00:00+08:00');
  assert.match(feedback.textContent, /请点上方“刷新”/);
});

test('item-followup-form 重开已解决事项时不附带未更改的旧 closure_scope', async () => {
  const detailCode = slice(appSource, 'function confirmOwnerButton(', 'function render(');
  const boxes = {
    'item-detail': makeFakeElement('div'),
    'detail-dialog': makeFakeElement('div'),
  };
  const apiCalls = [];
  class FakeFormData {
    constructor(form) { this.form = form; }
    *[Symbol.iterator]() {
      const walk = el => {
        for (const c of el.children || []) {
          if (c && c.name) yieldVal.push([c.name, c.value]);
          walk(c);
        }
      };
      const yieldVal = [];
      walk(this.form);
      for (const pair of yieldVal) yield pair;
    }
  }
  const ctx = vm.createContext({
    FormData: FakeFormData,
    Event: class { constructor(type, opts) { this.type = type; Object.assign(this, opts); } },
    encodeURIComponent,
    node: makeFakeElement,
    clear: el => el.replaceChildren(),
    badge: s => makeFakeElement('span', {}, s),
    ownerText: i => i.owner || '未明确',
    textDate: v => String(v || ''),
    ownerEvidence: () => makeFakeElement('div'),
    renderEvidenceBlock: () => makeFakeElement('div'),
    officeOwnerSelect: i => makeFakeElement('select', { name: 'owner', value: i.owner || '' }),
    canEditItem: () => true,
    trackDraft: () => {},
    draftSnapshot: () => ({}),
    draftRequestCurrent: () => true,
    acknowledgeDraft: () => {},
    invalidatePendingDataRefresh: () => 2,
    readDashboardPair: async () => ({ snapshot: {}, production: {} }),
    applyDashboardPair: () => {},
    showError: () => {},
    statuses: ['待处理', '已解决'],
    state: { csrf: 'csrf-tok', snapshot: { items: [], after_sales: { cases: [] } } },
    $: id => boxes[id],
    api: async (url, opts) => { apiCalls.push({ url, opts }); return { ok: true }; },
  });
  vm.runInContext(detailCode, ctx);
  ctx.renderDetail({
    id: 'REOPEN-1',
    title: '已关闭误重开测试',
    category: '生产',
    group: '生产1群',
    status: '已解决',
    closure_scope: '仅一期完成',
    owner: '张英',
    deadline: '',
    last_seen: '2026-12-15T09:00:00+08:00',
    priority: { workdays: 0, since: '2026-12-15T09:00:00+08:00' },
    manual_updated_at: '2026-12-15T09:05:00+08:00',
  });
  const findForm = el => {
    for (const c of el?.children || []) {
      if (c && c.attributes && c.attributes.id === 'item-followup-form') return c;
      const nested = findForm(c);
      if (nested) return nested;
    }
    return null;
  };
  const form = findForm(boxes['item-detail']);
  assert.ok(form, '应生成跟进编辑表单');
  const findByName = (el, target) => {
    for (const c of el.children || []) {
      if (c && c.name === target) return c;
      const nested = findByName(c, target);
      if (nested) return nested;
    }
    return null;
  };
  findByName(form, 'status').value = '待处理';
  await form.dispatchEvent({ type: 'submit', preventDefault() {} });
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].opts.body.status, '待处理');
  assert.equal('closure_scope' in apiCalls[0].opts.body, false, '重开时不应回传未修改的旧完成范围');
});

test('production.js masterEditor 订单与单件均回传 expected_updated_at', async () => {
  const snippet = slice(prodSource, 'function productionSelect(', 'function stageEditor(');
  const apiCalls = [];
  const ctx = vm.createContext({
    encodeURIComponent,
    node: makeFakeElement,
    trackDraft: () => {},
    draftSnapshot: () => ({}),
    draftRequestCurrent: () => true,
    acknowledgeDraft: () => {},
    invalidatePendingDataRefresh: () => 1,
    readDashboardPair: async () => ({ snapshot: {}, production: {} }),
    applyDashboardPair: () => {},
    showError: () => {},
    state: { dataEpoch: 1, csrf: 'csrf' },
    api: async (url, opts) => { apiCalls.push({ url, opts }); return { ok: true }; },
  });
  vm.runInContext(snippet, ctx);
  for (const [kind, record] of [
    ['order', { id: 'ORD-1', title: '测试单', updated_at: '2026-12-15T11:00:00+08:00' }],
    ['piece', { id: 'PC-1', piece_label: '01', product_name: '恐龙', updated_at: '2026-12-15T11:05:00+08:00' }],
  ]) {
    const details = ctx.masterEditor(kind, record);
    const form = details.children.find(c => c.tagName === 'FORM');
    await form.dispatchEvent({ type: 'submit', preventDefault() {} });
  }
  assert.equal(apiCalls[0].opts.body.expected_updated_at, '2026-12-15T11:00:00+08:00');
  assert.equal(apiCalls[1].opts.body.expected_updated_at, '2026-12-15T11:05:00+08:00');
});

test('gateway.mjs header whitelist 放行 cf-connecting-ip', () => {
  const m = gatewaySource.match(/const allowed\s*=\s*new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(m, '未找到 allowed header 集合');
  const setObj = vm.runInNewContext(`new Set([${m[1]}])`);
  assert.ok(setObj.has('cf-connecting-ip'));
});
