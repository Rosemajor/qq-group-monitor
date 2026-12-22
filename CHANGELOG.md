# 更新记录

本发布包最初从内部版本 v1.7.0 复制而来，并在开源整理中做了去个人化改造；自 v1.2.0-oss 起持续同步内部版本的新功能（每次同步仍单独做去个人化适配）。
以下记录里的性能数字均为作者机器实测，**只作量级参考，请自行复测**。

## v1.4.2-oss（2026-12-22）

同步内部版本 v1.13.2：弹窗关闭入口优化。

- 公共弹窗（ComfyUI 出图、消息备注、图片预览、目录选择、供应商管理等）改为「顶部标题栏（右侧带 × 关闭按钮）固定 + 中间正文滚动 + 底部『关闭』固定可见」；长列表滚到中间也能直接关，不用再滚到底；
- 标题栏 DOM 放在末尾、靠 flex `order: -1` 视觉置顶，不抢弹窗初始焦点；「发送出图」弹窗打开后仍自动聚焦提示词输入框；两处 `[data-close]` 都绑定关闭；
- 无头 Chrome 验收：滚动前后右上角 × 与底部关闭均可见可点、两处都能关；测试 98 项离线通过。

## v1.4.1-oss（2026-12-22）

同步内部版本 v1.13.1：ComfyUI 出图弹窗四处体验修复。

- **「发送出图」改成蓝色主按钮**（`ct-btn-primary` + 加粗放大），工作流行里一眼能找到；
- **「导入新工作流」表单挪到弹窗上方**（服务行下面、工作流列表上面），不用每次滑到底，空态提示文案同步调整；
- **修好「看结果」缩略图裂图**：桌面壳页面是 `qqmon://` 安全本地协议，直接加载 `http://…/view` 的图片会被 WebEngine 拦掉
  （只剩 alt 文件名）。新增本机路由 `GET /api/comfy/view?filename=&subfolder=&type=`（`panel.py` 路由 + `comfy.fetch_image()`
  代取，`type` 只收 `output`/`temp`，单图上限 60MB，失败返回 502 中文原因），前端缩略图改走该代理；点开大图仍打开 ComfyUI 原地址（交系统浏览器）；
- **「最近出图」记录上限 20 → 10 条**（`comfy.JOBS_MAX = 10`，`list_jobs()` 也按 10 截断旧记录；前端初始加载与新增后同步截断）；
- 测试 95 → **98 项**（新增 `fetch_image` 成功/类型回退/404 报错、`/api/comfy/view` 代理成功/参数校验/502 三个用例），全部离线通过。

## v1.4.0-oss（2026-12-17）

同步内部版本 v1.13.0：**新图片自动下载原图**（默认关闭，可选开启）。

- **设置 →「图片自动下载」**：打开开关并保存后，监控进程会自动把**监控群**里新出现的未缓存图片原图下载到本地缓存
  （写 `media` 表并回填 `msg_media.hash`，与手动点占位图成功效果相同）。
- **范围**：只处理 `groups` 里勾选的监控群，其他群的图片一律不下载、不请求；只处理**开启之后**新落库的图片消息，
  历史缺图不追（旧图仍靠手动点占位图或在 QQ 里翻看）。
- **限速与重试**：默认每张间隔 3 秒（可设 1–300）；每张图**最多请求一次**，失败记进 `auto_fetch_attempt` 表后
  不再自动重试（仍可手动点占位图重试）。
- **下载路径**：与手动点击相同——先匿名直链，被拒再只读扫 QQ 主进程内存取会话 `rkey`；MD5 + 字节数双校验通过才入库。
- **开关边界**：关闭→打开保存的那一刻写入 `auto_fetch_since`（只下载这之后的新图）；开着再保存不变；
  关闭清零、后台线程空闲不请求。保存后下一轮生效，不用重启。
- **配置三键**（`work/config.json`；`rules.DEFAULT` 自动放行）：`auto_fetch_images`（bool，默认 false）、
  `auto_fetch_interval`（int，默认 3，夹在 1–300）、`auto_fetch_since`（unix 秒，默认 0）。
