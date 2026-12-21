'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// 只使用合成响应与DOM；执行真实api/load/showLogin及私有视图重置，避免鉴权单函数桩掩盖集成失败。
const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8');
function section(start, end) {
  const first = source.indexOf(start), last = source.indexOf(end, first);
  assert.ok(first >= 0 && last > first, '必须执行实际发布函数：' + start);
  return source.slice(first, last);
}
const nodeSource = section('function node(', 'function reportPeriod(');
const loadSource = section('function showError(', 'function initFilters(');
const authSource = section('const dashboardLinks=', 'const reportLinkKey=') + section('let dingtalkInfo=', 'async function bootLogin()');
const bootStart = source.indexOf('async function bootLogin()', source.indexOf('let dingtalkInfo='));
assert.ok(bootStart >= 0, '必须执行实际鉴权启动分支');
const bootSource = source.slice(bootStart);
const retryBinding = source.split(/\r?\n/).find(line => line.includes("$('login-load-retry')") && line.includes("addEventListener('click',retryLoginLoad)"));
assert.ok(retryBinding, '必须执行正式重试按钮事件绑定');
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const response = (body, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => body });
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(id = '') {
    this.id = id; this.hidden = false; this.value = ''; this.textContent = ''; this.checked = false; this.disabled = false;
    this.open = false; this.dataset = {}; this.children = []; this.listeners = new Map(); this.attributes = {};
    this.classList = { remove() {}, toggle() { return false; } };
    this.password = { value: '' };
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; this.textContent = ''; }
  setAttribute(key, value) { this.attributes[key] = value; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(type, listener) { this.listeners.set(type, listener); }
  querySelector(selector) {
    if (!this.selectors) this.selectors = new Map();
    if (!this.selectors.has(selector)) this.selectors.set(selector, new Element());
    return this.selectors.get(selector);
  }
  querySelectorAll() { return []; }
  reset() { this.resetCount = (this.resetCount || 0) + 1; }
  close() { this.open = false; }
  focus() { this.focused = true; }
}

