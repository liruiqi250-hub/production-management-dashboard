# 生产看板钉钉登录 V0.3.58

## 成员登录

打开生产看板，电脑点击「使用钉钉登录」后扫码，手机使用公司钉钉授权；从公司钉钉工作台进入时会自动识别当前身份。**本版已取消手动「关联钉钉」申请码与人员管理界面**，同一公司组织内的成员无需管理员事先录入或审批，首次登录后即可直接进入看板：

- **李睿琪（`liruiqi`）与曾悦（`zengyue`）**：同为系统管理员（`admin`），具备全部事项处理、生产单建档/修改、触发集中整理与全局只读查看权限；已绑定钉钉身份的账号按 `corp_id + subject_hash` 直接登录原账号。
- **办公室指定跟进人员**（`张英`、`银小芹`、`王星`、`郭逸`、`张利伟`，`editor` 角色）：经钉钉工作台端内免登进入时，系统仅采信企业通讯录核验返回的 `name` 自动匹配尚未绑定的本人编辑账号；若此前先通过浏览器扫码建立了临时 `dd_*` 只读账号，下次端内进入时会自动无损合并升级为本人编辑账号并保留已建个人只读 API 令牌。严禁仅凭用户可自主修改的网页 OAuth 昵称认领编辑或管理员账号。
- **其余公司同事**：无论是浏览器扫码 OAuth 还是端内免登进入，均自动建档为持久化 `viewer` 只读身份（`dd_<hash前16位>`），可查看台账、生产进度并生成自己的个人只读 API 令牌，无修改权限；非本企业账号一律拒绝登录，停用账号无法登录。

## 服务器首次配置

1. 创建企业内部应用并添加网页应用能力，移动/PC首页设置为本机当前内网或正式域名看板网址。
2. 安全设置重定向URL须与实际入口准确匹配：内网部署为 `http://内网IP:端口/auth/dingtalk/callback`，已配置公网网关时使用对应HTTPS来源下的同一路径。本次不更改既有回调地址、网关或网络隔离。内网地址变更时需由管理员同步核验首页及回调配置。
3. 开通个人基础信息读取 `Contact.User.Read`。登录显式请求 `openid corpid Contact.User.Read`；用户另有用途的其它权限不更改、不由此登录功能调用。平台默认权限按后台规则保留。实际授权页若出现超出登录用途的授权范围，应停止并核验。
4. 密钥只由管理员保存在本机 `private/dingtalk/<业务数据库文件名去掉.sqlite3>.json`。恐龙版文件名为 `production_V0.2.0.json`。字段为 `enabled` 布尔值、`client_id`、`client_secret`、`corp_id`、`redirect_uri`。不要把实际值写入聊天、Git、报表、运行包或共享文档。
   `client_secret` 必须使用后台复制的完整密钥，不能使用带星号的页面预览；遮挡值或含空白的密钥会被视为无效配置。

5. 在全新服务器上完成钉钉配置并启动看板后，李睿琪与曾悦先各自扫码/端内登录一次看板（首次将生成 `dd_*` 账号），再由维护人员在服务器项目目录通过命令行执行 `python -m app.dingtalk_login --bind-admin liruiqi <dd_账号>` 与 `--bind-admin zengyue <dd_账号>` 将二人绑定至正式管理员账号；已有管理员绑定的部署升级无需重新执行。
6. 钉钉服务未配置或配置无效时，登录页提示联系管理员。授权失败时可核对本机私有目录中的 last_failure 诊断。验收分别覆盖普通浏览器扫码、手机授权以及工作台免登，并检查本人角色和事项。

## 验收与实现边界

- 健康、登录、生产/售后数量及原事项权限分别核验。完成应用创建或看到二维码不等于真实登录成功。
- 一次性state与独立浏览器HttpOnly Lax cookie，10分钟有效。状态和外部身份以哈希保存，原授权码和用户访问/刷新令牌不入库。
- 回调先事务消费state，再从固定官方HTTPS接口换取令牌与个人身份，校验返回企业ID；拒绝重放、不同浏览器、过期与企业不符请求。
- `/api/users*` 与 `/api/auth/dingtalk/approve` 等额外账号管理及人工绑定接口自 V0.3.58 起返回 `410 Gone`，前端页签保留「只读接口与说明」。
- 只调用授权码接口与用户个人基础身份接口，不读取钉钉聊天，不调用手机号、支付宝、日历或企业全员通讯录接口。返回的其它字段不保存。
- 桌面扫码与手机授权需由实际使用人完成。便携包仅带通用代码；接收者没有私有配置时不能宣称已接通本企业。
- 授权失败时，本机 `private/dingtalk/<业务数据库文件名去掉.sqlite3>.last_failure.json` 只保留最近一次时间和受限错误标识，供管理员排查；不记录授权码、密钥、令牌、个人资料或接口响应原文，不向匿名页面返回诊断内容。

接口依据：[钉钉官方授权码教程](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/token/browser/get_user_app_token_browser/)、[官方SDK授权码接口](https://github.com/alibabacloud-go/dingtalk/blob/master/oauth2_1_0/client.go)、[官方SDK个人身份接口](https://github.com/alibabacloud-go/dingtalk/blob/master/contact_1_0/client.go)。

## 工作台端内自动登录 V0.3.26

- 在公司钉钉工作台点击应用，页面先显示身份识别状态；默认根首页无需更换地址。只在钉钉UA中自动运行桥接，普通浏览器不加载SDK或自动跳转。UA本身不构成身份凭据。
- 固定企业应用token：POST `/v1.0/oauth2/{corpId}/token`；微应用免登码：`runtime.permission.requestAuthCode`；用户身份：POST `/topapi/v2/user/getuserinfo`。只取unionid，与原OAuth绑定共用同一企业和主体哈希，不额外读取人员详情、手机号或部门。不混用OAuth授权码与微应用免登码。
- GET `/api/auth/dingtalk/workbench/start` 生成5分钟一次nonce和独立HttpOnly Strict cookie；POST `/api/auth/dingtalk/workbench/login` 要求精确同源Origin、nonce和cookie，网络交换前事务消费，失败不重放。应用token仅在服务内存中短期缓存，授权码与返回个人资料不入日志或数据库。
- 成功后沿用原load/initLoginView：办公室指定人员保留个人跟进权限、李睿琪与曾悦处理全部、其余同事直接作为 `viewer` 只读进入；前端保留本人可生成只读 API 令牌。停用人员无法登录，已绑定账号不因同名或碰撞而被覆盖。
- 识别失败、SDK或原生回调超时显示恢复提示并提供钉钉网页授权入口。退出只停留当前页，不立即再次免登；重新打开工作台时再识别。企业额外已开权限和应用可见范围均不更改。
- SDK固定3.2.9，只打包需要的桥接，来源、完整性、许可见web/vendor及dependencies/dingtalk-jsapi-build.lock.json，重建见scripts/build_dingtalk_sdk.ps1。运行包接收电脑无需Node/npm。

V0.3.26可选日报推送：仅在本机明确配置 `capture_leader_route` 后，固定企业原生免登成功且主体哈希匹配原 `zengyue` 绑定时，保存该响应中曾悦本人的userid到私有消息路由。不读取其他成员通讯录，不改变登录结果和权限。详见 [日报推送](dingtalk-notifications.md)。

依据：[官方微应用免登示例](https://github.com/open-dingtalk/h5app-auth-demo)、[官方固定企业应用token协议](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/single_to_multi/new_get_app_token/)。