- `/api/status` 新增 `auto_fetch: {enabled, interval, since, today_total, today_ok}`（今日按 `auto_fetch_attempt` 当天 0 点后统计）；
  `work/monitor_out.log` 每张打印 `[HH:MM:SS] 自动下载图片 rowid=… idx=…：成功/失败（来源/原因）`。
- **实现**：`src/monitor.py` 新增后台守护线程 `qq-autofetch`（`auto_fetch_loop`，每轮先 `refresh_paths()` 再取一张）；
  `src/msg_media.py` 新增 `auto_fetch_due`（msg-first join，走 `msg_code_ts` 覆盖索引 + `msg_media` 主键查找）与
  `record_auto_fetch`，新表 `auto_fetch_attempt(md5 主键, rowid, idx, ts, ok, reason)`；监控主连接、打分线程、
  自动下载线程均为 `timeout=30` 防并发写锁。前端设置弹窗新增「图片自动下载」分区（开关、间隔、生效起点、今日统计、风控提示）。
- 开源适配：`auto_fetch_loop` 每轮先调 `msg_media.refresh_paths()`（开源版 `qq_paths` 去个人化定位）；
  `/api/status` 读统计时捕获 `RuntimeError`（开源包无明文库时的提示分支）。
- 测试 92 → **95 项**（`AutoFetchTests` 3 项：候选过滤口径；下载记账、防重复、不碰非监控群、关闭即停；
  保存配置的 since 边界与间隔校验），全部离线通过。

## v1.3.0-oss（2026-12-17）

同步内部版本 v1.12.0：去掉本地 HTTP 网页面板，改成「Python 引擎 + 原生桌面壳」的桌面应用。

- **去掉 web 层**：新增 `src/desktop.py`（PySide6 QWebEngine 原生窗口「QQ 消息台」）。窗口用自定义协议 `qqmon://app/`
  加载 `src/webui/`，所有 `/api`、`/mcp` 请求由桌面壳在进程内直接交给 `src/panel.py` 的 `local_request()` 处理，
  **全程不监听任何端口**，也不再起 Chrome/Edge `--app` 窗口；本地端口层异常问题随之消失。
- **`src/panel.py` 改为进程内路由**：删掉 `ThreadingHTTPServer`/`BaseHTTPRequestHandler`，新增 `LocalRequest` 与
  `local_request(method, path, body, on_chunk, cancelled)`；JSON 错误体照常返回，非 JSON 的 4xx/5xx 按网络错误失败。
- **流式对话（SSE）**：`POST /api/agent` 用自定义顺序 `QIODevice` 分块回写；点「停止」= 页面 `AbortController.abort()`
  → 生成线程停止。
- **原生体验**：alert/confirm/prompt 变原生对话框；`window.open` 开独立窗口；下载（含 blob:/data:）走系统「另存为」；
  http/https/mailto 外链交系统浏览器；F5/刷新快捷键；`QLockFile` 单实例；桌面通知批准 `qqmon://` 权限 +
  右下角原生小窗（12 秒自动消失，点击回主窗口）。
- 前端 `src/webui/app.js`：新增 `APP_ORIGIN` 适配自定义协议；「独立窗口打开」改用绝对地址；
  MCP/API 页文案改为进程内路由（HTTP `/mcp` 端点随端口一起取消，内置 CT-Agent 的四个只读工具保留）。
- 入口脚本：`open-console.bat` 改为拉起监控 + `pythonw src\desktop.py`；删除 `run_panel.bat`（`work/panel_port.txt` 随之废弃）；
  `src/stop_all.ps1` 改停桌面窗口（先优雅关窗再清残留）、监控与本仓库的 `QtWebEngineProcess.exe`；`close-console.bat` 同步文案。
- 依赖与运行期文件：`requirements.txt` 新增 `PySide6>=6.8`；新增运行期目录 `work/webengine/`（storage/cache）
  与 `work/desktop.log`（pythonw 下 stdout/stderr 重定向，> 2 MB 轮转 `.old`）。
- 开源适配：桌面窗口不监听端口，原先「面板只绑 127.0.0.1」的安全说明改为进程内路由；无明文库时的中文提示、
  `qq_root` 保存校验等开源专属分支保留不变。