function harness({ abortController = true, open = false, search = '', browser = false } = {}) {
  const elements = new Map(), calls = [], timers = new Map(), renders = [], authorizations = [], controllers = [];
  let timerId = 0, clock = 0, renderError = null;
  const element = id => {
    if (!elements.has(id)) elements.set(id, new Element(id));
    return elements.get(id);
  };
  for (const id of ['password-required-screen', 'dingtalk-auto-screen', 'global-error', 'login-load-retry']) element(id).hidden = true;
  element('application').hidden = !open; element('login-screen').hidden = open;
  const state = { user: open ? { username: 'existing', display_name: '合成用户', role: 'viewer' } : null,
    csrf: open ? 'existing-session' : null, snapshot: { marker: 'old-snapshot', items: [] }, production: { marker: 'old-production', orders: [] }, dataEpoch: 0 };
  class TrackingAbortController extends AbortController {
    constructor() { super(); controllers.push(this); }
  }
  const location = { search, origin: 'https://dashboard.example.test', pathname: '/', hash: '', assign: url => authorizations.push(url) };
  const context = vm.createContext({ state, URL, URLSearchParams,
    ...(abortController ? { AbortController: TrackingAbortController } : {}),
    $: element, location, history: { replaceState(_state, _title, url) { location.search = new URL(url, location.origin).search; } },
    navigator: { userAgent: browser ? 'Mozilla/5.0' : 'Mozilla/5.0 DingTalk/8.0.0' },
    window: { DinoDingTalk: { requestAuthCode: async () => ({ code: 'synthetic-auth-code' }) }, addEventListener() {} },
    document: { activeElement: null, visibilityState: 'visible', addEventListener() {}, createElement: tag => new Element(tag), querySelectorAll: () => [], head: { append() {} } },
    fetch: (requestUrl, options = {}) => { const url = requestUrl.split('?')[0], request = deferred(); calls.push({ url, requestUrl, options, ...request, settled: false }); return request.promise; },
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay, at: clock + delay }); return id; },
    clearTimeout(id) { timers.delete(id); }, requestAnimationFrame: callback => callback(),
    clearBusinessDraftUser() {}, setBusinessDraftUser() {}, initFilters() {}, initLoginView: () => null,
    refreshJob() {}, downloadNotificationReport() {}, setPage() { context.updateSectionVisibility(); }, renderProduction() {}, renderQualityLabels() {},
    render() { if (renderError) throw renderError; renders.push({ user: state.user?.username, snapshot: state.snapshot, production: state.production }); },
  });
  vm.runInContext('let jobTimer=null,lastJob=null;\n' + nodeSource + '\n' + loadSource + '\n' + authSource + '\n' + retryBinding, context);
  const pending = url => {
    const call = calls.find(call => !call.settled && call.url === url);
    assert.ok(call, '必须请求实际接口 ' + url); return call;
  };
  const reply = async (url, body, status = 200) => { const call = pending(url); call.settled = true; call.resolve(response(body, status)); await flush(); };
  const finish = async (promise, name = 'synthetic') => {
    await reply('/api/me', me(name));
    await reply('/api/dashboard', snapshot(name));
    await reply('/api/production', production(name));
    return await promise;
  };
  return { state, context, element, calls, timers, renders, controllers, authorizations, reply, pending, finish,
    load: options => context.load(options),
    boot: () => vm.runInContext(bootSource, context),
    authInfo: () => vm.runInContext('dingtalkInfo', context),
    setRenderError(error) { renderError = error; },
    async timeout(delay = 20000) { const timer = [...timers.entries()].find(([, value]) => value.delay === delay); assert.ok(timer, '必须存在超时计时器'); timers.delete(timer[0]); timer[1].callback(); await flush(); },
    async advance(milliseconds) {
      const end = clock + milliseconds;
      while (true) {
        const next = [...timers.entries()].filter(([, value]) => value.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!next) break;
        clock = next[1].at; timers.delete(next[0]); next[1].callback(); await flush();
      }
      clock = end; await flush();
    },
    async auth(info = {}, returnHint = '') {
      if (returnHint) location.search = returnHint;
      const ready = context.loadDingTalk(); await reply('/api/auth/dingtalk', { enabled: true, login_url: '/auth/dingtalk/start', binding_pending: false, ...info }); await ready;
    },
  };
}
const me = name => ({ user: { username: name, display_name: '合成用户', role: 'viewer', must_change_password: false }, csrf: name + '-session', lan_url: 'https://dashboard.example.test' });
const snapshot = name => ({ marker: name, office_staff: [], items: [], coverage: {} });
const production = name => ({ marker: name, orders: [] });
const privateDetail = 'fixture-response-private-detail-do-not-display';

test('没有AbortController的浏览器仍能执行真实load完整载入，不绕过身份认证', async () => {
  const h = harness({ abortController: false }), pending = h.load();
  assert.equal(await h.finish(pending), true);
  assert.deepEqual(h.calls.map(call => call.url), ['/api/me', '/api/dashboard', '/api/production']);
  assert.equal(h.state.user.username, 'synthetic'); assert.equal(h.element('application').hidden, false);
  assert.equal(h.element('login-screen').hidden, true); assert.equal(h.element('login-load-retry').hidden, true);
});

test('认证后先进入本人工作区，两份业务并发，台账完成立即可用',async()=>{
 const h=harness(),initial=h.load({loginIntent:'oauth'});
 await h.reply('/api/me',me('slow-data'));
 assert.equal(h.element('application').hidden,false);
 assert.equal(h.element('login-screen').hidden,true);
 assert.match(h.element('user-name').textContent,/合成用户/);
 assert.equal(h.state.snapshot,null);assert.equal(h.state.production,null);
 assert.equal(h.renders.length,0);h.pending('/api/dashboard');h.pending('/api/production');
 await h.advance(25000);await h.reply('/api/dashboard',snapshot('slow-data'));
 assert.equal(h.state.snapshot.marker,'slow-data');assert.equal(h.state.production,null);assert.equal(h.renders.length,1);
 await h.advance(5000);await h.reply('/api/production',production('slow-data'));assert.equal(await initial,true);
});

