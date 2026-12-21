'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// 完整执行实际app.js，包括启动和事件注册；不复制恢复、api或load实现。
// 全部请求均为可控的合成Promise，不访问真实身份接口或浏览器Cookie。
const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'index.html'), 'utf8');
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const flush = () => new Promise(resolve => setImmediate(resolve));

class Events {
  constructor() { this.listeners = new Map(); }
  addEventListener(type, callback) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(callback);
  }
  emit(type, event = {}) { return (this.listeners.get(type) || []).map(callback => callback({ type, ...event })); }
}
class Element extends Events {
  constructor(id = '') {
    super(); this.id = id; this.hidden = false; this.value = ''; this.textContent = ''; this.checked = false;
    this.disabled = false; this.open = false; this.dataset = {}; this.children = []; this.attributes = {};
    this.username = { value: '' }; this.password = { value: '' };
    this.classList = { remove() {}, toggle() { return false; } };
    this.style = { getPropertyValue() { return ''; }, setProperty() {} };
  }
  append(...children) { this.children.push(...children); }
  get options() { return this.children; }
  replaceChildren(...children) { this.children = children; this.textContent = ''; }
  setAttribute(key, value) { this.attributes[key] = value; }
  removeAttribute(key) { delete this.attributes[key]; }
  querySelector(selector) {
    if (!this.selectors) this.selectors = new Map();
    if (!this.selectors.has(selector)) this.selectors.set(selector, new Element());
    return this.selectors.get(selector);
  }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { height: 80, top: 80 }; }
  reset() { this.resetCount = (this.resetCount || 0) + 1; }
  close() { this.open = false; }
  focus() { this.focused = true; }
}

function harness({ dingtalk = false, abortController = true, entry = '/', savedEntry = null, realLoginView = false } = {}) {
  const initialIds = new Map([...html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*>/g)].map(match => [match[1], /\shidden(?:\s|>)/.test(match[0])]));
  const elements = new Map(), calls = [], timers = new Map(), renders = [], navigations = [];
  let timerId = 0, intervals = 0;
  const element = id => {
    assert.ok(initialIds.has(id), '当前HTML应包含实际代码引用的元素：' + id);
    if (!elements.has(id)) { const e = new Element(id); e.hidden = initialIds.get(id); elements.set(id, e); }
    return elements.get(id);
  };
  const document = Object.assign(new Events(), {
    visibilityState: 'visible', hidden: false, activeElement: null,
    getElementById: element, querySelectorAll: () => [], querySelector: () => new Element(),
    createElement: tag => new Element(tag), head: { append() {} }, documentElement: new Element('document'),
  });
  const window = Object.assign(new Events(), { innerWidth: 1200, innerHeight: 900, scrollTo() {},
    matchMedia: () => new Events(), DinoDingTalk: { requestAuthCode: async () => ({ code: 'synthetic-native-result' }) } });
  const navigator = { userAgent: dingtalk ? 'Mozilla/5.0 DingTalk/8.0.0' : 'Mozilla/5.0' };
  const origin = 'https://dashboard.example.test';
  const url = new URL(entry, origin);
  const location = { search: url.search, origin, pathname: url.pathname, hash: url.hash, assign: value => navigations.push(value) };
  const storage = new Map(savedEntry ? [['dashboard-dingtalk-entry', JSON.stringify({path:savedEntry,at:Date.now()})]] : []);
  const context = vm.createContext({ document, window, navigator, location, URL, URLSearchParams,
    ...(abortController ? { AbortController } : {}),
    history: { replaceState(_state,_title,value) { const next = new URL(value,origin); location.pathname=next.pathname; location.search=next.search; location.hash=next.hash; } },
    sessionStorage: { getItem: key => storage.get(key) ?? null, setItem: (key,value) => storage.set(key,value), removeItem: key => storage.delete(key) },
    fetch: (requestUrl, options = {}) => { const url = requestUrl.split('?')[0], request = deferred(); calls.push({ url, requestUrl, options, ...request, settled: false, jsonReads: 0, bodyCancels: 0 }); return request.promise; },
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); }, setInterval() { intervals++; return 1; }, clearInterval() {},
    requestAnimationFrame: callback => callback(), clearBusinessDraftUser() {}, setBusinessDraftUser() {},
  });
  vm.runInContext(source, context, { timeout: 1000, filename: 'web/app.js' });
  // 启动请求保持pending，所以仅替换最终业务绘制/辅助项；所有load/api/auth和事件保持实际发布实现。
  context.recordRender = () => renders.push(vm.runInContext('state.user?.username', context));
  vm.runInContext('initFilters=()=>{};render=recordRender;renderProduction=()=>{};refreshJob=()=>{};downloadNotificationReport=()=>{};' + (realLoginView?'':'initLoginView=()=>null;'), context);
  const read = code => vm.runInContext(code, context);
  const pending = url => { const call = calls.find(call => !call.settled && call.url === url); assert.ok(call, '必须发起真实代码请求 ' + url); return call; };
  const resolve = (call, body, status = 200) => {
    call.settled = true;
    call.resolve({ ok: status >= 200 && status < 300, status, body: { cancel() { call.bodyCancels++; return Promise.resolve(); } },
      async json() { call.jsonReads++; return body; } });
  };
  const reply = async (url, body, status = 200) => { const call = pending(url); resolve(call, body, status); await flush(); return call; };
  const status = async (call, code) => { resolve(call, { ignored: 'probe-must-not-read-identity-body' }, code); await flush(); };
  const ready = async () => {
    await reply('/api/auth/dingtalk', { enabled: true, binding_pending: false, login_url: '/auth/dingtalk/start' });
    await reply('/api/me', { error: '请先登录' }, 401);
    assert.equal(read('loginBootstrapComplete'), true); assert.equal(read('state.loginLoadRunning'), false);
  };
  const finishLoad = async (name = 'restored-user') => {
    await reply('/api/me', me(name)); await reply('/api/dashboard', snapshot(name)); await reply('/api/production', production(name));
  };
  const trigger = type => {
    if (type === 'pageshow') window.emit('pageshow', { persisted: true });
    else if (type === 'focus') window.emit('focus');
    else document.emit('visibilitychange');
  };
  const form = () => {
    element('login-error').textContent = '保留的登录提示';
  };
  return { calls, timers, renders, navigations, document, window, navigator, location, storage, element, read, pending, reply, status, resolve, ready, finishLoad, trigger, form,
    get state() { return read('state'); }, get intervals() { return intervals; },
    async timeout(delay) { const timer = [...timers.entries()].find(([, value]) => value.delay === delay); assert.ok(timer, '应存在指定超时：' + delay); timers.delete(timer[0]); timer[1].callback(); await flush(); },
  };
}
const me = name => ({ user: { username: name, display_name: '合成用户', role: 'viewer', must_change_password: false }, csrf: name + '-session', lan_url: 'https://dashboard.example.test' });
const snapshot = name => ({ marker: name, office_staff: [], items: [], coverage: {} });
const production = name => ({ marker: name, orders: [] });

