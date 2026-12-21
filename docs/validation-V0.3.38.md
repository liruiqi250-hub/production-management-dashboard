# V0.3.38 旧登录页恢复修复及本机验证

日期：2026-11-04。本次仅本机修复、验证并切换本机服务；不提交或上传GitHub、不推标签、不构建发布运行包。V0.3.36五项优化及V0.3.37登录加载诊断继续保留。

## 已确认的问题与边界

用户反馈V0.3.37扫码后仍返回登录页，没有提示。本次分别在Chrome和Codex内置浏览器运行全虚构身份与临时数据库的完整应用：首次授权后明确勾选绑定可进入业务页；退出后，已绑定身份同标签授权也可进入业务页。

同源另一标签完成授权后，旧标签的实际状态为loginVisible=true、appVisible=false、errorVisible=false，而该页同源/api/me=200。该结果证明旧登录文档没有自动应用已有效的会话，证据保存在analysis/qa_V0.3.37/的stale-login-browser.json和iab-stale-login-browser.json。此前程序没有pageshow、focus或visibilitychange恢复重验。

证据没有包含用户当次实际扫码的浏览器事件；不能据此断定其现场必为BFCache、另窗授权或此唯一原因，也不能把合成身份交换认作真实钉钉扫码完成。

## 修复行为

- 普通浏览器匿名登录页在pageshow.persisted、窗口focus、页面重新visible时，有条件探测同源/api/me状态；只有200且加载序号、数据epoch、会话与页面条件仍一致，才通过正式load再次验证身份并读取业务资料。
- 401、网络失败及8秒超时静默保留原登录表单、输入和勾选；不调用会清表单的showLogin，不把普通匿名初访当错误。200后的资料加载失败沿用可见诊断和重试。
- 事件并发共用一次探测；不轮询。初始启动、加载在途、绑定确认、密码提交、已显示业务页、隐藏页面及已确认身份的错误恢复面板均跳过。
- 所有钉钉端内UA均跳过恢复探测，保留原workbench/OAuth/密码身份确认，避免从端内确认失败路径恢复旧账号会话。
- 沿用已有Cookie、SameSite、Secure、CSRF、企业配置、账号权限和三条真实身份绑定；地址栏参数不作为身份依据，不自动绑定。

## 验证结果

- 全部CJS前端回归288项通过，0失败、取消或跳过。新增26项完整脚本VM恢复测试，覆盖三种事件、401表单保护、超时、并发、迟到响应、启动/绑定/提交/业务页跳过和端内旧身份防护。原29项登录加载集成和五项优化回归仍通过。
- 旧workbench测试harness改为等待启动微任务完成，不再把脚本最后一条表达式当作启动Promise；认证断言保留。首次旧harness过早断言日志另存，不隐藏最终结果。
- 两项CMD路径/参数透传与Windows编码检查通过。JavaScript语法及git diff --check通过；Impeccable对当前HTML和app.js检测返回空数组。
- 内置浏览器使用临时库实际验证V0.3.38首次绑定、同标签已绑定授权返回成功；未登录恢复时输入保留且无新错误。
- 在同源第二标签实际授权后，对旧页派发pageshow.persisted恢复事件，实际load和服务端接口自动完成，appVisible=true、loginVisible=false、errorVisible=false；控制台error列表为空。该步骤为真实浏览器内合成恢复事件，不声称物理切换或真实BFCache命中已验收。仅在隔离测试页派发事件，没有向正式页注入诊断脚本或改动正式浏览器认证状态。
- 内置浏览器直接打开正式本机http://127.0.0.1:8769/?v=0.3.38，实际显示V0.3.38登录页，已保留该入口。公网及内网地址的内置浏览器调试导航持续超时；公网另以HTTP核对，不用接口核对替代实际扫码验收。

日志及截图均在analysis/qa_V0.3.38/：node-tests.log、version-entry-tests.log、impeccable-detect.json、iab-first-binding-success.jpg、iab-anonymous-return.json、iab-restored-login-success.json、iab-restored-login-success.jpg、iab-formal-v038.jpg。

## 服务切换与数据保护

切换前通过PID167688、完整命令行、vendor/python路径、8769端口参数及本工作区标识核对正式服务，只停止该生产服务；沿用原启动器和192.168.253.150地址启动，现PID162964。

- 本机与公网health均为ready / 0.3.38；两侧index.html、app.js、production.js和styles.css均与当前源码逐字节一致。证据：analysis/qa_V0.3.38/deployment-verification.json。
- 切换前后用户、只读令牌、钉钉绑定、生产和售后等十张表完整内容摘要一致，钉钉和网关两份私有配置摘要一致；未修改人工结果。
- 升级前在线SQLite备份：private/backups/production_V0.3.37_before_V0.3.38_20261104.sqlite3，quick_check=ok。不得用此旧库直接覆盖此后新增业务。
- 源码回退：analysis/rollback_V0.3.37_before_V0.3.38.zip及对应manifest，419文件，SHA256为2bb6d1101294545e6b537aa9fe7032044e49a1e9172bd9dc3603a9f9d69d318c；归档来自修改前实际工作树，不是较旧HEAD。
- VERSION、app.__version__、页面资源参数及当前入口统一0.3.38；上一版入口已保留legacy，根目录仍四个固定CMD。隔离测试服务已停止，合成身份和数据未写入正式库。

本次完成的是可复现的程序侧恢复缺口修复、隔离浏览器验证及本机服务升级。真实手机钉钉身份扫码授权仍未由代理替用户完成，因此尚不声明用户现场扫码问题最终验收通过。