test('业务正文超时仍可使用已完成部分及账号栏，专属区显示安全诊断',async()=>{
 const h=harness(),initial=h.load();await h.reply('/api/me',me('timeout'));
 const call=h.pending('/api/dashboard'),json=deferred();call.settled=true;call.resolve({ok:true,status:200,json:()=>json.promise});
 await h.reply('/api/production',production('timeout'));await h.advance(60000);assert.equal(await initial,false);
 assert.equal(h.state.production.marker,'timeout');assert.equal(h.state.snapshot,null);
 assert.equal(h.element('application').hidden,false);assert.equal(h.element('login-screen').hidden,true);
 assert.match(h.element('page-load-status').textContent,/读取超时.*L02 \/ HTTP 200/);
 json.resolve(snapshot('late'));await flush();assert.equal(h.state.snapshot,null);
});
for (const [url, options] of [['/api/me', {}], ['/api/items/synthetic', { method: 'PATCH', body: { closure_note: '虚构说明' } }]]) {
  test('身份与写入仍保持20秒期限，即使内部选项尝试延长：' + url, async () => {
    const h = harness(), pending = h.context.api(url, { ...options, requestTimeoutMs: 60000 });
    const rejected = assert.rejects(pending, error => error.code === 'request_timeout' && error.status === undefined);
    const call = h.pending(url); assert.equal(call.options.requestTimeoutMs, undefined);
    await h.advance(19999); assert.equal(call.options.signal.aborted, false);
    await h.advance(1); await rejected; assert.equal(call.options.signal.aborted, true);
  });
}

test('内部业务期限仅接受上限60秒内的有限正数，非法选项回退20秒且不传fetch', async () => {
  for (const value of [0, -1, NaN, Infinity, '60000', 60001]) {
    const h = harness(), pending = h.context.api('/api/dashboard', { requestTimeoutMs: value });
    const rejected = assert.rejects(pending, error => error.code === 'request_timeout');
    assert.equal(h.calls[0].options.requestTimeoutMs, undefined);
    assert.ok([...h.timers.values()].every(timer => timer.delay === 20000));
    await h.advance(20000); await rejected;
  }
});

test('60秒业务期限后晚到401不能清空随后成功的新登录', async () => {
  const h = harness(), first = h.load({ loginIntent: 'oauth' });
  await h.reply('/api/me', me('old-data'));
  const oldRequest = h.pending('/api/dashboard');
  await h.advance(60000); assert.equal(await first, false);
  h.pending('/api/production').settled=true; oldRequest.settled = true; // 已超时请求仍可能在服务端完成，但不得被本轮reply选中。
  const latest = h.load({ loginIntent: 'password' }); await h.finish(latest, 'new-data');
  oldRequest.resolve(response({ error: privateDetail }, 401)); await flush();
  assert.equal(h.state.user.username, 'new-data'); assert.equal(h.state.csrf, 'new-data-session');
  assert.equal(h.state.snapshot.marker, 'new-data'); assert.equal(h.element('application').hidden, false);
  assert.equal(h.element('login-screen').hidden, true); assert.equal(h.element('login-error').textContent, '');
});

test('成对后台刷新同样允许两份业务正文在20秒后完成，仍一次返回同轮资料', async () => {
  const h = harness(), initial = h.load(); await h.finish(initial, 'refresh-user');
  const pair = h.context.readDashboardPair(h.state.dataEpoch, h.state.csrf);
  const bodies = [];
  for (const url of ['/api/dashboard', '/api/production']) {
    const call = h.pending(url), json = deferred(); call.settled = true;
    call.resolve({ ok: true, status: 200, json: () => json.promise }); bodies.push(json);
    assert.equal(call.options.requestTimeoutMs, undefined);
  }
  await flush(); await h.advance(25000);
  assert.equal(h.state.user.username, 'refresh-user');
  bodies[0].resolve(snapshot('fresh-pair')); bodies[1].resolve(production('fresh-pair'));
  const fresh = await pair;
  assert.equal(fresh.snapshot.marker, 'fresh-pair'); assert.equal(fresh.production.marker, 'fresh-pair');
  assert.equal(fresh.session, h.state.csrf); assert.equal(fresh.epoch, h.state.dataEpoch);
});

test('已收到失败HTTP状态后正文挂起，超时错误仍保留受控状态且不泄露正文', async () => {
  const h = harness(), pending = h.context.api('/api/dashboard', { requestTimeoutMs: 60000 });
  const rejected = assert.rejects(pending, error => error.code === 'request_timeout' && error.status === 503 && !error.message.includes(privateDetail));
  const call = h.pending('/api/dashboard'); call.settled = true;
  call.resolve({ ok: false, status: 503, json: () => new Promise(() => {}) }); await flush();
  await h.advance(60000); await rejected;
});