test('从质检与标签入口打开时先验证身份，登录后直达质检页面', async () => {
  const h = harness({entry:'/quality-labels',realLoginView:true});
  await h.ready();
  assert.equal(h.element('application').hidden,true);
  assert.equal(h.calls.some(call=>call.url==='/api/production'),false);
  h.read('void load()');
  await h.finishLoad();
  assert.equal(h.state.page,'quality-labels');
  assert.equal(h.element('application').hidden,false);
});

test('同一标签页从钉钉授权回跳后恢复售后入口并消耗暂存位置', async () => {
  const h = harness({entry:'/?dingtalk=ok',savedEntry:'/after-sales',realLoginView:true});
  await h.reply('/api/auth/dingtalk',{enabled:true,login_url:'/auth/dingtalk/start'});
  await h.finishLoad();
  assert.equal(h.location.pathname,'/after-sales');
  assert.equal(h.location.search,'');
  assert.equal(h.state.page,'after-sales');
  assert.equal(h.storage.has('dashboard-dingtalk-entry'),false);
});

for (const event of ['pageshow', 'focus', 'visibilitychange']) {
  test(event + '通过真实事件注册恢复同源已登录会话，probe不读取身份正文', async () => {
    const h = harness(); await h.ready(); const before = h.calls.length;
    h.trigger(event); const probe = h.pending('/api/me'); await h.status(probe, 200);
    assert.equal(probe.options.credentials, 'same-origin'); assert.equal(probe.options.cache, 'no-store'); assert.equal(probe.jsonReads, 0);
    assert.equal(h.state.loginLoadRunning, true); await h.finishLoad();
    assert.deepEqual(h.calls.slice(before).map(call => call.url), ['/api/me', '/api/me', '/api/dashboard', '/api/production']);
    assert.equal(h.state.user.username, 'restored-user'); assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-screen').hidden, true);
    assert.equal(h.renders.length, 1); assert.equal(h.state.loginLoadRunning, false); assert.deepEqual(h.navigations, []);
    assert.equal(h.timers.size, 0); assert.equal(h.intervals, 0, '恢复只能由事件触发，不增加轮询');
  });

  test(event + '探测匿名401不清空登录输入和原提示，也不启动业务读取', async () => {
    const h = harness(); await h.ready(); h.form(); const before = h.calls.length, epoch = h.state.dataEpoch;
    h.trigger(event); const probe = h.pending('/api/me'); await h.status(probe, 401);
    assert.equal(h.element('login-error').textContent, '保留的登录提示'); assert.equal(h.state.dataEpoch, epoch);
    assert.equal(h.state.user, null); assert.equal(probe.jsonReads, 0); assert.equal(h.calls.length, before + 1);
  });
}