- 测试 86 → **92 项**（新增 `LocalRequestTests` 6 项：GET JSON 路由、静态首页/未知路由、坏 JSON 与缺 rowid 的 400、
  空上传 400、405、SSE 分块与取消），全部离线通过。

## v1.2.1-oss（2026-12-17）

同步内部版本 v1.11.1（启动清理健壮性 + 日志轮转）。

- 监控启动时清理过期候选（删除 `keep_days` 天前的 `cand` 行）失败不再让进程退出：
  打印原因、回滚事务后继续启动。此前这条语句若因数据库异常失败，监控会在打印启动横幅前就直接崩掉。
- `run_monitor.bat` 启动前按大小轮转 `work/monitor_out.log`：超过 50 MB 改名为
  `work/monitor_out.old.log`（只保留一份旧日志），避免日志无限增长。
- 测试 84 → 86 项（新增清理正常删旧行、清理报错不抛出两类），全部离线通过。

## v1.2.0-oss（2026-12-17）

同步内部版本 v1.9.0 + v1.10.0 + v1.11.0，并做了开源适配（不含任何账号数据）。

### 历史媒体消息回补（内部 v1.9.0）

- 新增 `sync_raw_history`：QQ 的文本索引 `group_msg_fts` 根本不存纯图片/视频/语音消息，改为从原始库按群补进消息流。
  每群两条游标（`raw_new_<群号>` 正向追新、`raw_hist_<群号>` 往回补历史），群间轮转、游标落盘可续跑。
  轮询只做正向追新（每轮约 3 秒封顶），往回补历史交给独立入口 `src/backfill_history.py`
  （配 `backfill-history.bat`，默认 30 分钟，可传分钟数，可中断续跑）。
- 只有 `work/config.json` 里 `groups` 列出的群会被回补媒体消息；新加进 `groups` 的群从最新往旧推进。
- 面板启动自检 + 自动换端口：绑定后自己请求自己一次，非 200 就顺延下一个端口（最多 10 个），
  实际端口写 `work/panel_port.txt`；`open-console.bat` 读该文件并等 URL 真的返回后再打开窗口，
  开窗前先关掉指向旧端口的过期应用窗口。
- 新增 `close-console.bat`（调 `src/stop_all.ps1`）一键停净面板、监控、回补与独立窗口。
- 消息总数统计挪到监控进程（每 6 小时后台刷新 `work/funnel_totals.json`），面板不再对百万行级库跑全表 count。
- 前端稳健性：`reqRaw()` 9 秒超时 + GET 重试 2 次（POST 不重试）；CSS 内联进 HTML、静态资源带 mtime 版本戳。

### ComfyUI 一键出图（内部 v1.10.0）

- 每条气泡「复制」旁新增「出图」：把消息正文当提示词，直接 `POST /prompt` 提交给 ComfyUI。
  后端 `src/comfy.py` + 面板 `GET /api/comfy`、`POST /api/comfy/{add,del,node,check,status,send,ping,jobs_clear}`。
- 工作流按 ComfyUI「导出 API」格式存进 `work/comfy/`（复制一份，原文件之后删掉不影响），可加任意多个；
  浏览器「保存」的 `nodes`/`links` 格式在导入时就明确报错，提示改用菜单里的「导出 API」。
- 提示词节点自动挑（沿采样器 positive 连线往上找字面量文本节点，避开负面提示词；有多个时在工作流行头下拉改选并记住）。
- 自动识别旋钮：种子（留空=每次随机，负数随机标记由后端滚数并在结果里回显）、步数、CFG、画幅（字符串枚举）、
  LoRA 权重（`strength_model`/`strength`）；参数表来自 `/object_info`（缓存 10 分钟，并压一份到 `work/comfy/object_schema.json`）。
- 发送后每 2.5 秒查一次状态，行内显示 排队中/生成中/出图完成 并直接显示结果缩略图；
  「最近出图」记在 `work/comfy/jobs.json`（最多 20 条），可重新查结果、清空记录。