for (const native of [false, true]) test('通用API超时不依赖AbortController，晚到401不能清空新会话：native=' + native, async () => {
  const h = harness({ abortController: native, open: true }), pending = h.context.api('/api/dashboard');
  const rejected = assert.rejects(pending, error => error.code === 'request_timeout' && /超时/.test(error.message));
  const call = h.pending('/api/dashboard'); await h.timeout(); await rejected;
  if (native) assert.equal(call.options.signal.aborted, true, '支持原生中止时应同时中止请求');
  else assert.equal(call.options.signal, undefined);
  h.state.user = { username: 'new-user' }; h.state.csrf = 'new-session'; h.state.snapshot = { marker: 'new-private-view' };
  call.settled = true; call.resolve(response({ error: privateDetail }, 401)); await flush();
  assert.equal(h.state.user.username, 'new-user'); assert.equal(h.state.csrf, 'new-session'); assert.equal(h.state.snapshot.marker, 'new-private-view');
  assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-error').textContent, '');
});

test('HTTP错误只保留受控status和业务code，不需要回显响应全文', async () => {
  const h = harness(), pending = h.context.api('/api/me');
  const rejected = assert.rejects(pending, error => error.status === 503 && error.code === 'service_unavailable');
  await h.reply('/api/me', { error: '服务暂不可用', code: 'service_unavailable', secret: privateDetail }, 503); await rejected;
});

for (const kind of ['oauth', 'password']) test(kind + '返回后me401显示会话未保留/已过期和L01，不静默回登录页', async () => {
  const h = harness();
  if (kind === 'oauth') await h.auth({ oauth_handoff: 'session' });
  const pending = h.load(kind === 'password' ? { loginIntent: 'password' } : undefined);
  await h.reply('/api/me', { error: privateDetail }, 401); assert.equal(await pending, false);
  const text = h.element('login-error').textContent;
  assert.match(text, /会话.*(?:未保留|过期)|(?:未保留|过期).*会话/); assert.match(text, /L01/); assert.match(text, /401/);
  assert.doesNotMatch(text, new RegExp(privateDetail));
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('application').hidden, true); assert.equal(h.state.user, null);
});

test('URL的ok只作为失败提示线索，不能跳过me认证或创造登录身份', async () => {
  const h = harness(); await h.auth({}, '?dingtalk=ok');
  const pending = h.load(); await h.reply('/api/me', { error: privateDetail }, 401); await pending;
  assert.equal(h.state.user, null); assert.match(h.element('login-error').textContent, /L01/);
  assert.ok(h.calls.some(call => call.url === '/api/me'));
});

test('正常匿名初访me401保持安静，清空私有数据且不显示重试业务入口', async () => {
  const h = harness(), pending = h.load(); await h.reply('/api/me', { error: '请先登录' }, 401);
  assert.equal(await pending, false); assert.equal(h.element('login-error').textContent, '');
  assert.equal(h.element('login-load-retry').hidden, true); assert.equal(h.element('login-screen').hidden, false);
  assert.equal(h.state.user, null); assert.equal(h.state.snapshot, null); assert.equal(h.state.production, null);
});

for (const result of ['failed', 'disabled']) test('匿名me401不擦除已有OAuth失败回调提示：' + result, async () => {
  const h = harness({ browser: true }); await h.auth({}, '?dingtalk=' + result);
  const message = h.element('login-error').textContent; assert.match(message, /钉钉/);
  const pending = h.load(); await h.reply('/api/me', { error: '请先登录' }, 401); await pending;
  assert.equal(h.element('login-error').textContent, message); assert.equal(h.element('login-screen').hidden, false);
  assert.equal(h.element('login-load-retry').hidden, true);
});

test('首次me500即使尚无user也显示L01+HTTP与重试，不回显任意响应内容', async () => {
  const h = harness(), pending = h.load(); await h.reply('/api/me', { error: privateDetail }, 500); await h.reply('/api/me', { error: privateDetail }, 500);
  assert.equal(await pending, false); assert.match(h.element('login-error').textContent, /L01/); assert.match(h.element('login-error').textContent, /500/);
  assert.doesNotMatch(h.element('login-error').textContent, new RegExp(privateDetail));
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('login-load-retry').hidden, false);
});

