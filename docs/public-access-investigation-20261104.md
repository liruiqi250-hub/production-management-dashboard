# 公网访问排查记录（2026-11-04）

当前软件V0.3.38。用户确认本地地址可以、公网仍不可以，要求代理自行测试并加快处理。本轮不改版本、账号、密码、绑定、权限或业务数据，不上传GitHub。

## 当前实测

| 对照 | 结果 |
| --- | --- |
| 当前代理路径访问公网health | HTTP200，ready / 0.3.38 |
| 不使用代理、使用系统解析访问同一公网health | 约9秒失败 |
| 系统socket与Windows DNS-only解析该域名 | 短时间分别出现128.242.245.253、104.244.46.21、31.13.87.19 |
| Cloudflare、Google官方DoH对照 | 两者均为104.21.82.218、172.67.164.6 |
| 仅连接对照IP，保留原域名/SNI及证书校验 | 两个IP的TCP均成功，TLS握手分别41ms/33ms后ConnectionResetError（10054），未发HTTP |
| 独立正常站developers.cloudflare.com直连 | TCP及TLS证书校验成功，TLS1.3 |
| 目标域名hosts覆盖 | 0条 |
| Windows系统代理 | 已启用，无目标域名显式bypass，无PAC |
| 实际公网HTML、5个主脚本、钉钉SDK | 均200，内容与本机一致 |
| 实际公网CSP | 与本机相同，未见附加挑战或脚本改写 |
| 实际公网钉钉status/start | 200/303；起始及回调来源均为配置公网来源 |
| 实际公网start响应Cookie | 3条独立保留，Secure/HttpOnly及Path/SameSite正确，无逗号折叠 |

这确认当前公网直连路径存在解析异常，而且在连接正确IP后仍有TLS握手失败，代理路径可访问同一服务。只改hosts或DNS不足以恢复这条直连路径；重置来自何处尚未证明。不能仅凭该对照认定所有用户的扫码失败均由这一因素导致，也不能声称代理能读health就是公网真实扫码已验收。

## 额外跨站回调对照

使用127.0.0.2临时数据库的实际DashboardServer与localhost模拟提供商，在内置浏览器运行不同site的已绑定身份授权返回：

- 实际callback为cross-site顶层导航，携带Lax的OAuth Cookie，返回303及4条独立Cookie。
- 落地文档仍为cross-site导航，不携带Strict Cookie，符合预期。
- 落地后的同源status请求携带session/handoff，后续me请求携带session并返回200。

该结果未复现这一隔离跨站路径的Strict问题，不据此放宽正式SameSite策略。它仅为HTTP回环对照，不代表公网HTTPS/Cloudflare或真实钉钉身份已验收。临时服务与临时库已清理。

## 已保留证据与后续方向

- analysis/qa_V0.3.38/public-network-investigation-20261104.json：网络与真实公网起始链路摘要。
- analysis/qa_V0.3.38/strict_cookie_bound_browser.json：浏览器跨站回调安全报告，仅有Cookie存在布尔值和受控属性，无凭据值。
- analysis/qa_V0.3.38/public-direct-network-control.json：独立TCP/TLS分阶段对照，证书校验始终启用。
- 本机可用入口继续为http://192.168.253.150:8769/。没有更改系统DNS、hosts、代理或Cloudflare设置。
- 下一步先解决公网入口的实际网络可达性，再验收真实身份返回。可评估在现有Worker上绑定公司自有域名，并同步网关来源及钉钉回调配置；新的入口必须单独实测，不能承诺只换域名就必然恢复。
- 标准Cloudflare管理环境变量、wrangler配置、cloudflared管理证书及可用连接器检查未找到当前生产账户的已确认域名管理能力；没有广泛搜寻其他凭据，也没有擅自修改云端。若采用自有域名方案，尚需明确的域名和对应管理会话。

Cloudflare自定义域名需要所属账户可管理的有效zone，不能擅自使用他人域名。依据：https://developers.cloudflare.com/workers/configuration/routing/custom-domains/ 。
