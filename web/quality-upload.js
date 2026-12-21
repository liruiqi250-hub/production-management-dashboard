'use strict';

const form = document.getElementById('quality-upload-form');
const fileInput = document.getElementById('quality-upload-file');
const status = document.getElementById('quality-upload-status');
const submit = document.getElementById('quality-upload-submit');
const result = document.getElementById('quality-upload-result');
const kindSelect = document.getElementById('quality-result-kind');
const previewButton = document.getElementById('quality-preview-button');
const xlsxButton = document.getElementById('quality-xlsx-button');
const pdfDownload = document.getElementById('quality-pdf-download');
const printButton = document.getElementById('quality-print-button');
const printOptions = document.getElementById('quality-print-options');
const printLink = document.getElementById('quality-print-link');
const printMode = document.getElementById('quality-print-mode');
const printRange = document.getElementById('quality-print-range');
const printRangeLabel = document.getElementById('quality-print-range-label');
const printStatus = document.getElementById('quality-print-status');
const previewContainer = document.getElementById('quality-pdf-preview');
const preview = document.createElement('img');
preview.className = 'document-page-image';
preview.decoding = 'async';
preview.hidden = true;
const pager = document.getElementById('quality-preview-pages');
const previous = document.getElementById('quality-preview-previous');
const next = document.getElementById('quality-preview-next');
const pageNumber = document.getElementById('quality-preview-number');
const fullSize = document.getElementById('quality-preview-large');
const resultStatus = document.getElementById('quality-result-status');
const warnings = document.getElementById('quality-upload-warnings');
const titles = {labels: '产品标签', fitter: '钳工质检表', product: '产品质检表'};
let current = null;
let view = null;

async function checkResponse(response, fallback) {
  if (response.ok) return;
  const message = await response.json().catch(() => null);
  const error = new Error(message?.error || (response.status === 413 ? '上传文件不能超过 100 MB。' : fallback));
  error.status = response.status;
  throw error;
}

function showStatus(target, message, failed = false) {
  target.className = failed ? 'error' : 'muted';
  target.textContent = message;
}

function clearResult() {
  if (current) for (const url of current.urls) URL.revokeObjectURL(url);
  current = null;
  view = null;
  result.hidden = true;
  preview.hidden = true;
  preview.removeAttribute('src');
  pdfDownload.removeAttribute('href');
  printLink.removeAttribute('href');
}

const pause = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

function getFile(job, file, format) {
  const key = file.kind + ':' + format;
  if (!job.requests.has(key)) {
    const request = (async () => {
      const deadline = Date.now() + 110000;
      let response;
      do {
        response = await fetch('/api/tools/quality-file', {
          method: 'POST',
          credentials: 'omit',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({token: job.token, kind: file.kind, format}),
          signal: AbortSignal.timeout(Math.max(1, deadline - Date.now())),
        });
        if (response.status !== 429 || Date.now() + 2000 >= deadline) break;
        await response.body?.cancel();
        if (current !== job) return null;
        if (kindSelect.value === file.kind) showStatus(resultStatus, '其他同事正在准备预览，正在等待…');
        await pause(2000);
      } while (current === job);
      if (current !== job) return null;
      await checkResponse(response, '暂时无法取得文件，请稍后重试。');
      const blob = await response.blob();
      if (current !== job) return null;
      const url = URL.createObjectURL(blob);
      job.urls.add(url);
      return {url, pages: Number(response.headers.get('X-Quality-Pages'))};
    })().catch(error => {
      job.requests.delete(key);
      throw error;
    });
    job.requests.set(key, request);
  }
  return job.requests.get(key);
}

function updatePrintLink() {
  if (!view) return;
  printRangeLabel.hidden = printMode.value !== 'range';
  printLink.hidden = true;
  const requested = {all: '1-' + view.pages, current: String(view.page), range: printRange.value}[printMode.value];
  try {
    const selected = parseDocumentPrintPages(requested, view.pages);
    if (selected.count > 80) throw new Error('每次最多打印 80 页，请选择一个页码范围。');
    printLink.href = '/tools/quality-print/' + view.token + '/' + view.kind + '?pages=' + encodeURIComponent(selected.canonical);
    printLink.hidden = false;
    showStatus(printStatus, '已选 ' + selected.count + ' 页。打开打印页面后可选择打印机和份数。');
  } catch (error) {
    showStatus(printStatus, error.message, true);
  }
}