test('无AbortController的首次me挂起仍在20秒后给出可见L01超时和重试', async () => {
  const h = harness({ abortController: false }), pending = h.load(); await h.timeout();
  assert.equal(await pending, false); assert.match(h.element('login-error').textContent, /连接超时/); assert.match(h.element('login-error').textContent, /L01/);
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('login-load-retry').hidden, false);
});

for (const [url, diagnostic] of [['/api/dashboard','L02'],['/api/production','L03']]) test(url+'失败仅影响对应资料，可刷新恢复',async()=>{
 const h=harness(), pending=h.load();await h.reply('/api/me',me('synthetic'));
 await h.reply(url,{error:privateDetail},500);
 const other=url==='/api/dashboard'?'production':'dashboard';
 await h.reply('/api/'+other,other==='production'?production('ok'):snapshot('ok'));
 assert.equal(await pending,false);assert.equal(h.element('application').hidden,false);
 assert.equal(h.element('login-screen').hidden,true);assert.equal(h.element('login-load-retry').hidden,true);
 assert.match(h.element('global-error').textContent,new RegExp(diagnostic));assert.doesNotMatch(h.element('global-error').textContent,new RegExp(privateDetail));
 const before=h.calls.length, retry=h.load();assert.equal(await h.finish(retry),true);
 assert.deepEqual(h.calls.slice(before).map(x=>x.url),['/api/me','/api/dashboard','/api/production']);assert.deepEqual(h.authorizations,[]);
 assert.equal(h.element('global-error').hidden,true);
});

for(const open of [false,true])test('渲染异常保留本人工作区、隐藏该区旧数据，显示L04：'+open,async()=>{
 const h=harness({open});h.setRenderError(new Error(privateDetail));const pending=h.load();
 assert.equal(await h.finish(pending,open?'existing':'new'),false);
 assert.equal(h.element('application').hidden,false);assert.equal(h.element('login-screen').hidden,true);
 assert.equal(h.state.snapshot,null);assert.match(h.element('global-error').textContent,/L04/);assert.doesNotMatch(h.element('global-error').textContent,new RegExp(privateDetail));
});

test('同一会话手动刷新台账失败保留旧台账，生产成功可更新',async()=>{
 const h=harness({open:true}),old=h.state.snapshot,pending=h.load();
 await h.reply('/api/me',me('existing'));await h.reply('/api/dashboard',{error:privateDetail},500);
 await h.reply('/api/production',production('fresh'));assert.equal(await pending,false);
 assert.equal(h.state.snapshot,old);assert.equal(h.state.production.marker,'fresh');assert.equal(h.element('application').hidden,false);
});

test('旧加载轮次失败不能覆盖后发成功账号的提示、身份或业务页', async () => {
  const h = harness(), old = h.load({ loginIntent: 'oauth' }), oldRequest = h.pending('/api/me');
  const latest = h.load(); const currentRequest = h.calls.filter(call => call.url === '/api/me')[1];
  currentRequest.settled = true; currentRequest.resolve(response(me('new-user'))); await flush();
  await h.reply('/api/dashboard', snapshot('new-user')); await h.reply('/api/production', production('new-user')); await latest;
  oldRequest.settled = true; oldRequest.resolve(response({ error: privateDetail }, 500)); await old;
  assert.equal(h.state.user.username, 'new-user'); assert.equal(h.state.snapshot.marker, 'new-user');
  assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-screen').hidden, true);
  assert.equal(h.element('login-error').textContent, ''); assert.equal(h.element('global-error').textContent, '');
});

