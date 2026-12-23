# Changelog

## v1.0.5
- **「会话分级与权限策略」新增「是否自动撤回」三态选项**：
  - `SessionPolicy` 与 SQLite 新增 `auto_revoke_override`（支持**跟随全局 / 强制开启 / 强制关闭**），老库自动执行 `ALTER TABLE` 无痛迁移，关闭撤回时不丢失已配置的延迟秒数。
  - 当会话选择「强制开启」且未设延迟、全局延迟为 `0` 时自动兜底 `120s`；控制台表格新增可一键热切换的「是否自动撤回」胶囊列，新增/编辑弹窗同步增加三态选择器。

## v1.0.4
- **修复 Docker 跨容器部署（SnowLuma / NapCat + AstrBot）发送本子 PDF/ZIP 与 R18 DOCX 报 `ENOENT: realpath` 异常**：
  - 为 OneBot（`aiocqhttp`）新增三级跨容器自适应文件传输链路：优先通过 **`upload_file_stream` 128 KiB 分片流式上传**（携带 `stream_id`、`chunk_data`、`chunk_index`、`total_chunks`、`expected_sha256`、`is_complete=True`），落盘至协议端容器后使用返回的 `file_path` 投递群/私聊文件，彻底消除共享目录依赖。
  - 若协议端不支持流式上传，自动缓存探测结果并无缝回退至标准 `File` 组件与 `base64://` 直传；配置页新增 `onebot_file_transport` 与 `stream_chunk_kb` 可选项。
  - 捕获所有文件发送异常并输出清晰中文排障提示，不再向聊天窗口抛出未捕获的 `ActionFailed` 堆栈。

## v1.0.3
- **彻底修复 `/随机本子` 因 `api.atri.rodeo` DNS 失效与旧 JM 域名过期导致的拉取失败**：
  - 内置 **JM 云端动态域名自动发现机制**（优先北京 BytePlus 国内直连节点 + 香港/新加坡备节点，纯 Python AES-256-ECB 自动解密 `newsvr-2025.txt`）：当本地/旧配置中的 JM 域名全部失效时自动拉取现网最新可用线路并无缝重试自愈。
  - 新增 **JM `/setting` 实时图床（`img_host`）自动探测与缓存**，同步将默认 JM API 域名池与图床更新为实测可用节点（`www.cdnbtd.net` / `www.cdnutc.cc` / `www.cdngwc.net` / `www.cdngwc.club` / `www.cdnbtd.me` 与 `cdn-msp.jmdanjonproxy.xyz`）。
  - 优化 `auto` 模式的本子数据源调度优先级（自定义源 → 用户自填非默认 Atri 地址 → 自愈 JM → 默认 Atri 兜底），并在全部失败时汇总展示多源错误明细避免误导排障。

## v1.0.2
- **修复控制台 POST 接口请求体为空（`session_id 不能为空`）**：适配 AstrBot v4 官方 `astrbot.api.web.request` / `json_response`（及 Quart `request` / `jsonify` 回退）的零参数上下文代理取参规范，彻底修复新增/编辑会话策略、保存别名/屏蔽词、保存自定义 API、重置冷却与取消撤回任务全部 POST 接口。
- **优化弹窗提交流程**：会话策略与自定义 API 弹窗仅在后端保存成功后关闭，异常时保留已填内容避免重复输入。

## v1.0.1
- **修复控制台点击失效**：修复 CSS Grid 中隐藏 `tabpanel`（`hidden="until-found"`）叠层拦截前 4 个页签输入框与按钮点击的问题。
- **修复控制台数据拉取报错**：改为 `defer` + `DOMContentLoaded` 后动态解析 AstrBot 注入的 `window.AstrBotPluginView` / `window.AstrBotPluginPage`，彻底解决沙箱内 `Failed to fetch` 问题，并支持实时响应宿主明暗主题切换。
- **控制台 UI 重构**：全面升级为宿主原生融合风格（联动 `--astrbot-color-*` 变量 + 轻光效与状态呼吸灯），升级为列表优先 + 原生 `<dialog>` 弹窗编辑 + 行内快捷开关/分级切换 + 自定义 API 可视化卡片 + JM 域名与屏蔽词/别名可视化芯片管理，并在 `metadata.yaml` 声明侧边栏中文标题与图标。
- **`/涩图帮助` 视觉重制**：升级为 780px 竖版精品指令卡（融入 `logo.png`，适配 QQ 手机端免放大直读），严格仅展示 `/` 开头的真实指令与 1 行纯 `/` 快捷示例，移除所有非指令杂项说明。

## v1.0.0
- 首次发布 `astrbot_plugin_setu_box`（涩图本子盒子）。
- 实现多源色图引擎（Lolicon v2 + Pixiv 反代、SexNyan v2、自定义 JSON API、多源自动故障切换与单源冷却）。
- 实现多源本子引擎（Atri 随机本子 API、纯异步 JM 车牌直取/搜本含 AES-256-ECB 解密与切片还原、自定义本子 API）。
- 实现防风控与打包套件：直发/合并转发自适应、R18 DOCX 自动封装、可选防哈希微扰、PDF/ZIP 双格式与可选密码加密、自适应体积压缩、SQLite 持久化自动撤回队列。
- 实现默认安全（SFW）会话治理、管理员群内热切换、违禁词硬过滤、标签别名、独立冷却与每日配额。
- 实现 4× 超采样 Pillow 图形化菜单与搜本选本卡片（支持回复序号下载）、锚定自然语言短语、可选 LLM 工具与 AstrBot 原生 Plugin Pages Web Dashboard。
