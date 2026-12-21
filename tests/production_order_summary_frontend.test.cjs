'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// 执行实际发布的订单摘要、筛选与渲染函数；全部主档和DOM均为隔离虚构材料。
const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'production.js'), 'utf8');
const begin = source.indexOf('function productionPieceSummary(');
const end = source.indexOf("$('production-filter').addEventListener", begin);
assert.ok(begin >= 0 && end > begin, '必须执行实际订单渲染代码');
const shipped = source.slice(begin, end) + '\nlet productionSearchTimer=null;';
const draftSource = fs.readFileSync(path.join(__dirname, '..', 'web', 'draft-forms.js'), 'utf8');
const draftBegin = draftSource.indexOf('function openDraftEditors(');
const draftEnd = draftSource.indexOf('function pruneBusinessDrafts(', draftBegin);

class Element {
  constructor(tag, attributes = {}, text = '') {
    this.tag = tag; this.tagName = tag.toUpperCase(); this.attributes = attributes;
    this.childNodes = []; this.parentElement = null; this.ownText = String(text); this.dataset = {};
    this.value = attributes.value || ''; this.open = false; this.events = {};
    for (const [key, value] of Object.entries(attributes)) if (key.startsWith('data-')) {
      this.dataset[key.slice(5).replace(/-([a-z])/g, (_all, letter) => letter.toUpperCase())] = value;
    }
  }
  append(...children) { for (const child of children) { child.parentElement = this; this.childNodes.push(child); } }
  replaceChildren(...children) { for (const child of this.childNodes) child.parentElement = null; this.childNodes = []; this.ownText = ''; this.append(...children); }
  addEventListener(name, listener) { this.events[name] = listener; }
  click() { if (!this.disabled) this.events.click?.({ target: this }); }
  get textContent() { return [this.ownText, ...this.childNodes.map(child => child.textContent)].filter(Boolean).join(' '); }
  set textContent(value) { this.replaceChildren(); this.ownText = String(value); }
  matches(selector) {
    const tag = /^[a-z]+/i.exec(selector)?.[0];
    if (tag && tag !== this.tag) return false;
    const attr = /\[([^=\]]+)(?:="([^"]*)")?\]/.exec(selector);
    if (!attr) return true;
    if (attr[1] === 'open') return this.open;
    return Object.hasOwn(this.attributes, attr[1]) && (attr[2] === undefined || this.attributes[attr[1]] === attr[2]);
  }
  querySelectorAll(selector) { return this.childNodes.flatMap(child => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  focus() { this.focused = true; }
  scrollIntoView(options) { this.scrolled = options; }
}

function piece(id, states) {
  return { id, piece_label: id, product_name: '虚构产品' + id, delivery_state: '未安排', links: [], updates: [],
    stages: states.map((state, index) => ({ stage: '虚构工序' + index, state })) };
}
function fixtures() {
  return [
    { id: 'A', order_no: 'TEST-A', title: '虚构甲订单', business_contact: '虚构业务员', received_on: '2026-11-04',
      pieces: [piece('A1', ['返工', '返工', '暂缓', '未核对']), piece('A2', ['返工', '待业务确认']), piece('A3', ['合格', '进行中'])] },
    { id: 'B', order_no: 'TEST-B', title: '虚构乙订单', pieces: [piece('B1', ['未核对', '未核对'])] },
  ];
}
function harness() {
  const elements = Object.fromEntries(['production-orders', 'production-admin', 'production-count', 'piece-order', 'piece-form',
    'production-filter', 'production-search', 'production-search-clear', 'production-search-result', 'production-empty-note'].map(id => [id, new Element('div')]));
  elements['piece-form'].append(new Element('button'));
  elements['production-filter'].value = 'all';
  const state = { user: { role: 'viewer', permissions: {} }, production: { orders: fixtures() } };
  const node = (tag, attributes, text) => new Element(tag, attributes, text);
  const context = vm.createContext({ state, node, $: id => elements[id], clear: element => { element.replaceChildren(); return element; },
    clearTimeout: () => {}, canEditPiece: () => false, textDate: value => value || '未明确',
    stageEditor: () => node('div'), deliveryEditor: () => node('div'), linkEditor: () => node('div') });
  vm.runInContext(draftSource.slice(draftBegin, draftEnd) + '\n' + shipped, context);
  const render = openId => context.renderProduction(openId);
  const orderDetails = id => elements['production-orders'].querySelectorAll('[data-order-id]').find(detail => detail.dataset.orderId === id);
  const displayedPieces = id => orderDetails(id)?.querySelectorAll('[data-piece-id]').map(detail => detail.dataset.pieceId) || [];
  const headers = () => elements['production-orders'].querySelectorAll('button').filter(button => button.attributes.class === 'production-order-checkpoint');
  return { context, state, elements, render, orderDetails, displayedPieces, headers };
}

test('订单按涉及产品记录计数，同一产品同类多工序只计一次，跨类允许重叠', () => {
  const h = harness(), order = h.state.production.orders[0];
  const result = h.context.productionOrderAttention(order);
  assert.deepEqual(Array.from(result, row => [row.status, row.count]), [['待业务确认', 1], ['返工', 2], ['暂缓', 1], ['未核对', 1]]);
  assert.equal(order.pieces.length, 3);
  h.render();
  const text = h.elements['production-orders'].textContent;
  assert.match(text, /同一记录可计入多类/);
  assert.match(text, /未核对只表示尚无人工核对结论，不代表未开始/);
  assert.doesNotMatch(text, /%|完成率|整体完成/);
});

test('生产单折叠时摘要仍位于details外，摘要按钮不嵌套在summary内', () => {
  const h = harness(); h.render();
  const detail = h.orderDetails('A');
  assert.equal(detail.open, false);
  const group = detail.parentElement;
  assert.equal(group.attributes.class, 'production-order-group');
  assert.equal(group.childNodes[0].attributes.class, 'production-order-header');
  assert.equal(group.childNodes[0].querySelectorAll('button').length, 4);
  assert.equal(detail.querySelector('summary').querySelectorAll('button').length, 0);
  assert.match(group.childNodes[0].textContent, /TEST-A.*返工 2 条/);
});

test('点击返工摘要只显示该单匹配产品，打开首项并将焦点直接交给首项摘要', () => {
  const h = harness(); h.render();
  h.headers().find(button => button.attributes['data-state'] === '返工').click();
  assert.deepEqual(h.displayedPieces('A'), ['A1', 'A2']);
  assert.equal(h.orderDetails('B'), undefined);
  assert.equal(h.elements['production-filter'].value, 'A');
  const first = h.orderDetails('A').querySelector('[data-piece-id]');
  assert.equal(first.open, true);
  assert.equal(first.querySelector('summary').focused, true);
  assert.equal(first.querySelector('summary').scrolled.block, 'start');
  assert.match(h.orderDetails('A').textContent, /仅看返工涉及的 2 条产品记录 · 本单共 3 条/);
  assert.equal(h.elements['production-count'].textContent, '2 张生产单 · 4 条产品记录');
  assert.equal(h.elements['production-search-result'].textContent, '显示 1 / 2 张生产单 · 3 条产品记录');
});

test('显式直达解除生产单下拉和关键词冲突，正常搜索仍保留', () => {
  const h = harness(); h.render();
  h.elements['production-filter'].value = 'B'; h.elements['production-search'].value = '乙订单';
  h.context.selectProductionAttention('A', '暂缓');
  assert.equal(h.elements['production-filter'].value, 'A');
  assert.equal(h.elements['production-search'].value, '');
  assert.deepEqual(h.displayedPieces('A'), ['A1']);
  h.elements['production-search'].value = '甲订单';
  h.context.selectProductionAttention('A', '返工');
  assert.equal(h.elements['production-search'].value, '甲订单');
});

test('查看全部产品仅清除工序筛选，不更改主档总数及现有父筛选', () => {
  const h = harness(); h.render(); h.context.selectProductionAttention('A', '返工');
  const clear = h.orderDetails('A').querySelectorAll('button').find(button => button.attributes.class === 'production-filter-clear');
  clear.click();
  assert.equal(h.state.productionAttention, null);
  assert.equal(h.elements['production-filter'].value, 'A');
  assert.deepEqual(h.displayedPieces('A'), ['A1', 'A2', 'A3']);
  assert.equal(h.elements['production-count'].textContent, '2 张生产单 · 4 条产品记录');
  assert.equal(h.orderDetails('A').querySelector('summary').focused, true);
});

test('刷新保留状态筛选，匹配归零时给出清空入口且不冒充生产为零', () => {
  const h = harness(); h.render(); h.context.selectProductionAttention('A', '返工');
  h.state.production = JSON.parse(JSON.stringify(h.state.production));
  for (const product of h.state.production.orders[0].pieces) for (const stage of product.stages) if (stage.state === '返工') stage.state = '合格';
  h.render();
  assert.equal(h.state.productionAttention.status, '返工');
  assert.deepEqual(h.displayedPieces('A'), []);
  assert.match(h.orderDetails('A').textContent, /当前没有符合该工序状态的产品记录/);
  assert.match(h.orderDetails('A').textContent, /查看全部产品/);
  assert.equal(h.elements['production-count'].textContent, '2 张生产单 · 4 条产品记录');
});

test('保存后显式打开已离开该状态的产品会解除同单冲突，避免目标被筛掉', () => {
  const h = harness(); h.render(); h.context.selectProductionAttention('A', '返工');
  h.render('A3');
  assert.equal(h.state.productionAttention, null);
  assert.deepEqual(h.displayedPieces('A'), ['A1', 'A2', 'A3']);
  assert.equal(h.orderDetails('A').querySelectorAll('[data-piece-id]').find(detail => detail.dataset.pieceId === 'A3').open, true);
});

test('全部合格或空订单仍准确显示四类0条，不推断交付和完成百分比', () => {
  const h = harness();
  h.state.production.orders = [{ id: 'C', order_no: 'TEST-C', title: '虚构全合格', pieces: [piece('C1', ['合格'])] }, { id: 'D', title: '虚构空单', pieces: [] }];
  h.render();
  assert.equal(h.headers().length, 8);
  assert.ok(h.headers().every(button => button.disabled && /0 条/.test(button.textContent)));
  const text = h.elements['production-orders'].textContent;
  assert.match(text, /尚未登记产品记录，暂无可汇总的工序状态/);
  assert.match(text, /交付 未安排/);
  assert.doesNotMatch(text, /已交付|整单完成|完成率|%/);
});

test('退出协议清除筛选，订单消失或状态非法时安全重置，原始主档不变', () => {
  const h = harness(), before = JSON.stringify(h.state.production);
  h.render(); h.context.selectProductionAttention('A', '返工');
  assert.equal(JSON.stringify(h.state.production), before);
  h.context.resetProductionAttentionFilter(); assert.equal(h.state.productionAttention, null);
  h.state.productionAttention = { orderId: 'MISSING', status: '返工' }; h.render();
  assert.equal(h.state.productionAttention, null);
  h.state.productionAttention = { orderId: 'A', status: '不存在的状态' }; h.render();
  assert.equal(h.state.productionAttention, null);
  h.context.selectProductionAttention('MISSING', '返工'); h.context.selectProductionAttention('A', '不存在的状态');
  assert.equal(h.state.productionAttention, null);
});

test('重绘保留订单与单件原有展开记忆', () => {
  const h = harness(); h.render();
  const order = h.orderDetails('A'); order.open = true;
  const product = order.querySelectorAll('[data-piece-id]').find(detail => detail.dataset.pieceId === 'A3'); product.open = true;
  h.render();
  assert.equal(h.orderDetails('A').open, true);
  assert.equal(h.orderDetails('A').querySelectorAll('[data-piece-id]').find(detail => detail.dataset.pieceId === 'A3').open, true);
});

test('后台重绘保留管理员登记单件时已选所属订单，仅在订单消失后重置', () => {
  const h = harness(); h.render();
  h.elements['piece-order'].value = 'B'; h.render();
  assert.equal(h.elements['piece-order'].value, 'B');
  h.state.production.orders = h.state.production.orders.filter(order => order.id !== 'B'); h.render();
  assert.equal(h.elements['piece-order'].value, '');
});

test('生产保存后通过共享成对读取和应用路径刷新，忽略迟到响应并保留单件直达', async () => {
  const reloadBegin = source.indexOf('async function reloadProduction('), reloadEnd = source.indexOf('function productionSave(', reloadBegin);
  let finish; const calls = [], state = { dataEpoch: 7, csrf: 'current-session', snapshot: { revision: 'old' }, production: { revision: 'old' } };
  const context = vm.createContext({ state,
    readDashboardPair: (epoch, session) => { calls.push({ action: 'read-pair', epoch, session }); return new Promise(resolve => { finish = resolve; }); },
    invalidatePendingDataRefresh: () => { calls.push('invalidate'); return ++state.dataEpoch; }, draftRequestCurrent: () => true,
    applyDashboardPair: (data, options) => { calls.push({ action: 'apply-pair', data, options }); state.snapshot = data.snapshot; state.production = data.production; } });
  vm.runInContext(source.slice(reloadBegin, reloadEnd), context);
  const pending = context.reloadProduction('P1');
  assert.equal(state.dataEpoch, 8); assert.deepEqual(calls, ['invalidate', { action: 'read-pair', epoch: 8, session: 'current-session' }]);
  state.dataEpoch = 9; finish({ snapshot: { revision: 'late' }, production: { revision: 'late' } }); await pending;
  assert.equal(state.snapshot.revision, 'old'); assert.equal(state.production.revision, 'old'); assert.equal(calls.length, 2);
  const current = context.reloadProduction('P1'); finish({ snapshot: { revision: 'current' }, production: { revision: 'current' } }); await current;
  assert.equal(state.snapshot.revision, 'current'); assert.equal(state.production.revision, 'current');
  const applied = calls.at(-1); assert.equal(applied.action, 'apply-pair'); assert.equal(applied.options.force, true); assert.equal(applied.options.productionOpenId, 'P1');
  const ignored = context.reloadProduction('P1'); finish(null); await ignored;
  assert.equal(calls.filter(call => call.action === 'apply-pair').length, 1, '旧会话返回null也不调用应用');
});