for (const duringJson of [false, true]) test('旧匿名me401在新密码加载进行中迟到，csrf同为null也不能清空新轮：解析中=' + duringJson, async () => {
  const h = harness(), old = h.load(), oldRequest = h.pending('/api/me'), body = deferred();
  if (duringJson) {
    oldRequest.settled = true;
    oldRequest.resolve({ ok: false, status: 401, json: () => body.promise }); await flush();
  }
  const latest = h.load({ loginIntent: 'password' }), latestRequest = h.calls.filter(call => call.url === '/api/me')[1], latestEpoch = h.state.dataEpoch;
  assert.equal(h.state.csrf, null); assert.equal(h.state.user, null);
  assert.equal(latestRequest.options.requestCurrent, undefined, '本轮校验闭包不得作为自定义字段传入fetch');
  if (duringJson) body.resolve({ error: privateDetail });
  else { oldRequest.settled = true; oldRequest.resolve(response({ error: privateDetail }, 401)); }
  assert.equal(await old, false);
  assert.equal(h.state.dataEpoch, latestEpoch, '旧401不得触发真实showLogin并使新轮失效');
  assert.equal(h.element('login-error').textContent, '');
  latestRequest.settled = true; latestRequest.resolve(response(me('new-user'))); await flush();
  await h.reply('/api/dashboard', snapshot('new-user')); await h.reply('/api/production', production('new-user'));
  assert.equal(await latest, true); assert.equal(h.state.user.username, 'new-user');
  assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-error').textContent, '');
});

test('原生识别已经成功但业务载入失败时保持资料错误，不改写成原生识别失败', async () => {
  const h = harness(); await h.auth(); const pending = h.context.workbenchLogin();
  await h.reply('/api/auth/dingtalk/workbench/start', { corpId: 'synthetic-corp', nonce: 'synthetic-nonce' });
  await h.reply('/api/auth/dingtalk/workbench/login', { binding_pending: false });
  await h.reply('/api/auth/dingtalk', { enabled: true, binding_pending: false, login_url: '/auth/dingtalk/start' });
  await h.reply('/api/me', me('synthetic')); await h.reply('/api/dashboard', { error: privateDetail }, 500);
  await h.reply('/api/production',production('synthetic')); await pending;
  assert.equal(h.element('application').hidden,false);assert.equal(h.element('login-screen').hidden,true);
  assert.match(h.element('global-error').textContent,/L02/);assert.equal(h.state.user.username,'synthetic');
});

test('首次原生绑定仍保留实际确认表单，重置不提前读取业务或自动绑定', async () => {
  const h = harness(); await h.auth(); const pending = h.context.workbenchLogin();
  await h.reply('/api/auth/dingtalk/workbench/start', { corpId: 'synthetic-corp', nonce: 'synthetic-nonce' });
  await h.reply('/api/auth/dingtalk/workbench/login', { binding_pending: true });
  await h.reply('/api/auth/dingtalk', { enabled: true, binding_pending: true, login_url: '/auth/dingtalk/start' }); await pending;
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('dingtalk-binding').hidden, false);
  assert.equal(h.element('dingtalk-bind-confirm').checked, false); assert.equal(h.element('login-load-retry').hidden, true);
  assert.equal(h.state.user, null); assert.equal(h.calls.some(call => call.url === '/api/me' || call.url === '/api/login'), false);
});

test('OAuth首次绑定交接仍停在本人勾选表单，未因新增load重试绕过确认', async () => {
  const h = harness(); await h.auth({ oauth_handoff: 'binding', binding_pending: true });
  assert.equal(await h.context.workbenchLogin(), true);
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('dingtalk-binding').hidden, false);
  assert.equal(h.element('dingtalk-bind-confirm').checked, false); assert.equal(h.element('login-error').textContent, '');
  assert.equal(h.element('login-load-retry').hidden, true); assert.deepEqual(h.calls.map(call => call.url), ['/api/auth/dingtalk']);
});

test('真实showLogin复位重试与本轮加载提示，清除私有结果并保留原登录表单', () => {
  const h = harness({ open: true }); h.state.loginLoadIntent = 'oauth'; h.element('login-load-retry').hidden = false;
  h.element('login-error').textContent = privateDetail;
  const reset = h.context.showLogin();
  assert.ok(reset && Number.isInteger(reset.sequence) && Number.isInteger(reset.epoch));
  assert.equal(h.state.user, null); assert.equal(h.state.csrf, null); assert.equal(h.state.snapshot, null); assert.equal(h.state.production, null);
  assert.equal(h.state.loginLoadIntent, null); assert.equal(h.element('login-load-retry').hidden, true);
  assert.equal(h.element('login-error').textContent, '', '退出或重置不能保留上一个账号的任意错误文本');
  assert.equal(h.element('login-screen').hidden, false); assert.equal(h.element('application').hidden, true);
});

