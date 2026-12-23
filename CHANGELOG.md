# Changelog

## v1.0.0
- 首次发布 `astrbot_plugin_setu_box`（涩图本子盒子）。
- 实现多源色图引擎（Lolicon v2 + Pixiv 反代、SexNyan v2、自定义 JSON API、多源自动故障切换与单源冷却）。
- 实现多源本子引擎（Atri 随机本子 API、纯异步 JM 车牌直取/搜本含 AES-256-ECB 解密与切片还原、自定义本子 API）。
- 实现防风控与打包套件：直发/合并转发自适应、R18 DOCX 自动封装、可选防哈希微扰、PDF/ZIP 双格式与可选密码加密、自适应体积压缩、SQLite 持久化自动撤回队列。
- 实现默认安全（SFW）会话治理、管理员群内热切换、违禁词硬过滤、标签别名、独立冷却与每日配额。
- 实现 4× 超采样 Pillow 图形化菜单与搜本选本卡片（支持回复序号下载）、锚定自然语言短语、可选 LLM 工具与 AstrBot 原生 Plugin Pages Web Dashboard。