function showPage() {
  if (!view) return;
  const url = '/api/tools/quality-preview/' + view.token + '/' + view.kind + '/' + view.page + '.png';
  pageNumber.textContent = '第 ' + view.page + ' / ' + view.pages + ' 页';
  previous.disabled = view.page === 1;
  next.disabled = view.page === view.pages;
  preview.alt = titles[view.kind] + ' · 第 ' + view.page + ' 页';
  preview.src = url;
  if (!preview.isConnected) previewContainer.append(preview);
  fullSize.href = url;
  updatePrintLink();
}

previous.addEventListener('click', () => { if (view && view.page > 1) { view.page--; showPage(); } });
next.addEventListener('click', () => { if (view && view.page < view.pages) { view.page++; showPage(); } });
printMode.addEventListener('change', updatePrintLink);
printRange.addEventListener('input', updatePrintLink);
printButton.addEventListener('click', () => {
  printOptions.hidden = !printOptions.hidden;
  printButton.setAttribute('aria-expanded', String(!printOptions.hidden));
});
preview.addEventListener('error', () => {
  if (view) showStatus(resultStatus, '此页暂时无法载入。可以重试预览或下载 PDF。', true);
});

async function showPreview() {
  const job = current;
  if (!job) return;
  const file = job.files.find(item => item.kind === kindSelect.value);
  if (!file) return;
  const selected = () => current === job && kindSelect.value === file.kind;
  previewButton.disabled = true;
  showStatus(resultStatus, '正在准备打印预览，首次转换可能需要约半分钟，Excel 可先下载。');
  try {
    const document = await getFile(job, file, 'pdf');
    if (!document || !selected()) return;
    if (!Number.isInteger(document.pages) || document.pages < 1) throw new Error('未能读取 PDF 页数，请重新生成。');
    view = {token: job.token, kind: file.kind, page: 1, pages: document.pages};
    printMode.value = view.pages > 80 ? 'current' : 'all';
    preview.hidden = false;
    pager.hidden = false;
    pdfDownload.href = document.url;
    pdfDownload.download = file.name.replace(/\.xlsx$/i, '.pdf');
    pdfDownload.hidden = false;
    printButton.hidden = false;
    showStatus(resultStatus, '');
    showPage();
  } catch (error) {
    if (selected()) showStatus(resultStatus, error.message, true);
  } finally {
    if (selected()) previewButton.disabled = false;
  }
}

function showSelection() {
  view = null;
  preview.hidden = true;
  preview.removeAttribute('src');
  pdfDownload.hidden = true;
  pager.hidden = true;
  printButton.hidden = true;
  printOptions.hidden = true;
  printButton.setAttribute('aria-expanded', 'false');
  printRange.value = '';
  previewButton.disabled = false;
  xlsxButton.disabled = false;
  showStatus(resultStatus, '');
  void showPreview();
}

kindSelect.addEventListener('change', showSelection);
previewButton.addEventListener('click', showPreview);
xlsxButton.addEventListener('click', async () => {
  const job = current;
  const file = job?.files.find(item => item.kind === kindSelect.value);
  if (!file) return;
  const selected = () => current === job && kindSelect.value === file.kind;
  xlsxButton.disabled = true;
  try {
    const documentFile = await getFile(job, file, 'xlsx');
    if (!documentFile) return;
    const link = document.createElement('a');
    link.href = documentFile.url;
    link.download = file.name;
    result.append(link);
    link.click();
    link.remove();
  } catch (error) {
    if (selected()) showStatus(resultStatus, error.message, true);
  } finally {
    if (selected()) xlsxButton.disabled = false;
  }
});

form.addEventListener('change', () => {
  clearResult();
  showStatus(status, '');
});