for (const duringJson of [false, true]) {
  test('普通浏览器真实boot在钉钉状态挂起后仍验证me，并保留URL返回失败提示：解析中=' + duringJson, async () => {
    const h = harness({ abortController: false, browser: true, search: '?dingtalk=ok' }), boot = h.boot(), statusRequest = h.pending('/api/auth/dingtalk'), body = deferred();
    if (duringJson) { statusRequest.settled = true; statusRequest.resolve({ ok: true, json: () => body.promise }); await flush(); }
    await h.timeout(15000); await h.reply('/api/me', { error: privateDetail }, 401); await boot;
    assert.match(h.element('login-error').textContent, /L01/); assert.match(h.element('login-error').textContent, /401/);
    assert.equal(h.state.user, null); assert.equal(h.element('login-screen').hidden, false);
    assert.deepEqual(h.calls.map(call => call.url), ['/api/auth/dingtalk', '/api/me']);
    if (duringJson) body.resolve({ enabled: true, oauth_handoff: 'session' });
    else { statusRequest.settled = true; statusRequest.resolve(response({ enabled: true, oauth_handoff: 'session' })); }
    await flush(); assert.equal(h.authInfo().enabled, false, '超时后的晚状态不能写回已降级信息');
  });

  test('钉钉状态挂起降级后仍可进入有效会话，晚状态不改变已显示业务页：解析中=' + duringJson, async () => {
    const h = harness({ abortController: false, browser: true, search: '?dingtalk=ok' }), boot = h.boot(), statusRequest = h.pending('/api/auth/dingtalk'), body = deferred();
    if (duringJson) { statusRequest.settled = true; statusRequest.resolve({ ok: true, json: () => body.promise }); await flush(); }
    await h.timeout(15000); await h.finish(boot);
    assert.equal(h.state.user.username, 'synthetic'); assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-screen').hidden, true);
    if (duringJson) body.resolve({ enabled: true, binding_pending: true, oauth_handoff: 'binding' });
    else { statusRequest.settled = true; statusRequest.resolve(response({ enabled: true, binding_pending: true, oauth_handoff: 'binding' })); }
    await flush();
    assert.equal(h.authInfo().enabled, false); assert.equal(h.element('application').hidden, false); assert.equal(h.element('login-screen').hidden, true);
    assert.equal(h.element('dingtalk-login').disabled, true); assert.equal(h.element('dingtalk-binding').hidden, true);
  });
}

test('从已打开的旧账号刷新进入新人时，认证回包立即清空旧业务及权限，然后分区显示',async()=>{
 const h=harness({open:true}), task=h.load();await h.reply('/api/me',me('new-account'));
 assert.equal(h.state.user.username,'new-account');assert.equal(h.state.snapshot,null);assert.equal(h.state.production,null);
 assert.equal(h.element('application').hidden,false);assert.equal(h.element('user-management').hidden,true);
 await h.reply('/api/production',production('new-account'));
 assert.equal(h.state.snapshot,null);assert.equal(h.state.production.marker,'new-account');assert.equal(h.renders.length,0);
 await h.reply('/api/dashboard',snapshot('new-account'));assert.equal(await task,true);assert.equal(h.renders[0].snapshot.marker,'new-account');
});

test('已打开业务页的身份明确遭到403拒绝时，原账号私有数据立即清空',async()=>{
 const h=harness({open:true}),task=h.load();await h.reply('/api/me',{error:privateDetail},403);
 assert.equal(await task,false);assert.equal(h.state.user,null);assert.equal(h.state.snapshot,null);assert.equal(h.state.production,null);
 assert.equal(h.element('application').hidden,true);assert.equal(h.element('login-screen').hidden,false);
 assert.match(h.element('login-error').textContent,/无权访问/);assert.doesNotMatch(h.element('login-error').textContent,new RegExp(privateDetail));
});

