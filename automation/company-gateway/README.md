# 公司看板接入 V1.0.2

V1.0.2 将已收藏的兼容扫码路径转到公司入口。生产看板与公司网关改动前的文件保存在 `private/rollback/company-entry-before-V0.3.54/`。

V1.0.1 为与在运行的生产版本精确匹配的公开 JS 和 CSS 开启浏览器及边缘缓存，支持 gzip、HEAD 与 ETag 条件请求。业务、身份以及登录响应实时回源。V1.0.0 的网关文件备份位于 `private/rollback/dingtalk-speed-before-V0.3.52/automation/company-gateway/`。

2026-12-06 上线。生产、质检、售后跟进使用 `https://kanban.oceanart.top`。独立的 `oceanart-company-boards` 命名隧道使用 HTTP/2 和 IPv4，通过回环端口 18769 接入原看板。网关固定转发到 8769，校验公网 Host、HTTPS 和浏览器 Origin。身份、权限、会话、质检文件与 CSRF 仍由原看板校验。

公司入口的钉钉扫码回调为 `https://kanban.oceanart.top/auth/dingtalk/callback`。企业开放平台需要允许此地址。原先收藏的 `https://kanban.oceanart.top/auth/dingtalk/legacy` 会跳转到公司域名下的 `/auth/dingtalk/start`。公司网关通过本机回环连接源站，传递源站配置的固定网关身份标识。

独立计划任务 `OceanArt-CompanyBoards-Gateway` 在当前 Windows 用户登录时启动 `run.py`，办公室电脑需要开机联网并登录该账户。守护每 10 秒检查本机的公司网关和隧道，连接器自行重连。可从 `http://127.0.0.1:20248/ready` 检查新隧道连接数。本机配置、凭据和运行日志位于 `private/remote_access/company/`。

回退时，先在总导航切回原看板入口。公司接入的新增隧道同时服务其他已接入的公司系统，单独回退生产看板时只移除 `kanban.oceanart.top` 的 DNS 和入口。若回退整组公司入口，先核对上述其他系统已迁走，再停用独立任务和隧道。原有生产程序仍为 V0.3.51，原连接器启动脚本的副本位于 `private/rollback/company-gateway-pre-1.0.0-20261206/run_cloudflared.py`，与原脚本一致。