- 服务地址：配置项 `comfy_server`，默认 `http://127.0.0.1:8188`；对话框顶部「测在线」（`/system_stats`）与「改地址」。
- 「检查节点」只比对 `/object_info` 报告缺失的自定义节点，不提交任务、不占 GPU。

### 占位图点击下载原图 + 可缩放原图查看器（内部 v1.11.0）

- 「图片未缓存」占位图改为可点：点一下先重查本地（含补扫最近一个月 QQ 图片目录），仍然没有就**只为这一张**联网尝试：
  1) QQ 图床匿名直链 `https://gchat.qpic.cn/gchatpic_new/0/0-0-<MD5大写>/0`；
  2) 匿名直链被拒（400/404）时，从原始元素取 `spec=0` 原图地址（`multimedia.nt.qq.com.cn/download?...&fileid=...`），
     再用 `OpenProcess(PROCESS_VM_READ)` + `ReadProcessMemory` **只读**扫描 QQ 主进程私有可写内存，提取当前登录会话的
     `rkey` 凭证（不注入、不写目标进程内存、不落盘），带 `&rkey=` 并发试下载；rkey 在面板进程内缓存 1 小时复用。
  内容必须同时通过 MD5 与字节数校验才入库（`work/media/<hash前2位>/<hash><ext>`，同 MD5 的 `msg_media` 行全部回填）。
- 两条路都不行时弹出「这张图暂时下载不了」并写明原因（匿名直链被拒 / QQ 未运行 / 消息地址缺失 各有对应提示）和兜底办法：
  先在 QQ 里打开那条消息点一下图片或「查看原图」，再回来点一次占位图（会先重查本地缓存），或等下一轮自动回补；
  失败后占位文案变「点击重试」。
- **自动回补仍纯本地、绝不联网**；只有你手动点击某一张占位图时，才为这一张发请求。
- 原图查看器支持缩放与平移：`+ 放大` / `− 缩小`（×1.25）、滚轮（×1.16，以指针为中心）、按住拖动、
  适应窗口、1:1、双击（适应窗口 ↔ 2x），右上角实时百分比，范围 5%–1600%；消息流缩略图、图片墙、文件列表共用。
- 面板 `POST /api/media/fetch`（body：`{rowid, idx}`），前端请求超时放宽到 60 秒以容纳首次 rkey 扫描。

### 界面与体验（内部 v1.10.0 同批）

- 侧栏会话列表按签名比对，数据没变不再每 15 秒全量重建（保留滚动位置）。
- 群消息流单群视图不再重复显示群名；不足一页直接显示「没有更多了」。
- 图片墙「加载更多」只追加新一批，已显示图片不重建、不闪烁。
- 运行日志新增「刷新」与「只看异常」；运行状态新增「刷新」、缺失值显示 `—`。
- 监控规则新增群搜索与「只看已选」；单群覆盖下拉只列当前监控群。
- 本机 API 文档修正 `/api/stream` 参数示例并补列端点；修掉「试一下」首点只隐藏不发请求。
- CT-Agent 助手回复按迷你 Markdown 渲染（标题/粗体/行内代码/代码块/列表/引用/表格/链接），全部 DOM 节点拼装不拼 HTML。

### 开源适配与测试

- `src/comfy.py`、`src/panel.py`、`src/webui/app.js`、`src/test_core.py` 里作者内网 ComfyUI 地址一律改为本机默认 `http://127.0.0.1:8188`；
  `DEFAULT` 新增 `"comfy_server": ""`。
- 新增脚本 `backfill-history.bat`、`close-console.bat`（ASCII 文件名）；`open-console.bat` 支持 `work/panel_port.txt`。
- `src/test_core.py` 增至 **84 项**，全部离线通过。其中 3 个原始库历史回补用例在开源版额外 patch `msg_media.RAW_DB`
  （开源包不带 `work/enc_nt_msg.db` 快照，不 patch 会走「原始库不存在」提前返回）。

## v1.1.0-oss（2026-12-08）

### 图片显示能力

- 图片匹配从「只按消息当月±1 猜文件名」扩到四条通道：全月份文件名索引、消息里的发送侧文件名、
  内容 MD5 指纹兜底（字节数一致才算哈希并缓存结果），以及原有的 QQ 媒体索引本地路径。
  作者机器实测：近 20 天图片消息可显示率 41% → 45%，一次全量重匹配补回 2,597 行。