async function uploadOrder(file, kinds) {
  const base = '/api/tools/quality-upload';
  const postJson = async (path, values) => {
    const response = await fetch(base + path, {
      method: 'POST',
      credentials: 'omit',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(values),
      signal: AbortSignal.timeout(90000),
    });
    await checkResponse(response, '未能生成资料，请稍后重试。');
    return response.json();
  };
  if (location.protocol === 'http:' || file.size <= 1_000_000) {
    const response = await fetch(base, {
      method: 'POST',
      credentials: 'omit',
      body: file,
      headers: {
        'Content-Type': 'application/octet-stream',
        'X-Order-Filename': encodeURIComponent(file.name),
        'X-Quality-Kinds': kinds.join(','),
      },
      signal: AbortSignal.timeout(90000),
    });
    await checkResponse(response, '未能生成资料，请稍后重试。');
    return response.json();
  }

  const {token, chunkSize} = await postJson('/start', {filename: file.name, kinds, size: file.size});
  for (let offset = 0; offset < file.size; offset += chunkSize) {
    const end = Math.min(offset + chunkSize, file.size);
    const send = () => fetch(base + '/chunk', {
      method: 'POST',
      credentials: 'omit',
      headers: {
        'Content-Type': 'application/octet-stream',
        'X-Upload-Token': token,
        'X-Upload-Offset': String(offset),
      },
      body: file.slice(offset, end),
      signal: AbortSignal.timeout(85000),
    });
    let received;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const response = await send();
        await checkResponse(response, '上传暂时中断，正在确认接收进度。');
        ({received} = await response.json());
        break;
      } catch (error) {
        // A lost response can follow a successful upload. Check before resending bytes.
        try { ({received} = await postJson('/status', {token})); } catch {}
        if (received === end) break;
        if (attempt === 2) throw error;
        showStatus(status, '连接中断，正在恢复上传 · ' + Math.floor(offset / file.size * 100) + '%');
        await pause(1000);
      }
    }
    if (received !== end) throw new Error('上传进度未能确认，请重新上传。');
    showStatus(status, '正在上传生产单 · ' + Math.floor(end / file.size * 100) + '%');
  }
  showStatus(status, '已上传，正在生成资料…');
  const deadline = Date.now() + 180000;
  while (true) {
    try {
      return await postJson('/finish', {token});
    } catch (error) {
      // Finish is idempotent, so reconnecting retrieves the same generated files.
      if (Date.now() + 2000 >= deadline) throw error;
      if (error.status && ![408, 429, 502, 503, 504, 524].includes(error.status)) throw error;
      showStatus(status, '已上传，正在确认生成结果，请稍候…');
      await pause(2000);
    }
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  clearResult();
  const file = fileInput.files[0];
  const choices = [...form.querySelectorAll('input[name="kind"]')];
  const kinds = choices.filter(input => input.checked).map(input => input.value);
  if (!file || !/\.xlsx$/i.test(file.name)) return showStatus(status, '请选择 .xlsx 格式的生产单。', true);
  if (file.size < 1 || file.size > 100_000_000) return showStatus(status, '请选择不超过 100 MB 的非空文件。', true);
  if (!kinds.length) return showStatus(status, '请至少选择一项资料。', true);

  const controls = [submit, fileInput, ...choices];
  controls.forEach(input => { input.disabled = true; });
  showStatus(status, '正在上传生产单并生成资料…');
  try {
    let upload = file;
    if (file.size > 1_000_000) {
      showStatus(status, '正在整理生产单中的表格内容…');
      const compact = compactQualityWorkbook(await file.arrayBuffer());
      if (compact && compact.byteLength < file.size) {
        upload = new File([compact], file.name, {type: file.type});
        const saved = Math.floor((1 - upload.size / file.size) * 100);
        showStatus(status, '正在上传生产单表格 · 传输量减少 ' + saved + '%');
      }
    }
    const data = await uploadOrder(upload, kinds);
    current = {...data, requests: new Map(), urls: new Set()};
    kindSelect.replaceChildren(...data.files.map(item => new Option(titles[item.kind], item.kind)));
    warnings.querySelector('ul').replaceChildren(...data.warnings.map(message => {
      const item = document.createElement('li');
      item.textContent = message;
      return item;
    }));
    warnings.hidden = !data.warnings.length;
    warnings.open = false;
    result.hidden = false;
    showStatus(status, '已生成 ' + data.files.length + ' 种资料。');
    document.getElementById('quality-result-heading').focus();
    showSelection();
  } catch (error) {
    showStatus(status, error.name === 'TimeoutError' ? '上传或生成超时，请检查网络后重试。' : error.message, true);
  } finally {
    controls.forEach(input => { input.disabled = false; });
  }
});
