# 生产看板钉钉登录 V0.3.48

## 员工登录

打开生产看板，电脑点击「使用钉钉登录」后扫码，手机使用公司钉钉授权。从公司钉钉工作台进入时会自动验证身份。升级后需重新登录一次。已关联的员工继续使用原权限。

首次使用时，页面显示十分钟有效的申请码。通过本人公司钉钉私聊把申请码发给李睿琪。管理员核对发送人，在「人员权限与 Codex」找到该员工并点击「关联钉钉」。确认后，员工再次使用钉钉登录。申请已过期时，重新使用钉钉登录获取新码。尚未录入的人员由管理员先新增人员、指定权限。

管理员只采信本人公司钉钉的私聊，核对人员及角色后录入申请码。看板按企业及稳定钉钉身份匹配，已有关联不能覆盖，停用人员不能登录。个人只读令牌用于程序读取，继续按原权限管理。

## 服务器首次配置

1. 创建企业内部应用并添加网页应用能力，移动/PC首页设置为本机当前内网看板网址。
2. 安全设置重定向URL须与实际入口准确匹配：内网部署为 `http://内网IP:端口/auth/dingtalk/callback`，已配置公网网关时使用对应HTTPS来源下的同一路径。本次不更改既有回调地址、网关或网络隔离。内网地址变更时需由管理员同步核验首页及回调配置。
3. 开通个人基础信息读取 `Contact.User.Read`。登录显式请求 `openid corpid Contact.User.Read`；用户另有用途的其它权限不更改、不由此登录功能调用。平台默认权限按后台规则保留。实际授权页若出现超出登录用途的授权范围，应停止并核验。
4. 密钥只由管理员保存在本机 `private/dingtalk/<业务数据库文件名去掉.sqlite3>.json`。恐龙版文件名为 `production_V0.2.0.json`。字段为 `enabled` 布尔值、`client_id`、`client_secret`、`corp_id`、`redirect_uri`。不要把实际值写入聊天、Git、报表、运行包或共享文档。
   `client_secret` 必须使用后台复制的完整密钥，不能使用带星号的页面预览；遮挡值或含空白的密钥会被视为无效配置。

5. 在新服务器上，完成钉钉配置并启动看板。李睿琪用本人公司钉钉获取申请码，维护人员在服务器项目目录运行 `python -m app.dingtalk_login --first-admin`，核实本人后输入申请码。已有管理员绑定的部署无需执行此步骤。
6. 钉钉服务未配置或配置无效时，登录页提示联系管理员。授权失败时可核对本机私有目录中的 last_failure 诊断。验收分别覆盖普通浏览器扫码、手机授权以及工作台免登，并检查本人角色和事项。

## 验收与实现边界

- 健康、登录、生产/售后数量及原事项权限分别核验。完成应用创建或看到二维码不等于真实登录成功。
- 一次性state与独立浏览器HttpOnly Lax cookie，10分钟有效；首次绑定临时cookie也为HttpOnly，有效期10分钟。状态和外部身份以哈希保存，原授权码和用户访问/刷新令牌不入库。
- 回调先事务消费state，再从固定官方HTTPS接口换取令牌与个人身份，校验返回企业ID；拒绝重放、不同浏览器、过期、企业不符和一对一绑定冲突。
- 只调用授权码接口与用户个人基础身份接口，不读取钉钉聊天，不调用手机号、支付宝、日历或企业全员通讯录接口。返回的其它字段不保存。
- 桌面扫码与手机授权需由实际使用人完成。便携包仅带通用代码；接收者没有私有配置时不能宣称已接通本企业。
- 授权失败时，本机 `private/dingtalk/<业务数据库文件名去掉.sqlite3>.last_failure.json` 只保留最近一次时间和受限错误标识，供管理员排查；不记录授权码、密钥、令牌、个人资料或接口响应原文，不向匿名页面返回诊断内容。

接口依据：[钉钉官方授权码教程](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/token/browser/get_user_app_token_browser/)、[官方SDK授权码接口](https://github.com/alibabacloud-go/dingtalk/blob/master/oauth2_1_0/client.go)、[官方SDK个人身份接口](https://github.com/alibabacloud-go/dingtalk/blob/master/contact_1_0/client.go)。

## 工作台端内自动登录 V0.3.26

- 在公司钉钉工作台点击应用，页面先显示身份识别状态；默认根首页无需更换地址。只在钉钉UA中自动运行桥接，普通浏览器不加载SDK或自动跳转。UA本身不构成身份凭据。
- 固定企业应用token：POST `/v1.0/oauth2/{corpId}/token`；微应用免登码：`runtime.permission.requestAuthCode`；用户身份：POST `/topapi/v2/user/getuserinfo`。只取unionid，与原OAuth绑定共用同一企业和主体哈希，不额外读取人员详情、手机号或部门。不混用OAuth授权码与微应用免登码。
- GET `/api/auth/dingtalk/workbench/start` 生成5分钟一次nonce和独立HttpOnly Strict cookie；POST `/api/auth/dingtalk/workbench/login` 要求精确同源Origin、nonce和cookie，网络交换前事务消费，失败不重放。应用token仅在服务内存中短期缓存，授权码与返回个人资料不入日志或数据库。
- 成功后沿用原load/initLoginView：员工本人未结、管理全部，后端原逐事项权限照常检查。首次登录显示申请码，由管理员核对人员身份。停用人员无法登录，已有关联不能覆盖。
- 识别失败、SDK或原生回调超时显示恢复提示并提供钉钉网页授权入口。退出只停留当前页，不立即再次免登；重新打开工作台时再识别。企业额外已开权限和应用可见范围均不更改。
- SDK固定3.2.9，只打包需要的桥接，来源、完整性、许可见web/vendor及dependencies/dingtalk-jsapi-build.lock.json，重建见scripts/build_dingtalk_sdk.ps1。运行包接收电脑无需Node/npm。

V0.3.26可选日报推送：仅在本机明确配置 `capture_leader_route` 后，固定企业原生免登成功且主体哈希匹配原 `zengyue` 绑定时，保存该响应中曾悦本人的userid到私有消息路由。不读取其他成员通讯录，不改变登录结果和权限。详见 [日报推送](dingtalk-notifications.md)。

依据：[官方微应用免登示例](https://github.com/open-dingtalk/h5app-auth-demo)、[官方固定企业应用token协议](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/single_to_multi/new_get_app_token/)。