- 新增 `resolve_backlog`：每轮最多 120 条 / 1.5 秒预算，把 2 天以外的老消息也重新匹配。
  此前只有 2 天内的消息会被重试，导致「用户在 QQ 里点开过、文件早已落盘，面板仍长期显示占位」。
- 新增 `relink_media`：`media` 表里路径为空、字节其实还在磁盘上的记录，按 MD5 重新指回并补硬链。
  作者机器一次补回 4,960 张（2.2 秒），原先图片墙与消息气泡里的「原图加载失败」随之消失。
- 未缓存图片的提示改为可行动说明：写明是本机 QQ 尚未下载、本工具不联网补图、在 QQ 里打开过会自动显示。

### 性能与响应

- `sync_raw_messages` 的原始库回读加 8 秒预算封顶，积压时不再把单轮拖到几十秒、饿死面板请求。
- GB 级主库整拷改为 8MB 分片 + 每片让出 IO 队列：作者机器 4.88GB 从约 6 分钟降到 **65.5 秒**，
  拷贝期间面板接口最慢 0.97 秒（此前 20 秒超时）。
- 顶栏在重建快照时显示「重建 xxx 快照 34%」，长活期间不再是看起来像死掉。
- 消息气泡右上角新增「复制」；顶栏改为「最新消息 / 采集耗时」；消息流 5 秒增量刷新。

### 测试

- `src/test_core.py` 增至 54 项：新增发送侧文件名命中、内容 MD5 兜底且不误判、补图冷却分页、
  媒体回链、限速拷贝与进度上报五类用例；全部通过。

## v1.0.0-oss（开源首发，2026-12-02）

### 去个人化

- 新增 `src/qq_paths.py`：QQ `nt_qq` 目录改为「环境变量 `QQ_NT_QQ_DIR` → 配置 `qq_root` → 自动探测」，
  移除代码中写死的账号目录（含 QQ 号）。
- `src/rules.py` 默认值去个人化：`groups` 改为空列表、`own_uin` 改为 `0`、新增 `qq_root` 字段。
- 默认模型地址由作者内网 llama.cpp 改为 `http://127.0.0.1:8000/v1`，缺省模型名改为 `local-model`；
  日志与界面提示不再出现内网 IP。
- ffmpeg 路径改为 `shutil.which("ffmpeg")` → 环境变量 `QQ_FFMPEG`，不再回退到作者的 `D:\ffmpeg`。
- 面板「设置 → 数据解密」新增 QQ 数据目录卡片：显示当前生效路径、`nt_db` 与索引库是否存在，
  支持浏览、手填、一键采用自动探测结果（新增 `GET /api/qq_dir`）。
- 监控启动前置校验：没选群或没定位到 QQ 目录时直接打印中文原因并退出，不再静默空转。
- 图片索引扩展：除 `nt_data\Pic` 外，同时索引 `nt_data\Emoji\emoji-recv`（表情类图片消息常落这里）。
- 图片查找覆盖消息月份的相邻月份，避免跨月存储导致匹配不到。
- 移除只在作者机器上可跑的开发脚本 `src/test_copy.py`、`src/voice_smoke.py`。
- 启动脚本 `QQ消息台.bat` 改名 `open-console.bat`；文档全部重写，删除真实群名、聊天原文与截图。
- 新增 `requirements.txt`、`LICENSE`（MIT）、`.gitignore`（严格排除 `work/`）。

### 随包带入的内部版本改动（v1.7.0 之后）

- 每条群消息右上角新增「复制」按钮，直接复制该条完整原文；纯媒体无文本时置灰。
- 修复「运行状态显示已停止」：媒体索引积压时不再在首轮读整图算哈希；
  改为 QQ 内容 MD5 快速去重 + 媒体游标每轮限行限时 + 采集开始与异常时的状态心跳。
- 采集与打分解耦：模型打分移到独立线程，主循环继续采集；状态新增 `scoring` 阶段。
- 补媒体改为按已知消息 ID 直取原始元素，不再每轮扫描各群索引页；
  失败的消息记入 `media_retry` 做 6 小时重试节流。
