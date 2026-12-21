'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'quality-upload.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.handlers = new Map();
    this.attributes = new Map();
    this.hidden = true;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
    this.isConnected = false;
  }

  addEventListener(name, callback) {
    const callbacks = this.handlers.get(name) ?? [];
    callbacks.push(callback);
    this.handlers.set(name, callbacks);
  }

  async trigger(name) {
    const event = { preventDefault() {} };
    await Promise.all((this.handlers.get(name) ?? []).map(callback => callback(event)));
  }

  append(...children) {
    for (const child of children) child.isConnected = true;
    this.children.push(...children);
  }

  replaceChildren(...children) {
    this.children = [];
    this.append(...children);
    if (this.tag === 'select') this.value = children[0]?.value ?? '';
  }

  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { this.attributes.delete(name); delete this[name]; }
  querySelector() { return this.list ??= new Element('ul'); }
  querySelectorAll() { return this.choices ?? []; }
  focus() { this.focused = true; }
  click() {}
  remove() { this.isConnected = false; }
}

function harness() {
  const elements = new Map();
  const created = [];
  const requests = [];
  const timers = new Map();
  const objectUrls = [];
  const revoked = [];
  let clock = 0;
  let timerSequence = 0;
  const element = id => {
    if (!elements.has(id)) elements.set(id, new Element(id === 'quality-result-kind' ? 'select' : 'div'));
    return elements.get(id);
  };
  const document = {
    getElementById: element,
    createElement(tag) { const node = new Element(tag); created.push(node); return node; },
  };
  const context = vm.createContext({
    document, Uint8Array, ArrayBuffer, encodeURIComponent,
    location: { protocol: 'https:' },
    Date: class extends Date { static now() { return clock; } },
    AbortSignal: { timeout: () => new AbortController().signal },
    Option: class extends Element {
      constructor(text, value) { super('option'); this.textContent = text; this.value = value; }
    },
    URL: {
      createObjectURL(blob) { const url = 'blob:quality-' + (objectUrls.length + 1); objectUrls.push({ url, blob }); return url; },
      revokeObjectURL(url) { revoked.push(url); },
    },
    setTimeout(callback, delay) {
      const id = ++timerSequence;
      timers.set(id, { callback, delay });
      return id;
    },
    compactQualityWorkbook: () => null,
    parseDocumentPrintPages: value => ({ count: 1, canonical: value }),
    fetch(url, options) {
      let resolve, reject;
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      const request = { url, options, resolve, reject, responded: false, canceled: false };
      requests.push(request);
      return promise;
    },
  });
  vm.runInContext(source, context);
  const choices = ['labels', 'fitter', 'product'].map(value => Object.assign(new Element('input'), {
    value, checked: value === 'labels',
  }));
  element('quality-upload-form').choices = choices;

  function reply(request, status, data = {}) {
    assert.equal(request.responded, false, '同一个请求只能响应一次');
    request.responded = true;
    request.resolve({
      status,
      ok: status >= 200 && status < 300,
      json: async () => data,
      blob: async () => ({ syntheticPdf: true }),
      headers: { get: name => name.toLowerCase() === 'x-quality-pages' ? '2' : null },
      body: { cancel: async () => { request.canceled = true; } },
    });
  }

  return {
    requests, timers, objectUrls, revoked, choices, element,
    preview: created.find(node => node.tag === 'img'),
    view: () => vm.runInContext('view', context),
    async next(suffix) {
      for (let attempt = 0; attempt < 8; attempt += 1) {
        const request = requests.find(item => !item.claimed);
        if (request) {
          request.claimed = true;
          assert.ok(request.url.endsWith(suffix), `期望 ${suffix}，实际 ${request.url}`);
          return request;
        }
        await flush();
      }
      assert.fail('没有发出预期的请求 ' + suffix);
    },
    reply,
    async tick(expectedDelay) {
      assert.equal(timers.size, 1, '只应等待本次恢复计时器');
      const [id, timer] = timers.entries().next().value;
      assert.equal(timer.delay, expectedDelay);
      timers.delete(id);
      clock += timer.delay;
      timer.callback();
      await flush();
    },
    start(size = 500, name = '合成生产单.xlsx') {
      element('quality-upload-file').files = [{
        size, name, type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        arrayBuffer: async () => new ArrayBuffer(0),
        slice: (start, end) => ({ start, end, size: end - start }),
      }];
      return element('quality-upload-form').trigger('submit');
    },
    clear: () => element('quality-upload-form').trigger('change'),
  };
}