test('探测网络失败保持匿名表单与错误提示，后续没有自动重试定时器', async () => {
  const h = harness(); await h.ready(); h.form(); const before = h.calls.length;
  h.trigger('focus'); const probe = h.pending('/api/me'); probe.settled = true; probe.reject(new TypeError('synthetic-network-failure')); await flush();
  assert.equal(h.element('login-error').textContent, '保留的登录提示');
  assert.equal(h.calls.length, before + 1); assert.equal(h.timers.size, 0); assert.equal(h.intervals, 0);
});

test('并发pageshow/focus/visible只发一个probe；实际load进行中不再发第二轮', async () => {
  const h = harness(); await h.ready(); const before = h.calls.length;
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange');
  assert.equal(h.calls.length, before + 1); const probe = h.pending('/api/me'); await h.status(probe, 200);
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange');
  assert.equal(h.calls.length, before + 2, '200后只有一次正式/me，不能叠加probe');
  await h.finishLoad(); assert.equal(h.renders.length, 1); assert.equal(h.calls.length, before + 4); assert.equal(h.timers.size, 0);
});

test('初始钉钉状态和首轮load未完成时，恢复事件不与启动流程竞态', async () => {
  const h = harness();
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange'); assert.equal(h.calls.length, 2);
  await h.reply('/api/auth/dingtalk', { enabled: true, binding_pending: false });
  assert.equal(h.state.loginLoadRunning, true);
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange'); assert.equal(h.calls.length, 2);
  await h.reply('/api/me', { error: '请先登录' }, 401);
  assert.equal(h.read('loginBootstrapComplete'), true); assert.equal(h.state.loginLoadRunning, false);
  h.trigger('focus'); assert.equal(h.calls.length, 3); await h.status(h.pending('/api/me'), 401);
});

test('pageshow非BFCache恢复与不可见visibilitychange不触发探测', async () => {
  const h = harness(); await h.ready(); const before = h.calls.length;
  h.window.emit('pageshow', { persisted: false });
  h.document.visibilityState = 'hidden'; h.document.hidden = true; h.document.emit('visibilitychange'); h.window.emit('focus');
  await flush(); assert.equal(h.calls.length, before);
});

for (const [label, change] of [
  ['绑定表单可见', h => { h.element('dingtalk-binding').hidden = false; }],
  ['绑定状态待确认', h => h.read('dingtalkInfo.binding_pending=true')],
  ['业务页已打开', h => { h.element('application').hidden = false; h.element('login-screen').hidden = true; }],
  ['页面不可见', h => { h.document.visibilityState = 'hidden'; h.document.hidden = true; }],
  ['已确认身份的错误恢复面板', h => { h.state.user = me('verified').user; h.element('login-error').textContent = '身份已确认，资料暂未载入'; }],
  ['原生身份确认页面', h => { h.element('dingtalk-auto-screen').hidden = false; }],
]) test(label + '时恢复事件不会干扰当前流程', async () => {
  const h = harness(); await h.ready(); change(h); const before = h.calls.length;
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange'); await flush();
  assert.equal(h.calls.length, before); assert.equal(h.timers.size, 0);
});

for (const [label, change] of [
  ['epoch变化', h => { h.state.dataEpoch++; }],
  ['csrf变化', h => { h.state.csrf = 'new-session'; }],
  ['出现绑定表单', h => { h.element('dingtalk-binding').hidden = false; }],
  ['服务端绑定状态变化', h => h.read('dingtalkInfo.binding_pending=true')],
]) test('probe晚到200遇到' + label + '不会再启动load', async () => {
  const h = harness(); await h.ready(); h.trigger('focus'); const probe = h.pending('/api/me'), before = h.calls.length;
  change(h); await h.status(probe, 200);
  assert.equal(h.calls.length, before); assert.equal(h.state.user, null); assert.equal(h.renders.length, 0);
});