- 为 `msg(code, ts)` 建复合索引，媒体补全查询不再扫全表。
- 群消息流每 5 秒增量刷新（新增 `GET /api/stream?after=` 参数），只在页面停在顶部时插入新消息。
- 顶栏把含义模糊的「数据落后」改为「最新消息（多久前）」并新增「采集耗时」。
- SQLCipher 坏页以 `MemoryError` 抛出时按坏行/坏群跳过，并记入 `raw_skipped_groups`。
- 监控进程设为 Windows `BelowNormal` 优先级，两次采集至少间隔 2 秒。
- 快照查询统一只读打开，关闭连接不再触发自动 checkpoint。
- 精品/收藏每页 50 条、日志最近 60 轮、图片墙首批 8 张，降低主线程渲染压力。
- 测试增至 49 项，全部离线运行。

## 内部版本历史（要点）

| 版本 | 主要内容 |
|---|---|
| v1.1.0 | 首个完整版本：只读监控链路 + 仿 CipherTalk 面板 + CT-Agent 流式对话 + MCP/Skills + 插件系统 + 图片墙 |
| v1.2.0 | CT-Agent 多会话（历史抽屉、改名、删除、导出 Markdown）、输入卡控件补齐、深链 |
| v1.3.x | 附件与文件夹引入、会话工作目录、审批策略；修保存配置字段白名单漂移 |
| v1.4.x | AI 接入重做（多供应商、Anthropic 协议、导出默认抹 Key）、审批条、消息流接入本机图片 |
| v1.5.x | 收藏/已读/标签/备注/反馈、桌面通知、单群覆盖规则、语音转文字、报表与诊断、性能与索引优化 |
| v1.6.0 | 采集改为事件驱动（目录监听 + 防抖 + 签名兜底），4.8GB 级原始库退出常驻链路，持久快照 WAL 增量 |
| v1.7.0 | 缓存位置可配置、原始消息 WAL 增量补图、状态心跳与性能修复、应用图标 |
| v1.8.0 | 图片匹配三层（全月份索引、发送侧文件名、内容 MD5 兜底）、`resolve_backlog` 分批补图、`relink_media` 媒体回链、8MB 分片拷贝、气泡「复制」 |
| v1.9.0 | `sync_raw_history` 从原始库回补纯媒体消息（游标续跑）+ `backfill_history.py` 独立入口；轮询与历史回补解耦；面板启动自检+自动换端口写 `panel_port.txt`；消息总数统计挪到监控进程；`stop_all.ps1` 一键停净；前端 GET 重试与静态资源版本戳 |
| v1.10.0 | ComfyUI 一键出图（`src/comfy.py`、`/api/comfy/*`、气泡「出图」按钮、工作流/旋钮/种子/LoRA/在线探测/出图记录）；消息台视图优化（侧栏签名重建、群名隐藏、图片墙增量、日志只看异常、状态页空值、群搜索、API 文档、CT-Agent Markdown） |
| v1.11.0 | 占位图点击下载原图（`POST /api/media/fetch`：本地重查 → 匿名直链 → 只读扫 QQ 主进程内存取 rkey 走 NT 原图地址，MD5+字节数双校验入库）；可缩放原图查看器（5%–1600%） |
| v1.11.1 | 启动清理抽成 `prune_expired_candidates()`（出错只打印并回滚、继续启动）；`run_monitor.bat` 超过 50 MB 把 `monitor_out.log` 轮转为 `monitor_out.old.log` |
| v1.12.0 | 去掉本地 HTTP 网页面板，改「Python 引擎 + PySide6 原生桌面壳」：`qqmon://` 自定义协议进程内路由、SSE 分块回写、原生对话框/通知小窗、`QLockFile` 单实例，全程不监听端口 |
| v1.13.0 | 新图片自动下载原图（设置 →「图片自动下载」，默认关闭）：仅监控群、仅开启后的新图、每张最多一次、默认 3 秒/张、失败不自动重试；`auto_fetch_images/interval/since` 三键、`auto_fetch_attempt` 表、`qq-autofetch` 后台线程 |