const generated = token => ({
  token,
  files: [{ kind: 'labels', name: '合成生产单_标签.xlsx' }],
  warnings: [],
});
const uploadSize = 1_000_001;

async function startChunkUpload(harness) {
  const submission = harness.start(uploadSize);
  const request = await harness.next('/start');
  assert.equal(JSON.parse(request.options.body).size, uploadSize);
  harness.reply(request, 200, { token: 'upload-one', chunkSize: uploadSize });
  return { submission, chunk: await harness.next('/chunk') };
}

async function finishPreview(harness, submission, token) {
  const pdf = await harness.next('/quality-file');
  assert.deepEqual(JSON.parse(pdf.options.body), { token, kind: 'labels', format: 'pdf' });
  harness.reply(pdf, 200);
  await submission;
  await flush();
  assert.equal(harness.view().token, token);
  assert.equal(harness.preview.hidden, false);
}

test('分段响应丢失而后台确认已收齐时，直接完成生成，不重发已接收字节', { timeout: 3000 }, async () => {
  const h = harness();
  const { submission, chunk } = await startChunkUpload(h);
  chunk.reject(new TypeError('synthetic connection lost after receipt'));
  const status = await h.next('/status');
  assert.deepEqual(JSON.parse(status.options.body), { token: 'upload-one' });
  h.reply(status, 200, { received: uploadSize });
  const finish = await h.next('/finish');
  h.reply(finish, 200, generated('result-one'));
  await finishPreview(h, submission, 'result-one');
  assert.equal(h.requests.filter(request => request.url.endsWith('/chunk')).length, 1);
  assert.equal(h.timers.size, 0);
  assert.equal(h.element('quality-upload-submit').disabled, false);
});

test('后台确认分段尚未接收后，等待再重发同一段，不重新开始上传', { timeout: 3000 }, async () => {
  const h = harness();
  const { submission, chunk } = await startChunkUpload(h);
  chunk.reject(new TypeError('synthetic network failure'));
  h.reply(await h.next('/status'), 200, { received: 0 });
  await flush();
  await h.tick(1000);
  const retry = await h.next('/chunk');
  assert.equal(retry.options.headers['X-Upload-Offset'], chunk.options.headers['X-Upload-Offset']);
  assert.equal(retry.options.headers['X-Upload-Token'], chunk.options.headers['X-Upload-Token']);
  assert.equal(retry.options.body.size, uploadSize);
  h.reply(retry, 200, { received: uploadSize });
  h.reply(await h.next('/finish'), 200, generated('result-one'));
  await finishPreview(h, submission, 'result-one');
  assert.equal(h.requests.filter(request => request.url.endsWith('/start')).length, 1);
});

test('finish 响应网络中断时用同一个 token 重试，成功后自动显示原批次预览', { timeout: 3000 }, async () => {
  const h = harness();
  const { submission, chunk } = await startChunkUpload(h);
  h.reply(chunk, 200, { received: uploadSize });
  const first = await h.next('/finish');
  first.reject(new TypeError('synthetic lost finish response'));
  await flush();
  await h.tick(2000);
  const retry = await h.next('/finish');
  assert.equal(retry.options.body, first.options.body);
  h.reply(retry, 200, generated('result-one'));
  await finishPreview(h, submission, 'result-one');
  assert.equal(h.requests.filter(request => request.url.endsWith('/start')).length, 1);
  assert.equal(h.requests.filter(request => request.url.endsWith('/chunk')).length, 1);
});

