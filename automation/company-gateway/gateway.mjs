import http from 'node:http';
import {readFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {promisify} from 'node:util';
import {gzip} from 'node:zlib';

const compress = promisify(gzip);

// 公司隧道只连此回环端口，业务数据仍由原看板鉴权并处理。
const company = 'https://kanban.oceanart.top';
// 源站按此标识校验网关身份，业务流量通过本机回环转发。
const upstream = 'https://kanban.1800813.xyz';
const config = JSON.parse(readFileSync(new URL('../../private/remote_access/production_V0.2.0.json', import.meta.url), 'utf8').replace(/^\uFEFF/, ''));
if (!config.enabled || config.public_origin !== upstream || !/^[A-Za-z0-9_-]{43,128}$/.test(config.gateway_secret)) throw new Error('原生产网关配置不匹配');

const staticPages = new Set(['/', '/index.html', '/after-sales', '/after-sales/', '/quality-labels', '/quality-labels/', '/tools/quality-labels', '/tools/quality-labels/', '/vendor/dingtalk-workbench.js', '/app.js', '/drafts.js', '/draft-forms.js', '/production.js', '/production-documents.js', '/document-print.js', '/document-print.css', '/styles.css', '/document-print-range.js', '/quality-upload-package.js', '/quality-upload.js', '/quality-upload.css']);
const methods = new Set(['GET', 'HEAD', 'POST', 'PATCH', 'DELETE']);
const hop = new Set(['connection','proxy-connection','keep-alive','te','trailer','transfer-encoding','upgrade','proxy-authenticate','proxy-authorization']);
// 业务请求采用显式请求头名单，所有转发头和网关身份均由本程序负责。
const allowed = new Set(['accept','accept-encoding','accept-language','authorization','cf-connecting-ip','content-length','content-type','cookie','if-none-match','range','user-agent','x-csrf-token','x-dashboard-view','x-order-filename','x-quality-kinds','x-upload-token','x-upload-offset']);
function respond(res, status, message, extra = {}) {
  res.writeHead(status, {'Cache-Control':'no-store', 'Content-Type':'text/plain; charset=utf-8', 'Referrer-Policy':'no-referrer', ...extra});
  res.end(message);
}

function contentCoding(header = '') {
  const weights = new Map();
  for (const entry of header.toLowerCase().split(',')) {
    const [name, ...parameters] = entry.trim().split(';').map(part => part.trim());
    if (!['gzip','identity','*'].includes(name)) continue;
    const weight = parameters.find(part => part.startsWith('q='));
    weights.set(name, !weight ? 1 : /^q=(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/.test(weight) ? Number(weight.slice(2)) : 0);
  }
  const gzipWeight = weights.get('gzip') ?? weights.get('*') ?? 0;
  const identityWeight = weights.get('identity');
  if (gzipWeight > 0 && (identityWeight === undefined || gzipWeight >= identityWeight)) return 'gzip';
  return (identityWeight ?? (weights.get('*') === 0 ? 0 : 1)) > 0 ? 'identity' : null;
}

function versionedAsset(req, url, source) {
  const type = (source.headers['content-type'] || '').split(';')[0];
  const version = /^DinoProduction\/(\d+\.\d+\.\d+)(?:\s|$)/.exec(source.headers.server || '')?.[1];
  const validQuery = version && (url.search === '?v=' + version || new RegExp('^\\?v=' + version.replace(/\./g, '\\.') + '-[0-9A-Za-z._-]{1,16}$').test(url.search) || (url.pathname === '/vendor/dingtalk-workbench.js' && url.search === '?v=0.3.32'));
  return (req.method === 'GET' || req.method === 'HEAD') && source.statusCode === 200 &&
    staticPages.has(url.pathname) && /\.(?:css|js)$/.test(url.pathname) &&
    ['text/css','text/javascript','application/javascript'].includes(type) &&
    validQuery && !req.headers.range &&
    !source.headers['set-cookie'] && !source.headers['content-encoding'] &&
    (!source.headers.vary || source.headers.vary.toLowerCase() === 'accept-encoding') &&
    Number(source.headers['content-length']) > 0 && Number(source.headers['content-length']) <= 2*1024*1024;
}

async function sendAsset(req, res, source, reply) {
  const coding = contentCoding(req.headers['accept-encoding']);
  if (!coding) { source.resume(); return respond(res,406,'没有可用的内容编码'); }
  const chunks = [];
  for await (const chunk of source) chunks.push(chunk);
  const raw = Buffer.concat(chunks);
  const body = coding === 'gzip' ? await compress(raw) : raw;
  if (coding === 'gzip') reply['content-encoding'] = coding;
  reply['vary'] = 'Accept-Encoding';
  reply['cache-control'] = 'public, max-age=31536000, immutable';
  reply.etag = '"' + createHash('sha256').update(body).digest('base64url') + '"';
  const validators = (req.headers['if-none-match'] || '').split(',').map(item => item.trim().replace(/^W\//,''));
  if (validators.includes('*') || validators.includes(reply.etag)) {
    delete reply['content-length'];
    res.writeHead(304,reply); res.end(); return;
  }
  reply['content-length'] = body.length;
  res.writeHead(200,reply);
  res.end(req.method === 'HEAD' ? undefined : body);
}

const server = http.createServer((req, res) => {
  if (req.headers.host !== 'kanban.oceanart.top') return respond(res, 421, '入口域名不匹配');
  if (!req.url.startsWith('/') || req.url.startsWith('//') || req.url.includes('\\')) return respond(res, 400, '网址格式无效');
  const url = new URL(company + req.url);
  if (req.headers['x-forwarded-proto'] !== 'https') return respond(res, 308, '', {Location: company + url.pathname + url.search});
  if (!methods.has(req.method)) return respond(res,405,'请求方法不支持');
  const origin = req.headers.origin;
  const read = req.method === 'GET' || req.method === 'HEAD';
  if ((!read || origin !== undefined) && origin !== company) return respond(res,403,'请从公司看板页面操作');
  const path = url.pathname;
  if (read && path === '/auth/dingtalk/legacy') return respond(res,303,'',{Location:company + '/auth/dingtalk/start'});
  // 业务 ID 由前端 encodeURIComponent 编码，保留中文、空格、斜线等编码字节。
  const apiPath = /^\/api\/(?:[a-zA-Z0-9_.!~*'()/-]|%[0-9a-f]{2})+$/i.test(path);
  if (!(staticPages.has(path) || apiPath || /^\/tools\/quality-print\/[A-Za-z0-9_-]+\/(labels|fitter|product)$/.test(path) || path === '/auth/dingtalk/start' || path === '/auth/dingtalk/callback')) return respond(res,404,'找不到此页面');
  const headers = {};
  for (const [name, value] of Object.entries(req.headers)) if (allowed.has(name)) headers[name] = value;
  headers.host = '127.0.0.1:8769';
  headers['x-dino-public-origin'] = upstream;
  headers['x-dino-gateway-key'] = config.gateway_secret;
  if (origin === company) headers.origin = upstream;
  const rewrite = read && (path === '/api/auth/dingtalk' || path === '/api/me');
  if (rewrite) headers['accept-encoding'] = 'identity';
  const proxy = http.request({hostname:'127.0.0.1',port:8769,path:url.pathname+url.search,method:req.method === 'HEAD' ? 'GET' : req.method,headers}, source => {
    const reply = {};
    for (const [name,value] of Object.entries(source.headers)) if (!hop.has(name)) reply[name] = value;
    reply['cache-control'] = 'no-store';
    reply['strict-transport-security'] = 'max-age=15552000';
    if (versionedAsset(req,url,source)) {
      sendAsset(req,res,source,reply).catch(() => {
        if (!res.headersSent) respond(res,502,'看板程序文件暂不可用'); else res.destroy();
      });
      return;
    }
    // 使用正式看板签发的 state 与 HttpOnly Cookie，只替换同一应用的固定回调地址。
    if (path === '/auth/dingtalk/start' && source.statusCode === 303 && typeof reply.location === 'string' && !reply.location.startsWith('/')) {
      let target;
      try { target = new URL(reply.location); } catch { source.resume(); return respond(res,502,'钉钉授权入口配置有变，请联系管理员'); }
      if (target.origin !== 'https://login.dingtalk.com' || target.pathname !== '/oauth2/auth' ||
          target.searchParams.get('redirect_uri') !== upstream + '/auth/dingtalk/callback') {
        source.resume(); return respond(res,502,'钉钉授权入口配置有变，请联系管理员');
      }
      target.searchParams.set('redirect_uri',company + '/auth/dingtalk/callback');
      reply.location = target.href;
    }
    if (rewrite && source.statusCode === 200 && req.method !== 'HEAD') {
      const chunks = [];
      let length = 0;
      source.on('data', chunk => {length += chunk.length; if (length > 128*1024) source.destroy(new Error('invalid profile response')); else chunks.push(chunk);});
      source.on('end', () => {
        try {
          const info = JSON.parse(Buffer.concat(chunks).toString('utf8'));
          if (info.login_url === upstream + '/auth/dingtalk/start') info.login_url = company + '/auth/dingtalk/start';
          if (info.lan_url === upstream) info.lan_url = company;
          const body = Buffer.from(JSON.stringify(info));
          reply['content-length'] = body.length;
          res.writeHead(source.statusCode, reply); res.end(body);
        } catch { if (!res.headersSent) respond(res,502,'看板登录资料暂不可用'); }
      });
    } else {
      res.writeHead(source.statusCode, reply);
      if (req.method === 'HEAD') {source.resume(); res.end();} else source.pipe(res);
    }
    source.on('error', () => {if (!res.headersSent) respond(res,502,'办公室看板连接中断'); else res.destroy();});
  });
  proxy.on('error', () => {if (!res.headersSent) respond(res,502,'办公室看板暂不可用'); else res.destroy();});
  req.on('aborted', () => proxy.destroy());
  res.on('close', () => {if (!res.writableEnded) proxy.destroy();});
  req.pipe(proxy);
});
server.headersTimeout = 30000;
server.requestTimeout = 180000;
server.listen(18769, '127.0.0.1');