test('probe晚到200不能覆盖已经启动的新load轮次', async () => {
  const h = harness(); await h.ready(); h.trigger('focus'); const probe = h.pending('/api/me');
  const load = h.read('load({loginIntent:"password"})');
  const before = h.calls.length, newMe = h.calls.filter(call => !call.settled && call.url === '/api/me').find(call => call !== probe);
  assert.ok(newMe); await h.status(probe, 200); assert.equal(h.calls.length, before);
  h.resolve(newMe, me('password-user')); await flush(); await h.reply('/api/dashboard', snapshot('password-user')); await h.reply('/api/production', production('password-user'));
  assert.equal(await load, true); assert.equal(h.state.user.username, 'password-user'); assert.equal(h.renders.length, 1);
});

test('无AbortController时probe仍有8秒上限，超时晚200不恢复且不清表单', async () => {
  const h = harness({ abortController: false }); await h.ready(); h.form(); const before = h.calls.length;
  h.trigger('focus'); const probe = h.pending('/api/me'); await h.timeout(8000);
  assert.equal(h.element('login-error').textContent, '保留的登录提示');
  await h.status(probe, 200); assert.equal(h.calls.length, before + 1); assert.equal(h.renders.length, 0); assert.equal(h.state.user, null);
  assert.equal(h.timers.size, 0); assert.equal(h.intervals, 0);
});

test('钉钉端内保持原生身份确认，启动中和启动结束后的恢复事件均不沿用旧会话', async () => {
  const h = harness({ dingtalk: true });
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange'); assert.equal(h.calls.length, 1);
  await h.reply('/api/auth/dingtalk', { enabled: true, binding_pending: false });
  await h.reply('/api/auth/dingtalk/workbench/start', { corpId: 'synthetic-corp', nonce: 'synthetic-nonce' });
  await h.reply('/api/auth/dingtalk/workbench/login', { binding_pending: false });
  await h.reply('/api/auth/dingtalk', { enabled: true, binding_pending: false });
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange');
  await h.reply('/api/me', { error: '请先登录' }, 401);
  const before = h.calls.length; assert.equal(h.read('loginBootstrapComplete'), true);
  h.trigger('focus'); h.trigger('pageshow'); h.trigger('visibilitychange'); await flush(); assert.equal(h.calls.length, before);
  assert.equal(h.calls.filter(call => call.url === '/api/auth/dingtalk/workbench/start').length, 1);
  assert.equal(h.timers.size, 0); assert.equal(h.intervals, 0);
});

test('首页 HTML 与回调初始同为验证态，有效会话先于入口配置和业务数据可操作',async()=>{
 const h=harness({entry:'/?dingtalk=ok',savedEntry:'/after-sales',realLoginView:true});
 assert.equal(h.element('dingtalk-auto-screen').hidden,false);assert.equal(h.element('login-screen').hidden,true);
 assert.equal(h.element('application').hidden,true);assert.equal(h.calls.length,2);
 assert.equal(h.calls.some(x=>x.url==='/api/dashboard'),false);
 await h.reply('/api/me',me('callback'));
 assert.equal(h.element('login-screen').hidden,true);assert.equal(h.element('application').hidden,false);
 assert.equal(h.element('dingtalk-auto-screen').hidden,true);assert.match(h.element('user-name').textContent,/合成用户/);assert.equal(h.read('state.user.username'),'callback');
 assert.equal(h.read('state.page'),'after-sales');h.pending('/api/dashboard');h.pending('/api/production');
 // 入口配置迟到也不能把已确认的人送回登录或发起原生挑战。
 await h.reply('/api/auth/dingtalk',{enabled:true,oauth_handoff:'session'});
 assert.equal(h.element('application').hidden,false);
 await h.reply('/api/dashboard',snapshot('callback'));await h.reply('/api/production',production('callback'));
 assert.equal(h.element('login-screen').hidden,true);assert.equal(h.read('state.page'),'after-sales');
});

test('内置钉钉入口网络故障可原地重试，失败时不读取旧用户业务或发起授权',async()=>{
 const h=harness({dingtalk:true});const s=h.pending('/api/auth/dingtalk');s.settled=true;s.reject(new TypeError('network'));await flush();
 assert.equal(h.element('login-screen').hidden,false);assert.equal(h.element('login-load-retry').hidden,false);assert.equal(h.read('state.user'),null);
 h.element('login-load-retry').emit('click');await flush();
 assert.equal(h.calls.length,2);assert.equal(h.calls[1].url,'/api/auth/dingtalk');
 await h.reply('/api/auth/dingtalk',{enabled:true,oauth_handoff:'binding',binding_pending:true});
 assert.equal(h.element('dingtalk-binding').hidden,false);assert.equal(h.calls.length,2);
});