test('finish 的 400 内容错误立即反馈，不进入重试循环，表单恢复可操作', { timeout: 3000 }, async () => {
  const h = harness();
  const { submission, chunk } = await startChunkUpload(h);
  h.reply(chunk, 200, { received: uploadSize });
  h.reply(await h.next('/finish'), 400, { error: '没有可生成的产品。' });
  await submission;
  await flush();
  assert.equal(h.requests.filter(request => request.url.endsWith('/finish')).length, 1);
  assert.equal(h.timers.size, 0);
  assert.equal(h.element('quality-upload-status').textContent, '没有可生成的产品。');
  assert.equal(h.element('quality-upload-status').className, 'error');
  assert.equal(h.element('quality-upload-submit').disabled, false);
  assert.equal(h.element('quality-upload-file').disabled, false);
  assert.ok(h.choices.every(choice => !choice.disabled));
  assert.equal(h.element('quality-upload-result').hidden, true);
});

test('PDF 429 等待后恢复为 200，用户无需重选资料或重新生成', { timeout: 3000 }, async () => {
  const h = harness();
  const submission = h.start();
  h.reply(await h.next('/quality-upload'), 200, generated('result-one'));
  const busy = await h.next('/quality-file');
  h.reply(busy, 429, { error: '正在准备其他打印预览，请稍后再试。' });
  await submission;
  await flush();
  assert.equal(busy.canceled, true);
  assert.match(h.element('quality-result-status').textContent, /等待/);
  assert.equal(h.element('quality-upload-result').hidden, false);
  await h.tick(2000);
  const retry = await h.next('/quality-file');
  assert.equal(retry.options.body, busy.options.body);
  h.reply(retry, 200);
  await flush();
  assert.equal(h.requests.filter(request => request.url.endsWith('/quality-upload')).length, 1);
  assert.equal(h.view().token, 'result-one');
  assert.equal(h.view().pages, 2);
  assert.equal(h.preview.src, '/api/tools/quality-preview/result-one/labels/1.png');
  assert.equal(h.element('quality-preview-button').disabled, false);
  assert.equal(h.element('quality-pdf-download').hidden, false);
  assert.equal(h.element('quality-result-status').textContent, '');
});

test('切换新任务时取消旧任务的 429 等待，旧恢复计时器不会发请求或覆盖新预览', { timeout: 3000 }, async () => {
  const h = harness();
  const first = h.start();
  h.reply(await h.next('/quality-upload'), 200, generated('old-result'));
  h.reply(await h.next('/quality-file'), 429);
  await first;
  await flush();
  assert.equal(h.timers.size, 1);
  await h.clear();
  const second = h.start(500, '新的生产单.xlsx');
  h.reply(await h.next('/quality-upload'), 200, generated('new-result'));
  await finishPreview(h, second, 'new-result');
  const preview = h.preview.src;
  const requestCount = h.requests.length;
  await h.tick(2000);
  assert.equal(h.requests.length, requestCount);
  assert.equal(h.view().token, 'new-result');
  assert.equal(h.preview.src, preview);
  assert.equal(h.element('quality-result-status').textContent, '');
});

test('旧任务的 PDF 迟到成功不替换新任务预览和下载链接', { timeout: 3000 }, async () => {
  const h = harness();
  const first = h.start();
  h.reply(await h.next('/quality-upload'), 200, generated('old-result'));
  const delayed = await h.next('/quality-file');
  await first;
  await h.clear();
  const second = h.start(500, '新的生产单.xlsx');
  h.reply(await h.next('/quality-upload'), 200, generated('new-result'));
  await finishPreview(h, second, 'new-result');
  const download = h.element('quality-pdf-download').href;
  h.reply(delayed, 200);
  await flush();
  assert.equal(h.view().token, 'new-result');
  assert.equal(h.preview.src, '/api/tools/quality-preview/new-result/labels/1.png');
  assert.equal(h.element('quality-pdf-download').href, download);
  assert.equal(h.objectUrls.length, 1);
});