const summary=(mine=2)=>({open_total:9,production_open:6,after_sales_open:3,mine_open:mine});
test('摘要随经验证的本人身份回包显示；切页隐藏，完整台账到达即移除，不等待生产进度',async()=>{
 const h=harness(),load=h.load();
 assert.equal(h.calls[0].requestUrl,'/api/me?summary=1');
 await h.reply('/api/me',{...me('owner'),summary:summary()});
 assert.equal(h.element('login-summary').hidden,false);
 assert.deepEqual(['summary-total','summary-production','summary-sales','summary-mine'].map(id=>h.element(id).textContent),['9','6','3','2']);
 h.state.page='after-sales';h.context.updateSectionVisibility();assert.equal(h.element('login-summary').hidden,true);assert.equal(h.element('summary-total').textContent,'');
 h.state.page='overview';h.context.updateSectionVisibility();assert.equal(h.element('summary-mine').textContent,'2');
 await h.reply('/api/dashboard',snapshot('owner'));assert.equal(h.element('login-summary').hidden,true);assert.equal(h.state.loginSummary,null);
 assert.equal(h.state.production,null);await h.reply('/api/production',production('owner'));assert.equal(await load,true);
});

test('已确认的零值如实显示，未关联跟进人不显示为零；台账失败保留摘要，退出立即清除',async()=>{
 const h=harness(),load=h.load();
 await h.reply('/api/me',{...me('unassigned'),summary:{open_total:0,production_open:0,after_sales_open:0,mine_open:null}});
 assert.equal(h.element('summary-total').textContent,'0');assert.equal(h.element('summary-unassigned').hidden,false);
 assert.equal(h.element('summary-mine').textContent,'—');
 await h.reply('/api/dashboard',{error:privateDetail},503);await h.reply('/api/production',production('unassigned'));assert.equal(await load,false);
 assert.equal(h.element('login-summary').hidden,false);h.context.showLogin();
 assert.equal(h.element('login-summary').hidden,true);assert.equal(h.element('summary-total').textContent,'');assert.equal(h.state.loginSummary,null);
});

for(const missing of [undefined,{open_total:2}, {...summary(),production_open:-1}])test('缺省或无效摘要不中断认证，不以零值代填：'+JSON.stringify(missing),async()=>{
 const h=harness(),load=h.load();await h.reply('/api/me',{...me('reader'),summary:missing});
 assert.equal(h.state.user.username,'reader');assert.equal(h.element('application').hidden,false);assert.equal(h.element('login-summary').hidden,true);
 await h.reply('/api/dashboard',snapshot('reader'));await h.reply('/api/production',production('reader'));assert.equal(await load,true);
});

test('摘要请求单独不可用时仅回退一次纯身份查询，仍可进入；纯身份探测不带摘要',async()=>{
 const h=harness(),load=h.load();await h.reply('/api/me',{error:privateDetail},503);
 assert.deepEqual(h.calls.map(x=>x.requestUrl),['/api/me?summary=1','/api/me']);
 assert.equal(h.state.user,null);assert.equal(h.calls.some(x=>x.url==='/api/dashboard'),false);
 await h.reply('/api/me',me('no-summary'));assert.equal(h.state.user.username,'no-summary');assert.equal(h.element('login-summary').hidden,true);
 await h.reply('/api/dashboard',snapshot('no-summary'));await h.reply('/api/production',production('no-summary'));assert.equal(await load,true);
});

test('身份401禁止摘要回退或业务访问；换账号后清掉上一人未完成台账的摘要',async()=>{
 const h=harness(),denied=h.load();await h.reply('/api/me',{error:privateDetail},401);assert.equal(await denied,false);
 assert.deepEqual(h.calls.map(x=>x.requestUrl),['/api/me?summary=1']);assert.equal(h.element('login-summary').hidden,true);
 const a=h.load();await h.reply('/api/me',{...me('first'),summary:summary(0)});assert.equal(h.element('summary-mine').textContent,'0');
 const oldDashboard=h.pending('/api/dashboard'),oldProduction=h.pending('/api/production');
 const b=h.load();await h.reply('/api/me',me('second'));assert.equal(h.element('summary-total').textContent,'');assert.equal(h.element('login-summary').hidden,true);
 for(const old of [oldDashboard,oldProduction]){old.settled=true;old.resolve(response({error:privateDetail},401));}
 await h.reply('/api/dashboard',snapshot('second'));await h.reply('/api/production',production('second'));
 assert.equal(await a,false);assert.equal(await b,true);assert.equal(h.state.user.username,'second');
});
