## [1.23.40] — 2026-12-14

### 问题
- 用户报「「生成短文」的回调问题仍然存在」（2026-12-14）。复核当前源码后确认：1.23.38/1.23.39 的回调修复都在，且页面逻辑上已不存在"生成短文冲掉导出结果"的路径。
- 真正的根因是**用户一直在看旧进程的页面**：`127.0.0.1:8765` 上运行的是 08:46 启动的 1.23.37 旧进程（`/api/state` 返回 `version=1.23.37`），它服务的页面没有 `syncPickButtons()`、`uiGen`、`exportedStatusText` 等新代码；用户只是刷新旧标签页，浏览器拿到的仍是旧页面，看起来就像"修复没生效"。
- 启动器原本只在**新启动**时用 `plan_start()` 拦截"同版本/旧版本"进程；对一个已经跑着的旧进程，不重启服务就没有任何提示。

### 改动
- `pulse/console/media_console.py`：
  - 新增 `_read_disk_version(project_root)`：读仓库 `pyproject.toml` 的版本号；
  - `state()` 增加 `code_version`（磁盘版本）与 `stale_code`（磁盘版本与运行中 `pulse.__version__` 不一致）；
  - 页面顶部新增 `#code-stale` 红色横幅：检测到过期代码时提示"控制台代码已更新到 X，当前窗口运行的还是 vY：请关闭这个控制台窗口后重新启动，再刷新本页"。
- `pulse/console/tests/test_media_console.py`：新增 3 项测试——磁盘版本必须与 package 版本一致；磁盘版本更新时 `state()` 给出 `stale_code=True`；页面必须渲染该横幅并读取 `stale_code`。

### 验证
- 控制台 209 项全绿；页面内嵌 JS 通过 `node --check`；全仓 1071 项全绿。
- 复现与确认：旧进程 `/api/state` 的 `version` 为 1.23.37、页面不含 `uiGen`；新版本页面含 `uiGen` 与 `#code-stale`，重启后 `/api/state` 返回 `stale_code=false`。

---

## [1.23.39] — 2026-12-14

### 问题
- 控制台仍有一类"异步响应/状态刷新覆盖用户刚写入内容"的缺陷（2026-12-14 用户要求复查同类问题）：
  1. 每次操作后都会调 `refresh()`，它重建语言下拉并把"正文语言"重置为跟随平台默认、双语两段重置为 en/zh，用户的选择被悄悄冲掉；
  2. 打开素材 B 时，素材 A 迟到的 `/api/asset` 响应会覆盖 B 的编辑框与描述，之后保存会把 A 的内容存到 B；
  3. 换图后，上一张图的 `/api/describe` 结果（含视觉凭据）仍会写进当前上传表单；
  4. 生成短文期间重新召回，旧请求的结果会回写新一批素材的面板并成为导出时的短文；
  5. 连点召回/导出/视觉自检会重复提交，乱序响应可能让旧结果覆盖最新结果；
  6. 换平台后，旧平台的召回规则读取响应会覆盖当前平台的规则表单。

### 改动
- `pulse/console/media_console.py`：引入 `uiGen` 令牌（refresh / editor / describe / caption / recall / rules / vision / export），异步回调只认自己那一代令牌；`applyCaptionLanguages` 保留用户已选语言与双语段位；打开编辑器、打开规则面板的读取加令牌；`describeFile` 每次选图取新令牌，旧查重/识别结果作废；短文请求绑定发起时的召回批次，重新召回即作废在途短文；导出、短文、视觉自检按钮在请求期间禁用，避免重复提交。
- `pulse/console/tests/test_media_console.py`：新增 8 项守护测试，逐一锁定上述令牌、选择保留与在途禁用。

### 验证
- 反向验证：新增断言在 `2208586`（1.23.38，含缺陷实现）上均不成立。
- 控制台 206 项全绿；页面内嵌 JS 通过 `node --check`；全仓 1068 项全绿。

---

## [1.23.38] — 2026-12-14

### 问题
- 控制台"导出 → 生成短文"会回退状态（2026-12-14 用户报障，附截图）：先点「导出选中的素材」，状态栏显示"已导出 N 个文件到 …"；再点「按该平台模式生成短文」，生成结束（可能要等较久）时页面调 `syncPickState()`，把状态栏改回"已勾选 7 / 8 张素材（按位次顺序导出…）"，看起来像导出被撤销、页面退回导出前的状态。

### 改动
- `pulse/console/media_console.py`：把 `syncPickState()` 拆成「按钮状态刷新 `syncPickButtons()`」+「状态栏文案」两段；导出成功时记住结果文案、样式类与当时的勾选集合签名；勾选集合没变时一律恢复导出结果，只有勾选真的变了才显示"已勾选…"。生成短文结束只调 `syncPickButtons()`，不再重写导出状态栏。
- `pulse/console/tests/test_media_console.py`：新增 2 项守护测试——生成短文成功路径不得调用 `syncPickState()`；导出结果与勾选签名必须被记住、勾选未变时 `syncPickState()` 必须恢复导出提示。

### 验证
- 反向验证：上述断言在 `b0802c2`（含该 BUG 的旧实现）上均不成立（旧页面没有 `syncPickButtons()`、也不记录导出状态）。
- 全仓 **1060 项全绿**（媒体 272、控制台 198）；页面内嵌 JS 通过 `node --check`。

---

## [1.23.37] — 2026-12-13

### 问题
- V1.23.36 的抽帧修复**没有测试保护**：当时 6 项红是因为用例真的调了 ffmpeg、撞上本机 ffmpeg 对 `%TEMP%`（C: 盘）没有写权限。若有人把实现改回"ffmpeg 写临时 JPEG"，这台机器会红、别人机器仍是绿的——缺陷靠环境发现，不靠测试发现。

### 改动
- `pulse/services/media/tests/test_video.py` 新增 2 项与环境无关的守护测试：
  - `test_extract_frames_pipes_frames_to_stdout`：用假 `subprocess` 断言命令行必须是 `-f image2pipe -vcodec mjpeg -`、结尾是 stdout、不带 `-y`、没有任何 `.jpg` 目标文件；
  - `test_extract_frames_does_not_need_writable_temp_dir`：把模块级 `tempfile` 换成"一碰就炸"的替身，抽帧仍必须成功——任何机器上只要实现回退到临时文件就红。
- 反向验证：临时切回 `b0802c2` 的旧实现，两项守护测试均失败；恢复后全绿。

### 验证
- 全仓 1058 项全绿（媒体域 272）；视频链路不再依赖 `%TEMP%` 可写。

---

## [1.23.36] — 2026-12-13

### 问题
- 视频抽帧把 JPEG 落到系统 `%TEMP%`：部分 Windows 机器上 ffmpeg 子进程没有该目录的写权限（`Could not open file ... I/O error`），而 Python 进程本身能写，于是 `pytest -q` 出现 6 项红（`test_video.py` 3 项、`test_media_console.py` 视频链路 3 项），控制台视频上传/识别在这类机器上也无法工作。

### 改动
- `pulse/services/media/video.py`：`extract_frames()` 改为 `-f image2pipe -vcodec mjpeg -` 直接读 stdout 取静帧，不再创建临时 JPEG 文件；按 `FF D8` 头校验结果。`extract_frames_from_bytes()` 仍落一次临时输入文件（ffmpeg 读该目录正常）。

### 验证
- 直接 `& .\.venv\Scripts\python.exe -m pytest -q`（不设 TEMP 覆盖）→ **1056 项全绿、0 xfail**；此前 6 项红的用例单独跑 15 项全绿。

---
## [1.23.35] — 2026-12-05

### 问题
- 控制台启动器：`pick_port()` 写了却从未被调用，而 `ThreadingHTTPServer` 默认 `allow_reuse_address`，Windows 上第二个实例可以和第一个同时监听 8765，页面命中哪个全看运气（P3-LAUNCH-1）。
- "切回已打开的浏览器"只认 Edge/Firefox 标题，Chrome/Brave 永远切不到前台；`SetForegroundWindow` 的返回值被丢弃，失败也当成功（P3-LAUNCH-2）。
- `--host ::1` 拼出 `http://::1:8765/` 这种非法 URL；非法 `--host` 一路走到 `create_server` 才抛 `ValueError`，堆栈直接糊在启动窗口里；探活没捕 `http.client.HTTPException`，坏状态行会冒泡（P3-LAUNCH-3）。
- 媒体元数据：PNG/WebP 剥元数据时把方向标记（eXIf/EXIF）一起删了，手机竖拍图会横竖颠倒；扩展 XMP（`xmp/extension/`，常带 GPS）没被删除，却报告"已剥离"（P3-META-1）。
- `00_` 开头的真实素材描述被当成汇总索引跳过，素材在控制台里"隐形"；`.mkv/.webm` 在索引统计里被计成图片（P3-META-2）。
- 编辑一条没有 `license_status` 的老素材，会把它洗成"自有素材已登记"（`LEGACY_LICENSE_STATUS="owned"` 被写进头部），来源未登记的标记随之消失（P3-META-3）。

### 改动
- `pulse/console/launcher.py`：`_open_server` 在 bind 前调用 `pick_port()`；`_focus_window` 以 `SetForegroundWindow` 返回值与 `GetForegroundWindow()` 判定成功，失败时 `BringWindowToTop` 兜底；浏览器窗口匹配除"和另外/用户配置"外也认 `BROWSER_TITLE_MARKS`（单标签页的 Chrome/Brave）；`build_url`/探活对 IPv6 加方括号；探活补捕 `http.client.HTTPException`；`run()` 在启动前校验 `--host`，非法时给中文提示并返回 2。
- `pulse/services/media/metadata.py`：JPEG 同时识别 `xap/` 与 `xmp/` 两类 XMP（扩展 XMP 里的 GPS 计入告警）；PNG/WebP 删除 eXIf/EXIF 后重新写入只含 Orientation 的最小 TIFF（PNG 插在 IHDR 之后，WebP 插在 VP8X 之后并置回 0x08 标记）。
- `pulse/services/media/catalog.py`：先解析头部，只有"没有 `source_file` 的 `00_` 文件"才当汇总索引跳过。
- `pulse/services/media/ingest.py`：索引统计按 `ALLOWED_VIDEO_SUFFIXES` 判视频；`_provenance` 只在头部已登记（或登记表确认）时返回许可状态，`_render_description` 的 `license_status`/`authorization`/`uploaded_by` 非空才写；编辑/移动老素材不再伪造登记。
- 新增 15 项回归测试：`test_metadata.py` 3 项、`test_ingest.py` 2 项、`test_catalog.py` 1 项、`test_launcher.py` 9 项。

### 验证
- 全仓 **1056 项全绿、0 xfail**（1.23.34 为 1041）；媒体域 270 项、控制台域 196 项。

---
## [1.23.34] — 2026-12-04

### 问题
- Reddit 变体不生成 `title`：`title` 只在 video 模板下填充，而契约要求 Reddit 必填标题，队列生成的 Reddit 变体在 `assert_valid()` 处直接失败（P2-CONTENT-1）。
- 生成失败会留下 `status=draft, fields={}` 的空变体：`create_variant` 早于契约校验，审批台可见脏数据，重试再产生重复（P2-CONTENT-2）。
- 队列消费不幂等：同一 brief+平台重复投递会新建变体；重复提交同一 brief 会把 token 预算账本清零；`self_review` 统计全库变体而非本 brief；`charge` 早于契约校验，配置错误也烧预算（P2-CONTENT-3）。
- 视频走图片的 20MB 上限：`MAX_VIDEO_BYTES` 定义了却从未使用，素材库现有视频被拒（P2-MEDIA-1）。
- 视觉模型返回 `null`/数组时被包装成 `summary="None"`；chat 模式截断检测不到；`keywords` 是字符串时被按字符拆开；3xx 被当成成功（P2-DESCRIBE-1）。
- 文案禁用语只挡 `"leading manufacturer"`，裸 `leading` 可绕过；VK 俄中双语拆分依赖拉丁字母，俄文段永不拆分；两段语言互换、缺首条评论都静默通过（P2-CAPTION-1）。
- 描述头部关键词未转义，`1/2"` 这种英寸符号会把整行 YAML 写坏；视频描述标题仍写"图片描述"；元数据剥离失败原因被丢弃，目录里看不出"为什么没剥掉"（P2-INGEST-1）。

### 改动
- `pulse/services/content/generator.py`：Reddit 也生成 title；先 `build_unified_post` 校验再 `charge`、再落库；同 source+platform 复用既有变体并只补字段/素材；`submit_brief` 用 `setdefault` 建 Router；`self_review` 只统计本 brief 的变体；manual media 时不再谎报缺位次素材。
- `pulse/services/media/describe.py`：非 JSON 对象直接报错并带截断信息；chat 模式 `finish_reason=length` 视为截断；双模式重试分别使用正确的预算字段并放大；字符串 keywords 按分隔符切分；只把 2xx 当成功。
- `pulse/services/media/captions.py`：禁用语补裸 `leading`；双语拆分改按字形判断（ru→西里尔、zh→汉字、en→拉丁），段序写反时自动重排并告警；缺首条评论时记为检查失败；`escalated_budget` 在配置已超上限时不再缩水。
- `pulse/services/media/ingest.py`：PSD/视频分别走 `MAX_PSD_BYTES`/`MAX_VIDEO_BYTES`；关键词与 `metadata_note` 按双引号标量转义；视频描述标题用 `content_type`；`MediaAsset.metadata_note` 落盘并在目录里可见；`update_asset`/`move_asset` 保留剥离备注。
- `pulse/services/media/catalog.py`：`MediaAsset.metadata_note` 字段；解析头部支持 `\"` / `\\` 反向转义，关键词可无损回读。
- 新增 18 项回归测试：内容域 5 项、`test_describe.py` 5 项、`test_captions.py` 4 项、`test_ingest.py` 4 项。

### 验证
- 全仓 **1041 项全绿、0 xfail**（1.23.33 为 1023）；内容域 92 项、媒体域 264 项。
- 说明：YouTube 仍要求调用方人工提供视频素材（媒体库契约只覆盖 linkedin/facebook/tiktok/vk 四个平台的位次口径），本次不改契约；`00_` 前缀素材、PNG/WebP 方向信息、XMP 扩展段等未修项留在 TASKS 的已知缺口里。

---

## [1.23.33] — 2026-12-04

### 问题
- 人工重投（`retry_job`）只把任务重新投递，排期记录仍停在 `failed`：平台已经发出，任务板与排期列表却永远显示失败（A6 审计 P1-SCHED-1）。
- 接口层 `post_brief` 先落库、后逐平台校验绑定：第二个平台缺 binding 时，第一个变体已经写入，留下半成品（P1-API-1）。
- `post_variant_schedule` 先建排期、后取 `post`：取详情失败会留下无人认领的 `pending` 排期；也不校验账号平台归属，LinkedIn 文案可以排到 YouTube 账号（P1-API-3/4）。
- 读接口把存储故障统一 `except` 成 404，真实故障被伪装成"不存在"；`ThreadingHTTPServer` 下审批与入队无锁，并发双击会重复入队（P1-API-6）。
- OAuth `state` 用 `oauth_{account}_{时间戳}`，可预测且不落任何会话记录；`client_secret` 从不参与"缺少配置"判断（P1-API-8）。

### 改动
- `pulse/services/scheduler/dispatcher.py`：`retry_job` 改走 `_submit_guarded`，提交成功后把 `failed` 排期回滚为 `scheduled`；新增 `account_snapshot()` 供接口层查询账号平台而不触发熔断。
- `pulse/api/app.py`：`handle()` 全程持 `RLock` 串行化；`post_brief` 先解析全部平台绑定再生成；`post_variant_schedule` 改为先取 post/账号、校验平台归属，入队失败自动回滚排期；读接口只捕 `ContentNotFoundError` 转 404；OAuth 改为 `secrets.token_urlsafe(32)` 并写入 `_oauth_sessions`，`client_secret` 纳入 `missing`。
- `pulse/api/approvals.py`：`_variant()` 只捕获 `ContentNotFoundError`，存储故障回到 500。
- 新增 11 项回归测试：`pulse/services/scheduler/tests/test_retry_reopen_schedule.py` 3 项、`pulse/api/tests/test_p1_consistency.py` 8 项。

### 验证
- 全仓 **1023 项全绿、0 xfail**（1.23.32 为 1012）。

## [1.23.32] — 2026-12-04

### 问题
- 调度器对在飞任务先投递、后校验：重排/立即发布遇到 `publishing` 排期必然抛 `InvalidTransition`，但新消息已经进队列，可能双发（A6 审计 F-01/F-02）。
- 配额 `reserve()` 在限流检查之前扣减且没有退回入口：冷却期点"发布"会把 YouTube 每日配额白烧光；队列提交失败还会留下永不消费的 `queued` 孤儿（F-03/F-11）。
- `mark_dispatching` 读改写无 CAS：同一任务的两条 dispatch 消息（重投/visibility_timeout）能同时通过，同帖双发（F-04）。
- 发布网关 `claim()` 对已存在 `unified_post_id` 恒返回 False 且没有重开入口，可重试错误（429/5xx）实际永不重发；`attempts` 从不递增，退避与 `max_attempts` 形同虚设；异步回执轮询遇可重试错误落 `retrying` 后再无收敛入口（F-06/F-07）。
- 审批接口的 `is_admin` 直接取自请求体，本机任意脚本可自封管理员绕过合规硬拦截；吊销凭据调 `suspend_account()` 漏传必填 `status`，`TypeError` 被吞后返回 `suspended_jobs=-1`，账号待发任务不熔断（F-13/F-14）。

### 改动
- `pulse/services/scheduler/dispatcher.py`：重排/立即发布先做在飞快照（`_reject_if_in_flight`），在飞任务直接 `InvalidSchedule`，不再先投后炸；新增 `_preflight`/`_refund`/`_submit_guarded`，限流拒绝、重复 claim、队列提交失败都会退回预扣配额，提交失败的任务落 `failed` 而不是孤儿 `queued`；`mark_dispatching` 改为 CAS（`JobStore.claim_dispatch`），状态不在 `queued/retrying` 时返回 None。
- `pulse/services/scheduler/quota.py` 新增 `QuotaLedger.refund()`；`pulse/services/scheduler/store.py` 新增 `JobStore.claim_dispatch()`；`pulse/services/scheduler/tasks.py` 抢不到 CAS 的重复消息直接跳过、不再调网关。
- `pulse/services/publish/store.py` 新增 `PublishStore.reopen_retry()`：只有状态 `retrying` 且已过退避窗口才重开（attempts+1），窗口内重投仍按幂等跳过；`pulse/services/publish/gateway.py` 用它真正重发，`finalize()` 遇到可重试错误保持 `pending_finalize` 等下一轮，而不是落入永久短路。
- `pulse/api/app.py`：管理员改由服务端白名单 `PULSE_ADMIN_ACTORS`（`is_admin_actor()`）判定，请求体里的 `is_admin` 一律忽略；吊销凭据显式传 `status="paused"` 并以 `cancelled_jobs` 作为 `suspended_jobs`。
- 新增 12 项回归测试：`pulse/services/scheduler/tests/test_p0_hardening.py` 6 项、`pulse/services/publish/tests/test_retry_reopen.py` 4 项、`pulse/api/tests/test_approvals.py` 1 项、`pulse/api/tests/test_endpoints.py` 1 项。

### 验证
- 全仓 **1012 项全绿、0 xfail**（1.23.31 为 1000）。
## [1.23.31] — 2026-12-04

### 问题
- 版本声明漂移：`README.md` 仍写 V1.22.0，`pulse/tasks/TASKS.md` 仍写 V1.21.0 / 790 项，与代码的 1.23.30 / 996 项不符；README 目录表把 media / console 写成 161 / 87 项，其余域仍标"尚未开工"。
- `pulse/contracts/MEDIA_LIBRARY.md` 页眉写 v1.7.2、标题写 v1.7.3，自相矛盾。
- `AGENTS.md` 写"各域尚无代码"、测试基线 354 项，均为过期快照。
- 版本守护只校验三处版本号，README / TASKS / 契约的漂移不会被拦住。

### 改动
- README、TASKS、AGENTS、MEDIA_LIBRARY 页眉全部追平到 1.23.31（媒体库契约 v1.7.3），分域测试数改为 2026-12-04 实测。
- `pulse/shared/tests/test_release_version.py` 由 5 项扩到 9 项：新增 README 版本、TASKS 版本、README 与契约交叉一致、媒体库契约页眉与标题一致四项断言。

### 验证
- `pulse/shared/tests/` 30 项全绿；全仓 **1000 项全绿、0 xfail**（1.23.30 为 996）。

## [1.23.30] — 2026-12-04

### 控制台共享状态加锁；服务拒绝误绑 0.0.0.0；快捷方式转义单引号；台账不再跟着工作目录跑

**问题**

- `ThreadingHTTPServer` 下同一个 `MediaConsoleApp` 被多个请求线程同时使用，素材清单缓存
  （`_assets_cache`）、品类目录和视觉识别凭据字典都是读-改-写：重扫/清空缓存时另一个线程
  会把 `None` 当列表用（实测 `TypeError: 'NoneType' object is not iterable`）；签发凭据与
  清理过期凭据并发时，会在迭代字典的过程中改大小。
- `create_server()` 与 `PulseHttpServer` 对 `--host 0.0.0.0` 毫无阻拦，一次手滑就把素材库、
  审批台和磁盘路径暴露给整个局域网。
- 桌面快捷方式命令把路径直接塞进 PowerShell 单引号字符串：路径或名字里带一个 `'`
  就能截断字面量，后半段被当成命令执行。
- `build_service_app()` 默认把审核台账写到相对路径 `.pulse/`，换个工作目录启动就"丢"了
  历史审核记录。

**改动**

- `MediaConsoleApp` 新增 `_state_lock`（`RLock`），`assets()`、`refresh_catalog()`、`catalog`
  与签发/清理/校验识别凭据全部纳入；`_purge_expired_tickets()` 自带锁，任何线程都能安全调用。
- `pulse/api/http_server.py` 新增 `is_loopback_bind()` / `ensure_local_bind()`：只允许绑回环名
  或回环 IP，绑 `0.0.0.0`、局域网 IP、空 host 一律 `ValueError`；确需对局域网开放必须显式
  设置 `PULSE_ALLOW_REMOTE_BIND=1`。控制台 `create_server()` 与 `PulseHttpServer` 都走这道闸门。
- `launcher.py` 新增 `_ps_literal()`（PowerShell 单引号转义，`'` → `''`），
  TargetPath / WorkingDirectory / 快捷方式名全部改走它。
- `pulse/api/wiring.py` 新增 `default_data_dir()`：`PULSE_DATA_DIR` > 源码仓库根 > 当前目录；
  审核台账默认落 `default_data_dir()/publish_review.sqlite3`，显式传入的 `review_ledger_path`
  仍然优先。

**验证**

- 新增 10 项测试（缓存并发读写、凭据并发签发/清理、拒绝绑 0.0.0.0、opt-in 放行、单引号转义、
  数据目录优先级与显式路径优先）；全仓 996 项全绿（1.23.29 为 986）。

## [1.23.29] — 2026-12-04

### 控制台拒绝跨站写入与 DNS 重绑定；复核不再默认「自有素材」；冷却台账跟着素材走

**问题**

- 控制台页面把 `asset_id`、文件名直接拼进 `onclick=` 和单引号属性，而 `esc()`
  只转义 `& < >`：素材名里带一个单引号就能注入脚本（存储型 XSS）。
- 两个 HTTP 服务都无条件下发 `Access-Control-Allow-Origin: *`，写接口也不校验
  `Origin` / `Host`：任意网页都能读本机控制台返回的素材清单与磁盘路径；
  DNS 重绑定还能让恶意页面以为自己在访问本机。
- `MediaReviewEntry.license_status` 默认 `"owned"`：漏登记许可的素材被当成自有素材
  直接放行，FR-5 的许可闸门等于没关。
- 换品类会换 `asset_id`、删除会把素材移走，但 `MediaIngestor` 没有通知召回冷却台账，
  台账里留下指向不存在素材的孤儿记录。

**改动**

- `esc()` 改为同时转义 `& < > " '`；`renderAssets` 的内联 `onclick` 改成
  `data-action` + 事件委托；单引号属性里的值统一走 `att()`。
- `ApiRouteMixin` 新增 `host_allowed()` / `origin_allowed()` / `cors_origin()`：
  Host 只接受回环名或 IP 字面量且端口必须是本服务端口；写请求 Origin 必须同源；
  CORS 改为回显同源 Origin（不再有 `*`），跨站预检直接 403；控制台 POST 增加
  `MAX_POST_BYTES`（256 MB）传输层上限，超限回 413 且不读 body。
- `MediaReviewEntry.license_status` 默认改为 `""`，未登记由 `assess_publish` 拦下。
- `MediaIngestor` 增加可选 `ledger=`：`move_asset` 换 id 时 `rename_asset`，
  `delete_asset` 时 `forget`；控制台改为把台账交给 ingestor，删掉应用层重复调用。

**验证**

- 新增 12 项测试（跨站写入 / 伪造 Host / 同源 CORS 回显 / 超大 body、API 层同类四条、
  复核默认值回归、冷却记录随换品类改挂、随删除清理、无台账时仍可移动删除）；
  全仓 986 项全绿（1.23.28 为 974）。

## [1.23.28] — 2026-12-04

### 入库先查冲突再落盘；品类名禁止路径穿越；VK 双语默认俄中

**问题**

- 入库同名文件时先删旧图、再查描述是否已存在：描述检查失败时旧图已经被覆盖，
  等于静默丢了素材。
- `process` / `sub_process` 直接拼进目标路径，前端传 `../..` 或带分隔符的
  「品类名」就能把文件写到素材库之外。
- VK 是唯一俄语平台，但双语帖不显式指定语言对时按「非中文即英中」兜底，
  生成的是英语 + 中文，与 MEDIA_LIBRARY 契约 §2.11「俄语，另存中文母版」冲突。

### 改动

- `add_media` 先检查目标图片与描述是否已存在，存在就抛 `DuplicateMediaError`，
  不再「先写入再报错」。
- 新增 `_path_part()`：品类名只能是目录名，`.`/`..`、首尾空格点、含 `<>:"/\|?*`
  或控制字符一律拒绝；`add_media` 与 `move_asset` 都走它。
- 双语默认语言对改为「zh → 中英、ru → 俄中、其余 → 英中」。

### 验证

- 新增 7 项测试（同名照片不覆盖、5 组路径穿越参数、VK 双语默认俄中）；
  全仓 974 项全绿（1.23.27 为 967）。

## [1.23.27] — 2026-12-03

### 双语按段校验长度；短文一律附中文母版

**问题**

- 双语帖的长度是按「两段合并」算的：英文 900 + 俄语 800，单段都在平台上限内，
  界面却报「1762 字符，偏长」，把本来能发的帖子拦下来。
- 双语选「英语 + 俄语」时正文里没有中文，母版留空——审校的人看不懂俄语段，
  也就没人能核对事实有没有写错。

### 改动

- 双语短文的「长度」改成**逐段校验**：校验项直接写「第 1 段 812 字符；第 2 段 640 字符（每段要求 600–1200）」，
  任一段超限才报偏长，两段都合格就通过。
- 提示词要求模型把每段各自控制在平台长度内，不再按合并长度写。
- 所有短文都生成中文母版：双语含中文段时母版即那段中文；不含中文（英+俄、俄+英）时
  额外给一版中文 `text_zh`；单语英文/俄语保持原有母版要求。
- 素材库控制台的「中文母版」输入区在非中文正文时始终显示并带提示；
  审批台的中文母版同样补齐（VK 俄语草稿也带中文对照）。

### 验证

- 新增 2 项测试（双语逐段长度报错、英俄双语仍带中文母版）；
  全仓 967 项全绿（1.23.26 为 965）。

## [1.23.26] — 2026-12-03

### 双语不含中文时不再提示「中文母版缺失」

**问题**

- 双语帖选「英语 + 俄语」时，正文里本来就没有中文，界面仍提示
  「没有中文母版：建议补一份中文对照」，校验项也标红——这是把单语时代的规则套到了双语组合上。

### 改动

- 校验按实际语言判断：双语里含中文段 → 母版即那段中文，直接通过；
  双语里没有中文（如英语 + 俄语）→ 标「本帖不含中文，无需中文母版」，不再告警。
- 素材库控制台生成结果里，「中文母版」输入区在无中文时隐藏，并注明母版可以留空；
  单语英语/俄语仍保留原来的「建议补中文母版」提醒。

### 验证

- 新增 1 项测试（英语 + 俄语双语不要求中文母版、校验项通过）；
  全仓 965 项全绿（1.23.25 为 964）。

## [1.23.25] — 2026-12-03

### 双语可以自选语言

**问题**

- 双语帖固定「中文 + 英文」，可 VK 的俄语读者也需要一段俄语，
  而英文读者 + 俄语读者的组合以前根本拼不出来；VK 甚至被直接拦掉。
- 双语两段的先后顺序也不能选，只能按「正文语言」被动决定。

### 改动

- 媒体控制台勾选「双语帖」后出现两个下拉：第一段语言 + 第二段语言，
  可在英语 / 中文 / 俄语里任选两种（不能相同）；不勾选仍是单段。
- 短文接口 `bilingual` 可搭配 `pair`（如 `["ru", "en"]`）指定顺序；
  VK 不再禁双语，`ru + en` 这类组合可以正常生成。
- 审批台 brief 支持 `bilingual_languages`（如 `["zh", "en"]`），
  草稿按这个顺序拼两段并校验不能是同一种语言。
- 两段语言相同时客户端先拦、服务端再拦，报错文案直接说明怎么改。

### 验证

- 新增 5 项测试（短文任意语言对 2 项、控制台自定义语言对 1 项、内容域顺序 1 项、双语同语言报错 1 项）；
  全仓 964 项全绿（1.23.24 为 959）。

## [1.23.24] — 2026-12-03

### 双语短文（中英同帖）

生成短文时勾选「双语帖」，可以在**同一条帖子**里先写主语言、空一行再写另一种语言，
标签只出现一次——适合 LinkedIn 这类一帖同时覆盖英文与中文读者的场景。

### 问题

- 之前只有「一种语言 + 中文母版」，母版是给内部审校的、不对外发布；
  想发中英双语帖只能手工把两份文案拼起来，长度、标签、折叠位置都没人管。

### 改动

- 短文生成接口新增 `bilingual`：按「正文语言」决定哪段在前（选中文则中文在前，否则英文在前），
  两段各自完整、事实一致；VK 的俄语帖不支持双语（直接报错，避免生成没人能复用的混合文案）。
- 模型漏给第二段时按空行拆分兜底，拆不开就只出单段并提示重试。
- 校验会分别检查两段语言（英文看拉丁字母、中文看汉字），长度按整帖合并后计算。
- 审批台 brief 也支持 `bilingual`：同一帖两段，草稿与母版字段同步更新。

### 验证

- 新增 11 项测试（短文双语 4 项、媒体控制台 3 项、内容域 3 项、审批台页面 1 项）；
  全仓 959 项全绿（1.23.23 为 948）。

## [1.23.23] — 2026-12-03

### 生成短文时可以选择语言

**问题**

- 短文语言是写死的：LinkedIn / Facebook / TikTok 只能出英语，VK 只能出俄语。
  想先出一版中文给业务确认、或者给非英语市场直接出中文稿，都没有入口。
- 审批台的 brief 也只接受英语（`language` 只允许 `en`），下拉里根本没有语言这一项。

**改动**

1. 媒体控制台「生成短文」增加"正文语言"下拉：跟随平台默认 / 英语 / 中文 / 俄语；
   选择随 `/api/caption` 传给生成器，提示词、语言校验、中文母版规则都按所选语言走
   （选中文时正文即母版，不再要求另附 `text_zh`）。
2. 短文语言校验从"只看平台"改为"看所选语言"：俄语查西里尔字母、中文查汉字；
   选不了的语言直接 400，错误信息列出可选值。
3. 审批台 brief 表单增加"正文语言"下拉（英语/中文，VK 固定俄语）；
   内容域 `SUPPORTED_LANGUAGES` 放开到 `en`/`zh`，生成提示词按 brief 语言要求正文，
   变体 `Caption.lang` 跟随 brief（VK 仍为 `ru`）。
4. 演示文案桩补了五个平台的中文骨架，选中文时草稿就是中文，不再是"选了中文还是英文稿"。

**验证**：新增 `pulse/services/media/tests/test_captions.py` 语言用例 5 项、
控制台短文语言 3 项、内容域 brief/变体语言 5 项、审批台页面语言入口 1 项；
全仓 **948 项全绿**（新增 14 项）。

---

## [1.23.22] — 2026-11-29

### 短文母版改为中文，四个平台都有

**问题**

- 短文只给 VK 留"英语母版"，其余三个平台的短文生成完就没有可复核的中文对照：
  英文写得好不好、意思有没有跑偏、以后要复用到别的市场，都没底稿。
- 母版还是英语——审校的人看中文最省事，英语母版等于多绕一道。

**改动**

1. `CaptionResult.text_en` → `text_zh`（中文母版），接口字段同步改名；
   模型偶尔仍按旧字段名回 `text_en` 时照收，母版不会丢。
2. 四个平台的提示词统一要求 `text_zh`：与正文一一对应（意思、顺序、数字都照正文），
   只供公司内部审校与复用，不对外发布。
3. 校验新增"中文母版"一项：缺失只警告、不拦——补一份中文对照的建议会出现在校验条里。
4. 控制台短文面板：原来只在 VK 出现的"英语母版"文本框改为常驻的"中文母版"，
   生成后可编辑；导出时按编辑后的中文母版写进 `文案.txt`
   （`—— 中文母版（供审校与复用，不外发）——`）。

**范围说明**：本轮同步了契约与治理文档里的同一句话——`pulse/contracts/INTERFACES.md:87`、
`MEDIA_LIBRARY.md:195/207`、`AGENTS.md:119` 的"英语母版翻译派生"已改为"中文母版"；
A1 内容域的 VK 生成提示词（`pulse/services/content/prompts.py:132`）与
`brief.py:168` 的同一句也一并改（A1 目录，属跨域改动，仅换一个词）。
`pulse/docs/dispatch/*.md`（派工单）与 `pulse/docs/references/…报告_v1.md`（外部咨询报告原文）
保持原样，前者属历史派工记录、后者是第三方原文，不宜改写。

**验证**：`test_captions.py` 新增"四个平台都要中文母版""旧 text_en 兜底"
"缺母版只警告"三项，原 VK 用例改名；全量 6 项视频环境失败之外全绿。

---

## [1.23.21] — 2026-11-26

### 复核口径调整：去人脸、加防护缺失、商标降为提示

**背景**

1.23.20 的三个复核标记里，"人脸"对这家工厂是多余的一关：拍摄人员本身就
负责肖像授权，模型判人脸只会制造噪声。而真正会被欧洲客户供应商审核直接
挑出来的，是画面里的**防护缺失**（护罩打开、没戴护目镜/耳塞、吊装物下方站人）。

**改动**

1. **去掉人脸标记**：`ReviewFlags` 不再有 `face`，模型提示词里也不再问
   `has_face`；老素材描述头里残留的 `face` 读入时忽略（不迁移、不报错）。
2. **新增防护缺失**：模型多问一个 `has_safety_issue`，落成 `safety_issue` 标记；
   发布前判定为拦截（规则 `safety.missing_protection`），但**允许管理员豁免**：
   写明理由（`override_reason` + `force`，或审批时的管理员身份）即可放行，
   台账记 `decision=override` 并把原判定一并写下。
3. **他人商标降为纯提示**：`third_party_mark` 只警告、不拦发布、不强制逐条复核
   （`must_review` 现在只看拦截项）。
4. 客户文件仍是拦截且**不可豁免**（`copyright.customer_document`，客户保密约定）；
   许可状态不是 `owned | licensed` 仍拦（`copyright.license_pending`）。
5. 控制台徽标与 `review_blocking` 判定同步：红字 = 客户文件 / 防护缺失，
   绿字 = 他人商标提示。

**验证**：`test_review.py` 重写（含豁免与不可豁免两条路径），
compliance / describe / ingest / console / approvals 相关用例同步；
全量 926 通过，6 项视频用例仍是临时目录权限的环境问题。

---

## [1.23.20] — 2026-11-26

### 素材画面复核：入库只提示，发布前才拦

**问题**

- 授权状态只能回答"这张图有没有凭证"，回答不了"这张图里拍到了什么"：客户图纸屏、
  订单标签、员工正脸、别家铭牌都在画面里，但库里没有任何字段记录，发布前无人复核。
- 合规域写了 A4 版权规则却没人调用：生产链路从不跑 `compliance.check()`，
  审批台与发布网关看到的 `blocked` 恒为 False，规则等于装饰。

**改动**

1. 视觉识别多要三个布尔字段：`has_face`（可辨识人脸，涉及肖像权）、
   `has_third_party_mark`（别家商标 / 铭牌 / 水印 / 他人图纸）、
   `has_customer_doc`（客户图纸、程序屏、订单标签、工装图纸等涉密物）。
   模型没返回任何一个时给一条"请人工看一眼画面"的警告。
2. 复核标记随素材落盘：描述头 `review_flags: ["face", "customer_doc"]` 与
   `review_source: vision|manual|none`，登记表同步；编辑描述、换品类不丢；
   老素材无标记按"未复核"处理。**入库只提示不阻断**——标记是软提示，
   卡片上显示"画面中有人脸""画面中有客户文件"，不进 `license_status`。
3. 新增 `pulse/services/media/review.py`：发布前闸门 `assess_publish` 与审计台账
   `PublishAuditLedger`（SQLite，表 `publish_review`）。判定口径：许可是
   `owned | licensed` 之外（含空）→ 拦；客户文件 → 拦（涉密，无管理员豁免）；
   人脸 / 他人商标 → 只警告但强制逐条复核。
4. 闸门接在三条真实出口上：审批通过（`ApprovalService._assert_approvable`）、
   立即发布（`ApiApp.post_schedule_publish`）、审批台列表（`pipeline` 预览，
   用 `peek` 不落账）。审批链路同时补上"审批时真的跑一次合规重判"
   （`compliance.check(..., append=True)`，只追加不覆盖，避免先 check 出 block
   再被重新判定洗白）；台账路径 `.pulse/publish_review.sqlite3`，演示环境写系统临时目录。
5. `media_assets.meta` 与变体 `fields` 携带 `review_flags`（契约里这两处是自由 JSONB，
   未改契约）。

**跨域改动说明**

`pulse/services/compliance/`（A4）、`pulse/api/`（A5）、`pulse/services/content/`（A1）
三处被改：A5 接口层与审批台按 `pulse/tasks/TASKS.md:24` 由 root 直接实现；
compliance 只新增 `copyright.media_review` 规则与 `check(append=True)` 语义，
既有规则与默认行为不变；content 只在 `attach_media` 多传一段 meta、`variants.py`
按许可与标记透传。需 A4 / A1 知悉。

**修掉的两个真 bug**

- `review.normalize_keys` 曾把 `["face"]` 这类序列整批丢弃（非 Mapping 分支误用
  `parse_flag` 过滤），复核标记根本存不进库。
- 审批闸门曾用 `getattr(content, "store", None)` 取素材，而注入的常常就是 store 本身，
  导致闸门永远拿不到素材、形同虚设。

**验证**

- 新增 `test_review.py`（25 项）、describe 解析 2 项、合规规则 5 项、审批 3 项、
  发布 1 项、入库 2 项、控制台 2 项、内容域 1 项；全仓 928 项中 922 项通过。
- 仍失败的 6 项全是视频用例：本机临时目录以 0o700 创建，ACL 让 ffmpeg 写不进输出
  （已单独复现 `Permission denied`），与本次改动无关。

---

## [1.23.19] — 2026-11-26

### 素材入库带上来源与授权，EXIF 不再随图外流

**问题**

- 入库只记文件与品类，不记来源与授权：召回后一律按 `owned` 生成 MediaItem
  （`variants.py` 里两处硬编码），A4 版权规则在主链路上永远触发不了，等于一道假门；
  老素材发出去被问"哪来的、谁授权的"，翻遍描述与登记表都没有答案。
- 手机拍的图带着 GPS 坐标、设备型号、机身序列号原样落盘；素材包是字节级复制，
  这些信息会一起交给客户、发到平台（报告 §8.2 点名的溯源与涉密风险）。

**改动**

1. 入库必须声明来源（`self_shot` 自己拍 / `customer_provided` 客户提供 /
   `licensed_stock` 付费图库 / `other` 其他），由来源推导 `license_status`：自拍 = owned，
   客户提供与图库 = licensed，其他 = pending。客户提供、图库、其他三类**必须填写授权依据**
   （谁授权、授权范围、凭证在哪），否则直接拒绝入库、一个字节都不落盘
   （需求 FR-5：外部素材须先人工授权登记）。控制台上传表单新增来源下拉、授权依据、
   上传人三个字段，缺授权走 400 并返回 `license_required`；素材卡片显示许可徽标，
   老素材没有来源记录时标"来源未登记"。
2. 描述文件头部与 `_媒体登记表.json` 落盘 `source_type / license_status / authorization /
   uploaded_by / shooting_time / metadata_stripped`；编辑描述、换品类都会从头部读回再写回，
   不会把溯源信息洗掉。
3. 新增 `pulse/services/media/metadata.py`：入库前剥离 EXIF / XMP / IPTC / COM、
   PNG 文本与时间块、WebP 的 EXIF / XMP 块、PSD 图像资源里的 IPTC / EXIF / XMP、
   视频容器元数据（ffmpeg `-c copy` 重封装，不重新编码）。**只删元数据段、不动像素**；
   EXIF Orientation 单独留一个只含方向标签的最小 APP1 段（否则竖拍照片会横过来）；
   拍摄时间解析出来写进描述的 `shooting_time`。解析失败原样入库并在报告里写明原因，
   绝不因为某个段结构不合预期把素材挡在库外。
4. 去掉 `variants.py` 的硬编码 `owned`：召回结果 `RecallPick` 带上素材真实许可，
   生成 MediaItem 时原样携带；许可为 `pending`（含来源未登记的老图）在生成媒体项时
   报 `ContentError`——契约只允许 `owned | licensed`，发不出去要说清楚为什么。
   `store.py` 的 `source` 也按许可派生，不再硬编码。

**契约提示**

`pulse/contracts/MEDIA_LIBRARY.md` §2 的"入库素材默认 owned，pending 不得进入发布"
已与实现不符（现在默认仍是 owned，但外部来源要授权、pending 可入库不可发布），
需契约所有者更新；本次未改契约文件。

**验证**

- 新增 `pulse/services/media/tests/test_metadata.py`（8 项）：合成带 GPS / 设备 / 序列号 /
  DateTimeOriginal 的 JPEG，断言这些信息被删、方向保留、拍摄时间被记下；PNG 文本块、
  WebP EXIF 块、PSD 图像资源同样验证；假 JPEG / 截断 PNG 原样返回且报告有说明。
- `test_ingest.py` 新增 8 项：默认自拍 → owned；客户提供缺授权 → 拒绝且素材目录未创建；
  带授权 → licensed 且授权依据与上传人落盘；未知来源 → 拒绝；其他来源 → pending；
  带 EXIF 的图入库后落盘字节不含设备/序列号；编辑描述、换品类后溯源仍在。
- 控制台新增 3 项：上传透传来源与授权并返回许可；缺授权抛错；HTTP 400 + `license_required`。
- 全仓 881 项通过。另有 6 项视频用例失败：本机临时目录以 0o700 创建，ACL 让 ffmpeg
  写不进输出文件（已单独复现 `Permission denied`），与本改动无关。

---

## [1.23.18] — 2026-11-25

### 问题

- 召回结果和素材清单里，视频预览是一块灰底：手机拍的视频多是 HEVC（H.265），
  Windows 上的 Edge/Chrome 默认不带 HEVC 解码器，`<video>` 能拖进度但没有画面。

### 改动

1. 新增 `pulse/services/media/playback.py`：先用 ffmpeg 读编码，H.264/VP8/VP9/AV1
   原样放行，其它编码（HEVC 等）转成 H.264 再播；转码结果缓存到
   `Pulse缓存/转码`，同一个视频只转一次。
2. 控制台新增 `GET /api/asset-video`（按 Range 回传，可拖进度）与
   `GET /api/asset-poster`（取首帧当封面，HEVC 也能抽）。
3. 页面上视频卡片改成「首帧封面 + 播放角标」，点开在遮罩里播转码后的版本；
   图片卡片照旧走 `asset-thumb`。转码失败时返回 415 并说明原因，不再给一块灰底。

### 验证

- 新增 4 项测试（页面标记、未知素材 404、H.264 不转码、编码读不出时不硬转）；
  全仓 867 项全绿。
- 实测 HEVC 素材：`/api/asset-video` 返回 H.264（ffmpeg 确认 `Video: h264`），
  首次转码约 2 秒、二次命中缓存；`/api/asset-poster` 返回 640px JPEG。

---

## [1.23.17] — 2026-11-25

### 视觉模型自检不再被一次网络抖动永久判死

**问题**

控制台上传前的「视觉模型自检」可能一直显示「模型不能识图（供应商未提供 input_modalities）」，
但重启控制台后又好了。原因：查询供应商 `GET /models` 拿模型能力时，失败结果（网络抖动、
DNS 解析失败、网关 502）和"供应商确实没声明 input_modalities"被当成同一种 None，
并被**永久缓存**在整个进程里，于是此后每次自检都只按本地名单判否，上传被挡死。

**改动**

1. 能力查询的缓存值改为 `(modalities, expires_at)`：成功的查询永久缓存；查不到时只记 60 秒，
   60 秒后自检会自动重试一次，不再需要重启控制台。
2. 自检提示把两种情况分开说：查不到能力时明确「可能是网络/密钥临时问题，60 秒后重试自检」；
   能不能识图按供应商声明判断时，推荐语改成**该端点实际声明可识图的模型**（不再推荐该端点没有的
   `deepseek-v4.1-flash`）。

**验证**

- 新增测试 `test_failed_modality_lookup_is_retried_after_short_ttl`：首次网络失败→判否且只请求一次；
  缓存过期后重试→判是，证明不会再永久判死。
- 另加 2 项测试（推荐语只用该端点声明的模型 / 网络失败不说成「模型不支持」）；全仓 863 项全绿。

---

## [1.23.16] — 2026-11-19

### 预览图加载提速：缩略图 + 磁盘缓存

**问题**

素材清单、召回结果里的每张卡片都直接加载原图（常见 2～4 MB 的 JPEG），一屏十几张就是几十兆，
滚动和放大预览都慢；同一张图每次进页面还要重新传一遍。

**改动**

1. 新增 `GET /api/asset-thumb?asset_id=…&w=480|1600`：用项目自带的 ffmpeg 生成 JPEG 缩略图
   （2.6 MB 原图 → 约 28 KB，约 1/90），不新增依赖；PSD / 视频 / 没有 ffmpeg 时自动退回原图逻辑。
2. 缩略图按「文件大小 + 修改时间」缓存到 `菲美得/Pulse缓存/缩略图`，源文件一改自动失效；
   响应带 `Cache-Control: private, max-age=86400`，浏览器第二次打开不再下载。
3. 列表卡片改用 480px 缩略图，放大预览改用 1600px，并给 `<img>` 加了 `decoding='async'`。
4. 素材清单加了缓存：按 asset_id 找图不再每次重扫 514 个描述文件（0.7 秒 → 0 毫秒），
   `/api/state` 先比目录指纹、真有新增/删除才重扫；冷却状态改成一次 SQL 批量取（490 次查询 → 1 次），
   清单接口从 1.0 秒降到 0.18 秒。
5. HTTP 响应改为整包缓冲并关闭 Nagle（`wbufsize=-1`、`disable_nagle_algorithm=True`），
   避免 Windows 上每个请求被延迟确认拖慢。

**验证**

- 实测：`IMG_20260702_151016.jpg` 原图 2 601 250 B → 缩略图 28 207 B（首次生成 248 ms，命中缓存 1 ms）。
- 新增 6 项测试（缩略图接口 / 未知素材 404 / PSD 跳过 / 页面标记 / 清单缓存 / 新增描述自动出现）；全仓 860 项全绿。

---

## [1.23.15] — 2026-11-19

### 修复：控制台重新启动后，看板没有自动恢复

**问题**

1.1.23.14 里看板一旦判定「后台已关闭」就停在那里：即使重新双击启动器、控制台又跑起来了，那个标签页仍然停在「控制台已关闭」的深色页面上。
2. 重新启动的控制台会在浏览器里打开同一个地址，浏览器往往只是把原来的标签页切到前台，不会重新加载，于是旧页面一直不恢复。

**改动**

1. 判定后台关闭后继续每 2 秒探测一次；一旦控制台重新起来，页面自动 `location.reload()` 恢复。
2. 心跳超时从 3 秒放宽到 5 秒，减少大图加载时误判。
3. 关闭提示页补一句「控制台重新启动后，这个页面会自动刷新恢复」。

**验证**

- 新增断言：`function startRecovery`、`location.reload()`、提示文案。
- 全仓 854 项全绿。

---

## [1.23.14] — 2026-11-18

### 修复：关掉控制台后看板关不掉、控制台窗口刷报错

**问题**

1. 关掉后台控制台后，浏览器里的看板有时不关闭——浏览器缓存了旧版首页，页面里还是上一版的心跳逻辑。
2. 页面关闭/切走时正在下载的图片被中断，服务端把「客户端断开」当成异常，控制台窗口刷一屏 `ConnectionAbortedError`，看起来像崩溃（服务其实没停）。

**改动**

1. 首页与 `/api/ping` 都带 `Cache-Control: no-store`，刷新页面必定拿到当前版本的逻辑。
2. 心跳改成「每 4 秒一次、失败后 0.7 秒补测一次、连续 3 次失败才判定后台已关闭」，避免一次抖动就误关看板。
3. `_send_bytes` / `_send_file` 写入时捕获客户端断开（`ConnectionAbortedError` / `ConnectionResetError` / `BrokenPipeError`），不再打印 traceback。

**验证**

- 新增 2 项测试：`test_page_and_ping_are_not_cached`、`test_handler_swallows_client_disconnect`。
- 控制台测试 111 项全绿。

---

# 变更记录

本文件记录 Pulse 的**对外可见版本**变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

---

## [1.23.13] — 2026-11-16

目标平台：后台控制台关掉后，浏览器里的看板还停在那儿，数字不刷新，容易误以为还能操作。

- 看板每 4 秒 ping 一次新增的轻量接口 `GET /api/ping`（3 秒超时），连续 2 次失败就判定
  后台已退出：立刻尝试 `window.close()` 自己关掉；
- 浏览器只允许「脚本打开的标签」自我关闭，关不掉时整页盖一层「控制台已关闭」提示，
  清空所有旧数据并给出「关闭这个标签页」按钮（再试一次 close，再不济退到空白页），
  不会再让人对着不刷新的旧页面操作；
- `GET /api/ping` 不读素材库，只回答服务是否活着，轮询开销可以忽略。

【验证】新增 2 项测试（ping 接口、页面关闭逻辑标记）；控制台 151→153 项、全仓 850→852 项全绿。

---

## [1.23.12] — 2026-11-16

目标平台：位次顺序只能一条条改字段，想把「企业实力」挪到第一格得手抄一遍。

- 「调整召回规则」里的位次格支持**拖动换顺序**：按住每格标题左侧的 ≡ 手柄上下拖，
  松手后自动重排编号（第 1 格、第 2 格…），保存即按新顺序召回；
- 拖动只在手柄上触发，不会影响在输入框里选字；拖动时原格半透明、目标格高亮提示；
- 顺序与格数一起保存（只在与平台默认不同时记录），「恢复默认」同样能还原顺序。

【验证】新增 1 项测试（手柄/拖动事件/drop 换位标记）；控制台 150→151 项、全仓 849→850 项全绿。

---

## [1.23.11] — 2026-11-16

目标平台：规则面板里的位次格数不能改，报告说 4 格就只能 4 格。

- 「调整召回规则」面板的位次规则支持**增加一格 / 删除这一格**（1–12 格）：
  新增的格可以单独填角色、品类白名单、检索关键词、素材形态和说明；删除后自动重排编号；
- 保存时把格数一起写进规则文件（只在与平台默认格数不同时才记 `slot_count`），
  召回立刻按新格数出图，多出来的格默认为「补充画面」；「恢复默认」退回报告里的格数；
- 格数在服务端夹紧到 1–12，越界值不会把页面搞坏。

【验证】新增 4 项测试（增格/减格/夹紧/面板标记）；控制台 146→150 项、全仓 845→849 项全绿。

---

## [1.23.10] — 2026-11-16

目标平台：规则面板内容很长，滚动条没了、鼠标滚轮滚不动。

- 「调整召回规则」面板与素材编辑面板都限制在窗口高度内（max-height:92vh）并自己滚动，
  鼠标滚轮可以正常上下浏览、也能滚到底部的保存/恢复默认按钮；之前面板超出窗口且没有滚动容器。

【验证】新增 1 项页面测试（面板滚动样式）；控制台 146 项、全仓 845 项全绿。

---

## [1.23.9] — 2026-11-16

**按平台的召回规则可以随时调：每个平台单独控制是否启用、状态文案、每格条数、冷却天数、
新图加权、排除品类、补充检索词，还能逐位次改角色/品类/关键词；规则存在素材库旁边的
`Pulse召回规则.json`，保存时只写入与默认不同的项，随时能一键恢复默认。**

### 问题

报告里给的是通用建议，但真实运营总会变：某个平台这个月不做了、某个位次的关键词一直
召回不到东西想换一批、某类画面暂时不想用、某个平台要一次多放两张图……这些原来只能
改 `platforms.py` 再发版，改完也没法回退。

### 改动

- 新增 `recall_rules.py` + `Pulse召回规则.json`（与 `Pulse导出`、`Pulse回收站` 同级）：
  只存覆盖项，文件不存在＝全部按默认；`RecallRuleStore.save_platform()` 原子写，
  与默认相同的字段不会写进去，`reset_platform()` 删掉该平台的键即恢复默认。
- 平台级：启用/暂停召回、状态文案、每格返回条数、冷却天数（0＝不冷却）、新图加权、
  排除品类（支持「人员」或「生产流程/发泡」）、补充检索词。
- 位次级：每个位次的角色、品类白名单、检索关键词、素材形态（不限/图/视频）、说明。
- 接口：`GET /api/recall-rules?platform=`、`POST /api/recall-rules`、
  `POST /api/recall-rules-reset`；`/api/state` 增加 `recall_rules` 摘要，
  下拉里直接标出「已自定义」「已暂停」。
- 前端：召回区新增「调整召回规则」按钮 → 面板可直接改；平台暂停时召回结果只显示
  暂停提示，不再假装召回成功。

### 验证

- 新增 7 项测试：规则读写与恢复默认、只存差异项、排除品类、平台冷却天数、
  暂停平台、位次级覆盖、state 摘要与页面控件。
- 控制台 145 项、全仓 844 项全绿（新增 7 项规则测试）。

---

## [1.23.8] — 2026-11-16

**素材库从「只能新增」变成能查、能改、能删：清单里可以搜索和按状态过滤，每张卡片
都能改描述（摘要/细节/关键词）、换品类，或删除（进回收站，可找回）。**

### 问题

素材清单只支持上传新图：描述写错了没法改，图归错品类没法挪，不想要的图删不掉，
只能去文件系统里手工折腾描述 MD 和图片，还得自己同步登记表与冷却记录——很容易
把台账弄乱。

### 改动

- 查：`GET /api/asset` 回单张素材的完整信息（含描述正文「细节说明」）；清单区新增
  搜索框（文件名/描述/关键词）、状态下拉（新图/老图/冷却中）与数量提示。
- 改：`POST /api/asset-update` 可改摘要、细节说明、关键词；也可改品类/子类——图片与
  描述一起搬到新目录，`asset_id` 随描述路径重算，登记表与冷却记录同步迁移，
  不会因为"改个品类"丢掉冷却状态。
- 删：`POST /api/asset-delete` 把实拍图与描述移入素材库旁边的 `Pulse回收站/
  <时间戳>_<asset_id>/`（附 meta.json 记录原始位置），再清登记表与冷却记录；
  误删可以从回收站手工找回。
- 编辑面板复用全屏遮罩样式（Esc 取消），卡片操作按钮改成「编辑 / 标记已用于内容 /
  删除」，删除前有 confirm 说明会进回收站。

### 验证

- 新增 13 项测试：detail 回填、改文字不换 ID、换品类搬文件并迁移登记/冷却、
  删除进回收站并清台账、未知素材报错、清单区 CRUD 面板与字段。
- 控制台 130 → 143 项，全仓 829 → 836 项全绿。

---
## [1.23.7] — 2026-11-16

**召回结果里（也就是勾选要导出哪几张图的地方）点缩略图也能看原图了：先用大图确认
构图，再决定勾不勾。**

### 问题

上一版只给「素材清单」加了预览，召回结果里的候选图还是 150px 的缩略图，机床床身、
导轨面这类细节根本看不清，只能凭摘要勾图，勾错了要重来。

### 改动

- `photoHtml`：召回结果里的图片缩略图包成可点区域（`thumb-btn`），点开复用同一个
  全屏预览遮罩看原图；视频候选保留内嵌播放器，不包按钮（避免和播放控件抢点击）。
- 预览事件抽成 `bindThumbPreview(containerId)`，同时绑定 `#assets` 与 `#recall-result`，
  两处用同一套打开/关闭逻辑，不会走偏。
- 勾选框仍是独立控件：预览只放大看，不影响已勾选状态；召回区提示补了一句
  「点候选图的缩略图可以先放大看原图，不影响勾选」。

### 验证

- 控制台测试 128 → 130 项（新增 2 项：候选图可预览、预览不影响勾选流程），
  全仓 827 → 829 项全绿。

---
## [1.23.6] — 2026-11-14

**素材清单里的每一张图都能点开预览：缩略图点一下就是原图，视频可直接播放，
PSD 自动显示转好的 PNG——挑素材不用先导出再打开文件夹看了。**

### 问题

素材清单只列文件名、状态和摘要，没有缩略图；想确认某张图到底是什么画面，只能先
导出再打开文件夹，或去上面的召回结果里碰运气。

### 改动

- 素材清单卡片新增缩略图（复用已有的 `GET /api/asset-image`，图片 `img`、视频 `video`，
  支持 Range，视频可拖动进度）。
- 点缩略图打开全屏预览遮罩：右上角「关闭」、点空白处或按 Esc 均可关闭；视频自动播放
  并带控制条；PSD 由后端转成 PNG 后预览。
- 预览文案提示「要拿这张图去用，就在上面的召回结果里勾选后导出」，和勾选导出流程对齐。

### 验证

- 控制台测试 124 → 128 项（新增 4 项：预览 UI 元素、清单卡片确实渲染缩略图、复用
  `/api/asset-image`、视频播放与 Esc 关闭），全仓 823 → 827 项全绿。

---
## [1.23.5] — 2026-11-14

**双击启动器时直接在已开着的浏览器里打开控制台页面（新标签页），不再只是把浏览器
切到前台——之前切过去看到的可能还是您上一个网页。**

### 问题

1.23.3 为了避开权限提示，页面已经开着时只聚焦浏览器窗口、不再启动浏览器；但如果控制台
标签页已经关掉或不在最前，用户双击后看到的只是浏览器上一个（可能已超时的）网页，
误以为启动器又跳错了地址。

### 改动

- `_show_console`：控制台正在运行时，先找标题含「Pulse 素材库控制台」的窗口并聚焦；
  找不到就判断启动器与浏览器的权限级别，**一致时直接 `_open_browser(url)`** 在已有
  浏览器里新开一个标签页（同权限 Edge 会并入已有窗口，不会弹权限提示），并提示
  「已在浏览器里打开控制台页面。」；只有权限确实对不上时才退回聚焦 + 打印地址。
- 首次启动时同理：权限一致或根本没有浏览器才自动打开，不一致则只打印地址。

### 验证

- 启动器测试 33 → 34 项：新增「控制台标签页不在最前时在运行中的浏览器里打开 URL」、
  「权限不一致时只聚焦浏览器窗口」「找不到窗口时打印地址」三例调整。
- 控制台测试 123 → 124 项，全仓 822 → 823 项全绿。

---
## [1.23.4] — 2026-11-14

**找到「双击启动器弹 Edge 权限提示」的真正原因：`D:\agent开发` 整个目录被早先的沙箱化
工具打上了低完整性标签，Windows 会按可执行文件自身的标签把启动器降成低权限，于是它
另起的 Edge 也是低权限，和用户管理员权限的 Edge 一碰就弹提示。**

### 问题

1.23.3 的日志只看到「启动器是低权限」，但不知道低权限从哪来。逐个目录对比实验
（把同一个 python.exe 复制到 `D:\agent开发`、`D:\` 其他目录、桌面、`%LOCALAPPDATA%\Temp`
下运行）确认：**只要可执行文件继承到 `D:\agent开发` 目录的
`Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)` 标签，进程就被降为 Low**，与 Python、
venv、uv 都无关。这个标签是更早的沙箱工具（`CodexSandboxUsers` 组）留下的，不是本程序
加的。

### 改动

- 启动器 bat 在启动 Python 前执行
  `icacls ".venv\Scripts\python.exe" /setintegritylevel High`（pythonw 同款），
  把解释器重新标成高完整性，双击即以管理员权限运行；标签若已被重建（例如 uv 重建
  venv），双击时也会自动修好。命令失败时静默，不影响启动。
- `_show_console` 增加低权限兜底：启动器自己读出来仍是 Low 时，不自动启动浏览器
  （否则必然弹权限提示），改为打印地址让用户手动打开，并写日志
  `launcher is low integrity; browser not launched`。
- 本次也把 `.venv\Scripts\python.exe`、`pythonw.exe` 的标签就地修成 High 并验证
  （进程 IL=0x3000）。

### 验证

- `.venv\Scripts\python.exe` 现在以 0x3000 运行；`import pytest / pulse` 正常。
- 启动器测试 32 → 33 项（新增「启动器低权限时不启动浏览器」）。
- 控制台测试 122 → 123 项，全仓 821 → 822 项全绿。

---
## [1.23.3] — 2026-11-14

**双击启动器时不再另开浏览器：控制台页面已经开着就切到前台，找不到也宁可让你手动打开，
从根上避开 Edge 的权限提示。**

### 问题

1.23.2 的日志证实：双击启动器时启动器进程是低完整性级别，而用户浏览器主进程是管理员
级别。低权限启动器看不到、也提不动管理员级别的浏览器实例，于是只能另起一个低权限
Edge，撞上「现有实例正在以提升的权限运行」提示。

### 改动

- 新增 `_visible_window_titles()` / `_focus_window()` / `_console_window_handle()` /
  `_browser_window_handle()`：枚举可见顶层窗口，`ShowWindow(SW_RESTORE)` +
  `SetForegroundWindow` 把目标窗口切到前台。
- 新增 `_show_console(url, *, console_running)`，替换两处直接调用 `_open_browser`：
  - 控制台已经在跑：先找标题含「Pulse 素材库控制台」的窗口并切过去；找不到就切浏览器
    主窗口到前台并提示点开对应标签页；连浏览器窗口都没有就打印地址、**不启动浏览器**。
  - 首次启动：浏览器在跑且权限和启动器不一致时也不启动浏览器（否则必弹提示），打印
    地址让用户手动打开；权限一致或压根没有浏览器时才自动打开。
- `run()` 的启动日志追加 `ancestors=[...]`（父进程链的进程号、影像名、完整性级别），
  以后再遇到权限问题可直接看出双击链路在哪一层降权。

### 验证

- 启动器测试 24 → 32 项：新增聚焦控制台窗口、聚焦浏览器窗口、运行中不启动浏览器、
  无控制台无浏览器时正常启动、权限不一致时跳过启动、权限一致时正常启动等。
- 控制台测试 114 → 122 项，全仓 813 → 821 项全绿。

---
## [1.23.2] — 2026-11-14

**启动器给权限冲突加了日志与提权兜底——再弹 Edge 提示时能查到原因。**

### 问题

1.23.1 在用户机器上仍偶发「现有实例正在以提升的权限运行」提示，且现场看不到启动器
当时的权限判定，只能靠猜。

### 改动

- `_open_browser` 把关键结论追加到 `.pulse/launcher.log`（和台账同目录；写不了再退到
  `%LOCALAPPDATA%\PulseConsole\launcher.log`），记录启动参数、进程权限级别、枚举到的
  浏览器及其级别、最终走了哪条分支；两处都写不了就静默跳过。
- 已有浏览器实例的权限**比启动器更高**、或读不到它的权限时，新增提权兜底：用
  `ShellExecuteW("runas", <浏览器 exe>, <url>)` 以浏览器同级别权限把页面交过去，
  失败再退回系统默认打开方式。
- `run()` 启动时也记一条日志（版本、参数、工作目录），便于确认「双击到底有没有跑到新代码」。

### 验证

- 启动器测试 23 → 24 项：新增「已有浏览器权限更高时先提权打开」，并把两处
  「权限不一致 / 权限未知」用例改为断言先尝试提权、提权失败才退回系统默认。
- 控制台测试 113 → 114 项。

---

## [1.23.1] — 2026-11-14

**双击启动器不再弹 Edge 权限提示——启动器优先用同权限的浏览器直接打开页面。**

### 问题

桌面整体在管理员权限下运行、Edge 也是管理员实例时，双击启动器会弹出
「Microsoft Edge 未响应，因为现有实例正在以提升的权限运行。是否要用普通权限重启现有实例？」。
原因是启动器用 `webbrowser.open`（ShellExecute）打开地址，系统会**另起一个普通权限的
Edge 进程**去接管，和已有的管理员实例权限打架。

### 改动

- `_open_browser` 先用 `tasklist` 枚举已在运行的浏览器（Edge / Chrome / Firefox / Brave / Opera），
  读各进程 token 的完整性级别（低 / 中 / 高），挑**与启动器同一级别**的实例，用
  `subprocess.Popen([exe, url])` 直接打开：同权限进程会静默并进已有实例，不再触发提示。
- 没有任何「可确认的同权限实例」时（浏览器没开、权限读不到、启动器自身级别未知），
  仍退回系统默认打开方式，避免判断错了反而更糟。
- 顺带修掉 x64 上 ctypes 句柄未声明 `argtypes/restype` 会被截断的隐患；不再用
  `IsUserAnAdmin` / TokenElevation 判断权限（这台机器关了 UAC 提示，两者会互相矛盾）。

### 验证

- 新增 9 项启动器测试：同权限直连、权限不同退回、浏览器权限读不到退回、启动器权限读不到退回、
  没有浏览器时退回、第一个浏览器打不开换下一个、全部打不开退回、进程枚举结构、自身级别可读。
- 控制台测试 104 → 113 项、全仓 803 → 812 项全绿。

---

## [1.23.0] — 2026-11-14

**按平台召回后可以逐张勾选——只有勾选的素材会被导出、进冷却、写进短文。**

### 问题

「按平台召回素材」原来只有「导出这一帖的素材」一个按钮，会把这一帖所有位次的**全部候选**
一次导出。一格里给了 2 条候选，实际只会用 1 条，另一条也跟着导出并进入 15 天冷却，
白白占用素材；想换一张、留一张，页面上没有入口。

### 改动

- 召回结果的每张候选卡片增加「选用这张」勾选框（`pick-box` / `data-asset-id`），
  取消勾选的卡片不再高亮；召回区新增「全选 / 全不选」，默认全选，保留原来"一次导出全部"的手感。
- 导出按钮改为「导出选中的 N 张素材」，只把勾选出来的 slots 子集 POST 给 `/api/export`
  （后端口径不变，本来就接受任意 slots 子集）；未勾选的不导出，也不进入 15 天冷却。
- 「生成短文」同样只把勾选的素材交给 `/api/caption`；若短文张数与当前勾选数不一致，
  导出提示会提醒重新生成短文。
- 重新执行召回时清空上一次的短文，避免把 A 帖的文案带进 B 帖。
- 勾选事件用容器委托绑定，召回结果重渲染后依然有效。

### 验证

- 新增 6 项控制台测试：逐张勾选 UI、导出请求取勾选集、短文取勾选集、勾选事件委托、
  新召回清空旧短文、只勾选一部分导出时未勾选的素材不进冷却且仍可召回。
- 全仓测试 797 → **803 项全绿**（控制台 74 → 80 项）。

---

## [1.22.0] — 2026-10-16

**"能不能识图"改以供应商声明为准——同一模型名在不同供应商含义不同，别再被名字挡住。**

### 问题

把视觉模型从 OpenCode Go 换到 DeepSeek 官方后，自检报「阶段：model：模型 deepseek-flash 不能识图」，
**整个素材库的上传被挡死**。但真因是本地的一张写死名单：

```
TEXT_ONLY_MODELS = {"deepseek-v4-flash", "deepseek-v4-pro", "deepseek-flash"}
```

这是 2026-09-11 在 **OpenCode Go** 上的实测结论。而 DeepSeek 官方的同名模型 `deepseek-flash`
就是 **DeepSeek-V4.1-Flash**，`GET /v1/models` 明确写着 `input_modalities: ["text", "image"]`。
也就是说：**模型名是"某一家供应商的经验"，不能跨供应商套用**。

### 修复

- 新增 `provider_model_modalities()`：查 OpenAI 兼容端点的 `GET /models`，读 `input_modalities`；
  结果按 `(base_url, model)` **缓存**，避免每张图多打一次网络。
- 新增 `model_supports_images(config)` 取代原来的纯名字判断，顺序是：
  **本地名单命中 → 直接放行**（不发请求）；**本地判否 → 问供应商**；供应商也没给字段 → 退回本地名单。
- 自检的「阶段：model」现在会写清依据：把供应商声明的模态（如 `text`）或"未提供 input_modalities"
  一起印出来，并提示可以换用支持图片输入的服务端点。
- 自检的「会话标识」提示按端点区分：OpenCode 端点提示"必需，缺了会返回 400"，
  其他 OpenAI 兼容端点提示"会被忽略"。
- `.env.example` 增加 **DeepSeek 官方**接入说明（`BASE_URL=https://api.deepseek.com/v1`、
  `API_STYLE=chat`、`MODEL=deepseek-flash`）与"同名不同能力"的解释。

### 验证

- 真实自检（DeepSeek 官方 + 新密钥 + `deepseek-flash`）：**结果：可用**，
  返回示例描述「画面为纯白空白图，未见可辨识的探针或自检部件细节。」（探针图本来就是空白 PNG）。
- 新增 4 项测试：供应商声明含 image 时覆盖本地否定判断；供应商没给 `input_modalities` 时退回本地名单；
  能力查询走缓存（两次调用只发一次请求）；纯文本模型在自检里给出带模态的"阶段：model"原因。
- 全仓测试 793 → **797 项全绿**。

---

## [1.21.1] — 2026-10-16

**修一处会把人带偏的报错：上游订阅失效时别再说成"密钥没权限"。**

### 问题

实测故障（2026-10-16）：视觉自检报 `HTTP 403`，服务端原文是

```
Upstream request failed: Your Go subscription ended because its payment method
needs authorization. Subscribe again at https://opencode.ai/console/wrk_.../go.
```

而代码里 403 一律给的是「密钥无该模型的调用权限，或模型需要先在 OpenCode 后台开通」——
这是一条**方向错误**的建议：真实原因是上游账号的订阅失效/付款方式待授权，运营照它去重配 Key
只会白折腾。

### 修复

- **先看服务端原文，再定处理建议**（优先级：已知错误类型 → 订阅/付款原文 → 状态码）：
  原文命中 subscription / payment method / billing / insufficient / 欠费 / 余额不足 等关键词时，
  直接说明「这是上游账号的订阅/付款状态问题，不是密钥权限问题」，并把原文里的续订链接带出来；
  `402` 也按同一口径解释。
- 普通 403（确实没权限）仍保留原来的权限建议，两种情况不混。
- 抽出 `billing_issue_reason()` 供自检与入库失败提示共用，避免两处各写一套关键词。
- 自检说明（README §7）与 `.env.example` 注意事项都补了这一条，并注明：上游不可用期间
  `PULSE_MEDIA_REQUIRE_VISION=1` 会挡住入库，这是刻意设计（宁可不入，也不让未经识别的素材
  进 RAG 知识库），应急才临时设为 0。

### 测试

- 新增 3 项：订阅失效 403 必须报「订阅/付款」并带续订链接且**不得**出现权限建议；
  普通 403 仍报权限建议；关键词识别覆盖中英文与空值。
- 全仓测试 790 → **793 项全绿**。

---

## [1.21.0] — 2026-10-16

**审批台接进素材库控制台：运营在一个浏览器页面里走完「生成 → 审批 → 排期 → 导出」。**

### 新增

- **`pulse/console/pipeline.py`（审批台）**：`PipelineConsole` 聚合状态 + 内嵌页面。
  - 页面路径 `/pipeline`，从素材库控制台页头一键进入（也保留了返回素材库的入口）；
  - **brief 提交**：主题、目标读者、平台、CTA → 生成各平台草稿；
  - **草稿与审批**：只看得到状态还不够，页面上直接显示合规结果（block / warn 逐条列出）
    与「必须逐条复核」的三个触发条件；操作有 提交待审 / 通过 / 驳回 / 改稿，备注会写进留痕 diff；
  - **排期**：显式选时区（+05:30 印度默认，含中国/美西/土耳其/UTC），也可交给 best-time；
    排期后可 立即发布 / 重排 / 取消；
  - **半自动导出**：弹层显示正文、素材、检查清单与导出说明（P0 能力在界面上可达）；
  - **制裁筛查**：输入主体名 → 结果 + 查了哪几份清单 + 免责口径；
  - **看板**：询盘与触达口径；漏斗三项在数据源接通前显示"待接数据源"，不编数。
- **契约 §7 的 11 个端点直接挂到控制台同一进程的 `/api/v1/*`**：复用
  `pulse.api.http_server.ApiRouteMixin`，所以页面用的是**真实 HTTP 调用**，
  而不是在页面里再写一套业务逻辑。控制台因此支持 PATCH / DELETE / OPTIONS。
- **`ApiRouteMixin` 抽取**：HTTP 请求翻译（含 body 上限、413 排空、统一错误体）只有一处实现，
  纯 API 服务与控制台共用；`PulseRequestHandler` 改为基于该 mixin。

### 修复

- **审批台必须是服务级共享实例**：handler 是**每请求新建**的，原先的"首次访问懒建"会让
  每个请求拿到一份全新的内存状态——提交的草稿下一个请求就查不到（页面看起来像什么都没发生）。
  现在由 `create_server` 在启动时建一次并挂在服务上，并新增回归用例
  `test_default_wiring_shares_state_across_requests` 盯住它。

### 说明

- 控制台默认接线是**演示接线**（内存存储 + 假队列 + 占位账号，**不会真的发到平台**）：
  启动时打印一行提示，页面上也有醒目横幅。真实接线在部署层调用
  `pulse.api.wiring.build_service_app()` 注入各域服务与真实账号。
- 全仓测试 780 → **790 项全绿**。
- 实测：用真实素材库目录起控制台 → `GET /pipeline` 200（含审批台）、`GET /api/pipeline/state` 正常聚合、
  素材库自己的 `GET /api/state` 未被抢路由。

---

## [1.20.0] — 2026-10-16

**接口层有了真正的 HTTP 服务——11 个端点不再只是应用层方法。**

### 新增

- **`pulse/api/http_server.py`**：标准库 `http.server` 适配（**不引入新依赖**）。
  - `PulseHttpServer` 可嵌入（`serve_in_background()` + `base_url`），也可 `serve_forever()` 常驻；
  - 只做协议翻译：解析 HTTP → `ApiApp.handle()` → 原样写回 `ApiResponse`，业务逻辑一行都不在这层；
  - 支持 GET / POST / PATCH / DELETE / PUT 与 CORS 预检（OPTIONS 204）；
  - **请求日志只记方法、路径、状态码**，不记头部与 body（可能含凭据）；
  - 支持 `X-Actor` 头部作为审批留痕的操作人。
- **`pulse/api/wiring.py`**：部署接线。
  - `build_service_app(...)`：生产接线，各域服务由调用方注入；
  - `IdentityAccountRegistry`：账号**只有 identity 一个真源**，调度域通过它读账号视图
    （顺带修掉一个隐蔽坑：identity 的 `status` 是枚举，直接丢给调度域会让账号状态检查永远不通过）；
  - `build_demo_app(...)`：演示接线（内存存储 + 假队列 + 演示账号），明确标注**不含真实凭据、不会真发到平台**。
- **CLI 与启动脚本**：`python -m pulse.api.http_server [--host] [--port]`；
  仓库根新增 `启动API服务.bat`（与素材库控制台启动器同风格，双击即用）。
- **`pulse/api/tests/test_http_server.py`（11 项）**：**真的起服务、真的发 HTTP 请求**
  （httpx 打临时端口），覆盖提交 → 审批 → 排期 → 立即发布 → 半自动导出全链路、
  404/400/409/413、`X-Actor` 留痕、错误响应不泄漏内部信息、OPTIONS 预检。

### 修复

- **超大请求体的连接中断**：原先在客户端还在发送 body 时就回响应并关连接，客户端看到的是
  "连接被中止"（WinError 10053）而不是干净的响应。现在**先按上限排空 body 再回 413**，
  语义也从 400 改为正确的 `413 payload_too_large`。

### 说明

- 全仓测试 769 → **780 项全绿**。
- 演示接线起服务实测：`GET /api/v1/accounts` → 200（1 个账号）、`POST /api/v1/briefs` → 201（返回 variant_id）。
- 看板仍未暴露成 HTTP 端点：契约 §7 只有 11 条路径，加端点要走契约变更流程；
  看板继续以应用层方法 `ApiApp.dashboard()` 提供，控制台可直接调用。
- 生产接线仍缺平台凭据（OAuth 的 client_id 等）与真实账号 URN，属外部依赖，未在演示接线里伪造。

---

## [1.19.1] — 2026-09-22

**接口层路径参数名与契约 §7 逐字对齐；新增"解析契约文本"的独立一致性用例。**

### 修复

- **路径参数名偏差**：契约 §7 统一写 `{id}`，而接口层原先写成 `{content_id}` / `{variant_id}` /
  `{schedule_id}` / `{account_id}`。字面不一致会让"路径冻结"的约定形同虚设——
  现在 `ROUTES` 与契约逐字一致（`{id}`），语义别名在 `_alias_params()` 里补，
  处理器内部仍读可读参数名。
- 这一处是**新增的独立验证用例抓到的**：`pulse/tests/test_api_contract_conformance.py`
  直接解析 `INTERFACES.md` §7 的表格再与代码对拍（多一条、少一条、名字不同都会失败），
  而不是比对代码里手抄的一份常量。

### 新增

- `pulse/tests/test_api_contract_conformance.py`（3 项）：契约 §7 的 11 条端点逐字对拍、
  每条都必须真的能路由到处理器、统一错误体形状与契约文本一致。

### 门禁复跑（root 代跑，A6 本轮未能收到任务）

| 门 | 判定 | 依据 |
| --- | --- | --- |
| G-契约 | 通过 | 11 条端点由**契约文本解析**对拍；`ComplianceInfo` 硬校验 |
| G-测试 | 通过 | 全仓 **769 项全绿、0 xfail** |
| G-边界 | 通过 | 本轮所有写入都在 root 自有域或新增目录内，无越界 |
| G-合规 | 通过（机制层） | A4 34 项；制裁输出强制免责口径 |
| G-幂等 | 通过 | 幂等键上游透传 + 兜底留痕守卫 |
| G-集成 | 通过（假 Adapter） | 生成 → 合规 → 审批 → 排期 → 发布 → 回执全链路可追溯 |

> A6 本轮 spawn 的实例仍未收到任务正文（与 A1/A4/A5 同一现象），因此这次由 root 代跑门禁，
> 并补了一条 A6 式的"解析契约"用例；A6 的独立复核纪律（只报告不代改）在缺口表里延续。

---

## [1.19.0] — 2026-09-22

**W2 补全之二：接口层（A5）交付——11 个端点、审批工作流、半自动导出入口，M1 闭环补齐"审核"这一环。**

### 新增

- **`pulse/api/`（32 项单测）**，框架无关（`ApiApp.handle(method, path, body=…)` 直接返回 `ApiResponse`）：
  - **契约 §7 的 11 个端点逐个实现**，并有测试比对"路由集合与契约逐字一致"（多一条少一条都失败）
  - **审批工作流（FR-4，P0）**：提交待审 / 通过 / 驳回 / 改稿 / 整批通过；
    **审批留痕含 diff**（谁、什么时候、改了什么）；状态机只在 `api/approvals.py` 一处实现
  - **三个强制单条复核条件**：首次接入账号、命中合规告警、更换 Brand Guide —— 整批通过时
    逐条拒绝并说明原因（不静默跳过）；合规 `block` 未豁免时不得通过（管理员豁免例外）
  - **未通过不得进发布池**：排期端点拒绝任何非 `approved` 的变体
  - 半自动导出入口 `GET /schedules/{id}/semi-auto`：正文 + 素材下载地址 + 官方入口 + 检查清单
  - 账号端点不返回任何凭据内容（只有 `has_credential` 布尔值）；OAuth 端点**不编造授权链接**，
    缺配置就列 `missing`
  - 发布看板以应用层方法提供：**KPI 用询盘与触达口径**，漏斗三项在数据源接通前保持 `null`（不编数）
  - 统一错误体 + 异常映射：域内异常集中翻译成 400/403/404/409/429/500，未知异常不泄漏类型与栈

### 说明

- **不得依赖具体 Adapter**：接口层只调用内容/调度/账号/合规四域的入口，平台实现由部署层注入。
- 看板没有契约端点：契约 §7 只有 11 条路径，所以看板先做成应用层方法（控制台可直接调），
  **未自行加临时端点**；要暴露成 HTTP 需走契约变更流程。
- 本域由 **root 直接实现**：A5 的 3 个子 agent 实例（含改文件投递）都未收到任务正文。
- 全仓测试 733 → **766 项全绿**。

---

## [1.18.1] — 2026-09-22

**A6 门禁复跑通过（733 → 734 项全绿、0 xfail），并给幂等键兜底路径加护栏。**

### 门禁判定（A6 独立复跑）

| 门 | 判定 | 依据 |
| --- | --- | --- |
| G-契约 | 通过 | `ComplianceInfo(blocked=True)` 必带 `findings_ref` 是硬校验；`Finding` 字段与契约 §6 逐列对齐 |
| G-测试 | 通过 | 全仓 734 passed / 0 failed / 0 xfail |
| G-边界 | 通过 | 3 个钉桩转正式断言时**断言本体未改**，只删了 `xfail` marker |
| G-合规 | 通过（机制层） | A4 34 项；制裁输出强制带免责口径，全域无"合法/无风险"类结论性表述 |
| G-幂等 | 通过 | `enqueue_schedule(unified_post_id=…)` 把 A1 的键透传到 `publish_jobs` 与投递参数 |
| G-集成 | 通过（假 Adapter） | 同步平台收敛在 `apply_publish_result` 先落 `publishing` 再落 `published` |

### 修复

- **幂等键兜底的留痕守卫**：`enqueue_schedule` 在调用方**没传** `unified_post_id` 时仍会兜底
  mint 一个键（保留兼容），但现在会写一条 WARNING，把"哪个排期漏传了"直接暴露在日志里——
  避免将来新调用方漏传时又悄悄退化成 F-2（各域各 mint 一个键）。新增回归用例
  `test_enqueue_uses_upstream_idempotency_key_and_warns_on_fallback`。

### 仍未闭合（A6 照实报，未打勾）

| 缺口 | 严重度 | 说明 |
| --- | --- | --- |
| **A5 接口层未开工** | 高 | `pulse/api/` 不存在：11 个 REST 端点与审批台都没有，端到端里的"审批"仍是替身，M1 闭环差这一环 |
| 契约文本自相矛盾 | 中 | §6 DDL 注释写 `waived_by`"warn 才可填"，§3.5 又写 `block` 可由管理员豁免；A4 按 §3.5 实现，契约文本待下次升版对齐 |
| 制裁清单是空壳 | 中 | 三份清单 `entries` 全空、`updated: TODO(need-real-data)`；只有项目级 `review_hints`（俄罗斯/土耳其等）生效，真实名单待人工按季导入 |

---

## [1.18.0] — 2026-09-22

**W2 补全之一：合规与治理域（A4）交付——FR-5 的合规预检与制裁筛查落地。**

### 新增

- **`pulse/services/compliance/`（34 项单测）**：
  - 规则引擎：输出与契约 §6 `compliance_findings` 一致的 `rule / severity / message / position`
    （`position` 带字段名 + 字符偏移 + 片段，审批台能直接定位到哪一句）
  - 版权规则：素材 `license_status` 为 `pending` 或状态不明 → **block**；`owned` / `licensed` 放行
  - 敏感词：B2B 工业向最小集，**词表外置**在 `data/sensitive_words.json`（block 级：军事用途/两用物项等）
  - 平台政策与质量规则：字数上下限、标签数与规范性、emoji 上限、反机器味（模板腔开场、连续感叹号）
  - **制裁与出口管制筛查**：`clear / hit / review_required` 三类结果 + `lists_checked` 与
    `evidence` 留痕；除清单外的**项目级风险提示**（俄罗斯/土耳其等）单独一层，不混为法律清单
  - `block` / `warn` 与豁免留痕：`warn` 豁免必须写豁免人；`block` 默认不可绕过（管理员豁免例外）
  - 发布前闸门：产出契约 §2 的 `ComplianceInfo`（`blocked=True` 必定带 `findings_ref`，可追溯）
  - FR-4 的三个"必须逐条复核"触发条件（首次接入账号 / 命中合规告警 / 更换 Brand Guide）

### 说明

- **筛查结论是尽调记录，不是法律豁免**：`clear` 只代表"在所列清单中未命中且已留痕"，
  任何输出都附带免责口径；`data/sanctions_lists.json` 当前**条目为空**并标注
  `TODO(need-real-data)`——机制先立起来，真实名单（OFAC SDN / BIS Entity List / EU）由人工按季度导入。
- 合规域**不 import 内容域内部实现**（生成者不能判定自己合规），只吃 `VariantView` 公开字段。
- 本域由 **root 直接实现**：A4 的 6 个子 agent 实例（`a4_compliance`、`_v2`、`_v3` 等）都只收到
  环境上下文、没有收到任务正文；改用"任务正文写进 `pulse/docs/dispatch/HANDOFF_A4.md` 再让子 agent 读"
  的投递方式仍未解决。原因记入 `pulse/tasks/TASKS.md`。
- 全仓测试 699 → **733 项全绿**。

---

## [1.17.2] — 2026-09-22

**修掉 A6 独立验证钉住的三处缺陷：A2 与 A3 的任务级链路不再断。**

### 修复

| 编号 | 位置 | 现象 | 修法 |
| --- | --- | --- | --- |
| **F-1**（阻断） | `scheduler/dispatcher.apply_publish_result` | 同步平台（Adapter 直接返回 `published`）触发 `dispatching → published`，契约 §3.3 没有这条边 → `InvalidTransition`，任务卡在 `dispatching`、排期卡在 `scheduled`，闭环断在任务级 | 目标为 `published` 且当前为 `dispatching` 时**先落一次 `publishing` 再落 `published`**；排期侧同理（`scheduled` 先经 `publishing`）。契约不变 |
| **F-2**（高） | `scheduler/dispatcher.enqueue_schedule` / `publish_now` | A1 派生时已 mint `unified_post_id`，A3 建 `publish_jobs` 时又 mint 一个新的 → 契约 §6「幂等保证」的两层防线（唯一索引 + Adapter `find_existing()`）不是同一个键 | `enqueue_schedule` / `publish_now` 新增可选 `unified_post_id`：编排层把 A1 派生的键透传进来，不传才由 A3 兜底 mint |
| **F-3**（高） | `scheduler/dispatcher.finalize_pending` | 收敛期轮询**返回**可重试结果时去走 `pending_finalize → retrying`（契约无此边）→ 抛 `InvalidTransition`，既不再轮询也不推进，只能干等 30 分钟超时告警 | 收敛期只接受 `published` / `failed` 两个终态；其余结果一律**保持 `pending_finalize` 并重排下一次轮询**，同时把错误信息留库、告警一次 |
| F-5（中） | `scheduler/dispatcher._set_schedule_status` | `scheduled → published` 的兜底分支第二步必然抛异常（当前流程不可达），与 F-1 同源 | 与 F-1 一并修：`scheduled → published` 先经 `publishing` |

### 说明

- A6 的 3 个 `xfail(strict=True)` 钉桩用例已转为**正式断言**（用例名相应改为
  `test_sync_platform_published_result_converges`），全仓 **699 项全绿、0 xfail**。
- 端到端链路里的"合规判定"与"审批"仍是替身——A4 合规域与 A5 接口层/审批台尚未开工。

---

## [1.17.1] — 2026-09-22

**独立验证域（A6）交付：跨域契约一致性、端到端集成、风控与幂等演练，并修掉其中一处内容域缺陷。**

### 新增

- **`pulse/tests/`（65 项：62 通过 + 3 项 `xfail` 缺陷钉桩）**，全部离线（Fake Adapter / eager Celery / 桩文案）：
  - 契约一致性：**解析 `INTERFACES.md` 当外部真源**再对代码——字段集合与 `to_dict()` 往返、
    枚举与状态迁移表逐条比对、`options` 必填项行为验证、DDL 字段名、6 个队列任务名、11 条 REST 路径
  - 端到端集成：`brief → variant → 合规 → 审批 → 排期 → 发布 → 回执` 闭环可追溯（合规与审批当前为替身）
  - 风控演练：限流退避 / 认证失效 / 政策拒绝 / 异步超时四类演练，断言**降级行为**而非仅断言不抛错
  - 幂等演练：唯一索引 + `find_existing()` 两层防线、跨进程重放、重排不换键
  - 质量回归：固定 brief 集打分框架 + 基线文件（`PULSE_UPDATE_BASELINE=1` 重记）

### 修复

- **F-4（内容域）**：固定文案桩在缺素材时把中文注记拼进了 `caption.text`。契约 §2 要求
  `caption.text` 为英文主文案、中文只进 `text_zh`，故改为正文只留英文占位符 `TODO(need-real-data)`，
  中文说明（缺哪个位次、为何要补拍）改由缺口字段给出。
- **质量基线重记机制**：原实现只在基线文件不存在时才认 `PULSE_UPDATE_BASELINE=1`，
  文案有意改动后无法按提示重记；现在该环境变量始终生效。

### 未决（由 A6 报告、本版未修）

| 编号 | 归属 | 说明 |
| --- | --- | --- |
| F-1（阻断级） | A3 | 同步平台返回 `published` 时，`dispatching → published` 不在契约 §3.3 迁移表里，任务会卡住、闭环断在任务级 |
| F-2（高） | A3 + A1/A5 | A1 派生时已 mint `unified_post_id`，A3 建 `publish_jobs` 时又 mint 一个新的，两层幂等防线不是同一个键 |
| F-3（高） | A3 | 轮询返回"可重试错误"时会去走 `pending_finalize → retrying`（契约无此边），回执收敛中断，只能等 30 分钟超时告警 |
| F-5（中） | A3 | `_set_schedule_status` 里 `pending → published` 的兜底分支第二步必然抛异常（当前 eager 流程不可达） |

> 结论：**M1 的集成门禁尚未通过**。A4 合规域与 A5 接口层/审批台仍未开工；
> A2 与 A3 的任务级链路存在 F-1 / F-3 两条会断的路径。详见 `pulse/tasks/TASKS.md`。

---

## [1.17.0] — 2026-09-22

**W1 补全：内容生产域（A1）与调度/账号域（A3）交付——生成与调度两条腿接上。**

### 新增

- **内容生产域 `pulse/services/content/`（74 项单测）**：
  - `brief` 解析与严格校验（一次报全部错误；TikTok 被明确拒绝并说明原因）
  - 平台 Prompt 模板（**LinkedIn + YouTube 优先**，模板外置为数据），并有一条测试比对
    媒体域的 `CAPTION_SPECS`，防止两边规格漂移
  - 话题标签白名单（B2B 工业向；输出必含 `#`、不含空格；越界直接报错不静默丢弃）
  - 素材选用器：复用媒体域的位次召回与冷却策略，缺口一律标注 `TODO(need-real-data)`
  - 模型路由（贵模型写长文 / 轻模型改写与自评）+ **token 预算熔断**（默认 60k，超预算抛错而非截断）
  - Variant 派生：同一 `source_id` 派生多平台，每条都通过 `UnifiedPost` 契约校验
  - 固定文案桩 `StubCopywriter`：单测与本地跑通全程不调真实模型
- **调度域 `pulse/services/scheduler/`（137 项单测）**：eager 可测的 Celery 接线、
  `eta`/`countdown` 延迟投递与取消重排、令牌桶限流 + 发布冷却、**配额预检**
  （YouTube 1600 单位/次、日配额 10000，预检失败不投递）、best-time 表（返回带偏移的 `scheduled_at`）、
  账号停用即时熔断。出口消息恒为 `{job_id, unified_post_id}`，只传 ID。
- **账号与凭据域 `pulse/services/identity/`（63 项单测）**：账号模型与 OAuth 骨架、
  access/refresh 双生命周期与提前刷新、吊销、Vault/KMS 信封加密（业务层只见句柄不见明文）、
  Token 脱敏过滤器（日志中永不出现明文）。

### 说明

- 全仓测试 **360 → 634 项全绿**（shared 26 ｜ publish 80 ｜ media 166 ｜ console 88 ｜
  content 74 ｜ scheduler 137 ｜ identity 63）。
- **A1 由 root 直接实现**：本次按协同方案 spawn 的三个 A1 实例都没收到任务正文
  （委派通道投递失败，同批次的 A3 正常），为不阻塞 W1 出口由 root 接手，原因记入 `pulse/tasks/TASKS.md`。
- **跨域缺口（未在本版解决）**：媒体域的位次口径只覆盖 LinkedIn / Facebook / TikTok / VK，
  YouTube 虽是 P0-A 但没有画面口径，A1 对它的处理是"不猜顺序、人工配图 + 标注缺口"；
  YouTube 的文案分段结构亦为本项目自定（平台硬限制除外），待评审确认。

---

## [1.16.0] — 2026-09-20

**修复"库里一堆图却一张也召回不来"：位次召回改为逐级放宽、保证数量**（媒体库契约 v1.7.2 → v1.7.3）。

### 问题（实测数据）

召回要连过四道闸：品类 → 关键词 → **同档 95%** → 冷却。叠加之后，真实库（490 条素材）的实际产出：

| 平台 | 修复前 | 修复后 |
| --- | --- | --- |
| LinkedIn | **1 / 4** | 4 / 4 |
| Facebook | 3 / 4 | 4 / 4 |
| TikTok | 4 / 6 | 6 / 6 |
| VK | 4 / 4 | 4 / 4 |

最刺眼的是 LinkedIn 位次 4：**157 张候选被同档阈值砍到 4 张**，再被冷却清掉 14 张里的 4 张 → 一张不剩。

### 修复

- **逐级放宽补足数量**：`strict`（品类+关键词+同档）→ `same_category`（同品类）→
  `category_any_keyword`（同品类不限关键词）→ `whole_library`（全库）。
  够数就停，绝不留空。
- **按档位分批、各位次公平取用**：每轮所有位次都先在当前档跑一遍，
  避免靠前的位次用放宽档把靠后位次唯一匹配的那张图抢走；同一条素材不在同一帖里占两个位次。
- **放宽必须可见**：每个位次回传 `level` / `level_label` / `relaxed`，
  页面写明"这一格没有精准素材，这张是放宽补位，建议补拍"——
  不允许把补位图当精准匹配展示。
- **数量对不上如实报**：新增 `requested` / `shortfall`，页面显示"只召回到 X / Y 张"。
- **冷却不让路**：进冷却就是 15 天（B1/B12 不变），不因为凑数破例。

### 顺带修掉一个环境级缺陷

`ffmpeg_executable()` 原先只依赖 `imageio_ffmpeg.get_ffmpeg_exe()`，而它内部靠
"试跑一次 `ffmpeg -version`"判定二进制可用性，还带 `lru_cache`——
那次探测一旦被杀软/沙箱偶然拦住（Windows 上报 `WinError 5 拒绝访问`），
**结果会被记一整个进程**，于是整个控制台都以为"没有 ffmpeg"、视频再也入不了库。
现改为探测失败时**按路径**直接从 `imageio-ffmpeg/binaries/` 找二进制。

### 验证

- 真实库实测：四个平台全部足量（见上表），`shortfall` 全为 0。
- 全量测试 **360 项**全绿（新增 5 项：候选池阶梯、形态偏好、最宽松档、
  档位中文标注、窄位次靠全库档补足；另改写 1 项为"够料时必须填满 + 不够时如实报缺"两条）。

---

## [1.15.2] — 2026-09-15

**修复：双击启动器会留下两个控制台，旧进程继续吐旧页面**（上一版修复"看起来没生效"的真正原因）。

### 问题

1.15.1 修掉了「人员」入不了库的两道关卡，但用户重启后**页面还是旧的**。查下来：
机器上同时跑着**两个**控制台进程（一个是前一天 08:19 起的、一个是当天 13:14 起的），
两个都监听着 127.0.0.1:**8765**。

- 根因是 Windows 的 `SO_REUSEADDR` 语义：先启动的服务带 `SO_REUSEADDR`，
  后启动的进程**照样能 bind 成功**，于是两个进程同时"监听"同一端口，
  浏览器连上哪个全看运气。
- 启动器的端口探测恰恰是用 `bind` 试探的（`pick_port`），在 Windows 上被放行，
  所以它以为 8765 空闲、又起了一个。
- 于是"改了代码 → 用户重启 → 命中旧进程 → 还是旧页面"。页面 HTML 是进程启动时
  装载的，刷新浏览器没用。

### 修复

- `pick_port` 改成**先 connect 判活**：连得上就说明真有人占着，直接换端口。
- 新增 `probe_running_console` / `plan_start`：启动前先问端口上的 `/api/state`。
  - 同一版控制台已经在跑 → **只打开浏览器，不再起第二个进程**（重复双击变幂等）；
  - 跑着的是**旧版**（或老版本连 `version` 字段都没有）→ 在**新端口**启动最新版，
    并明确提示"请把旧的黑窗口关掉"。
- `/api/state` 新增 `version` 字段（启动器据此比对版本）。

### 验证

- 全量测试 **354 项**全绿（新增 7 项：SO_REUSEADDR 劫持下端口探测仍能识破、
  探针能读出同版本控制台、不会把别的程序错认成控制台、
  `plan_start` 的复用/换端口/未知版本三种决策、`/api/state` 暴露版本）。
- 现场复现与修后确认：杀掉两个旧实例 → 重启 → 运行中的控制台版本 `1.15.2`，
  页面里子类下拉**已无 `required`**，`/api/state` 的 `categories` 含「人员」；
  再对**正在运行**的控制台发一次页面同款请求（`process=人员` + 空子类）→
  识别 `vision`、品类 `人员`、子类为空、拿到入库凭据。

---

## [1.15.1] — 2026-09-15

**修复：品类选「人员」时无法入库**（没有子类的品类被两道关卡挡住）。

### 问题

在控制台里把品类选成「人员」（库里唯一没有子目录的品类）后，点「上传并入库」没有任何反应。

两道关卡各挡一次：

1. **前端**：子类下拉写死了 `required`，而「人员」只有一个 `value=""` 的「（无子类）」选项——
   浏览器把空值判成"未选择"，直接拦下整张表单（表现就是点了没反应）。
2. **后端**：`/api/describe` 把空的 `sub_process` 改写成"未分类"，于是
   `catalog.has("人员", "未分类")` 为假 → 用户手选的「人员」被丢掉 →
   页面提示"没能判断出品类"，人卡在这一步。

契约 §2.7 本来就写了"`sub_process` 可为空"，是实现没跟上。

### 修复

- 子类下拉**去掉 `required`**（品类本身仍必选）；空子类是合法值，不是"没填"。
- `/api/describe` **原样透传** `process` / `sub_process`，不再发明"未分类"；
  描述看不出品类时，正确回落到用户在页面上手选的品类（`category_source: manual`）。
- 入库链路（`/api/assets` → `MediaIngestor`）本来支持空子类，这次用 HTTP 层测试钉住。

### 验证

- 全量测试 **349 项**全绿（新增 2 项：子类下拉不得 required；HTTP 走
  `process=人员 & sub_process=` 时既要保住手选品类、又要落进 `人员/` 且不产生「未分类」）。
- 真实素材 + 真实视觉模型端到端：用库里的人员实拍 → 识别出 `人员`（`vision`）→
  拿凭据入库 → 描述落在 `RAG知识库/图片描述/人员/`、索引重建、**没有**多余的「未分类」目录。

---

## [1.15.0] — 2026-09-14

**支持 Photoshop 设计稿（`.psd` / `.psb`）：能入库、能识别、能预览、导出自动附 PNG**（媒体库契约 v1.7）。

### 问题

设计稿进不了素材库：`.psd` 不在入库白名单里，而且它**不是栅格格式**——
视觉接口只吃 PNG/JPEG，浏览器也不认识 Photoshop 文档，社媒更发不出去。
设计同事给的原稿因此只能在素材库外面流转。

### 修复

- **白名单**：`.psd` / `.psb` 按图片收，体积上限单独给 `MAX_PSD_BYTES`（200 MB，
  实拍图仍是 20 MB）——设计稿多层加无损通道，动辄上百 MB。
- **自己解 PSD，不装 Pillow**：新增 `pulse/services/media/psd.py`（纯标准库）。
  支持 PSD(1)/PSB(2)、位图/灰度/索引色/RGB/CMYK、8/16 位、原始与 RLE(PackBits) 压缩，
  有 alpha 通道时输出带透明 PNG。**不支持** 32 位浮点 / ZIP 压缩 / 多通道 / 双色调 / Lab，
  遇到即抛 `UnsupportedPsdError` 并给中文原因，不会悄悄给一张错图。
- **送模型 / 预览**：模型接口与浏览器都先拿到解出的合并图 PNG（最长边 1600 px 整数倍降采样），
  其余格式一律原样字节转发，零修饰口径不变。
- **导出**：原 `.psd` 与转换出的 `.png` **一起进包**，`说明.txt` 逐条注明
  "PSD 解出的合并图 → PNG，未做任何修饰"；解不出来时仍按字节复制原稿，只写"转换 PNG 失败"。
- 页面文案与上传框（`accept`）同步提示支持 PSD。

### 验证

- 全量测试 **347 项**全绿（新增 26 项：PSD 文件头/尺寸探测、原始与 RLE 解出的像素一致、
  RLE 重复段、灰度+alpha、CMYK→RGB、16 位取高字节、索引色调色板、降采样、PNG 结构校验、
  PSB 8 字节图层长度、真实长资源段跳过、不支持子集的中文报错、入库体积上限、导出附 PNG）。
- 端到端冒烟（真实调用视觉模型）：合成 PSD → 解出 64×48 合并图 → 转 PNG → 预览载荷
  `image/png` → 模型返回 `source=vision` 的描述，**4.6 秒**，证明链路可用。

---

## [1.14.0] — 2026-09-14

**素材库品类 / 子类调整同步：目录搬家不再打散控制台与平台位次**（媒体库契约不变，属数据与配置对齐）。

### 背景

业务侧重整了 `菲美得产品图片/` 的品类结构，RAG 描述库还停在旧目录上：

| 变化 | 内容 |
| --- | --- |
| 改名 | `铸件/阀体` → `铸件/壳体`（105 张）；`加工件/阀体` → `加工件/壳体`（30 张） |
| 挪窝 | `铸件/扫描` → `生产流程/扫描`（2 张）；`铸件/箱体_支座` 的浇注现场 → `生产流程/浇筑`（1 张） |
| 拆类 | `生产流程/涂装线` 拆出 `生产流程/黄模`（泡沫模样挂涂料 / 烘干，4 张） |
| 新建 | `生产流程` 下新增 7 个待补拍工序：下检 / 抛丸 / 清砂 / 熔炼 / 翻箱 / 造型 / 雕刻 |
| 素材进出 | 新增 `生产流程/发泡/2S4A0076.JPG`、`资质证书/` 5 张；删除 `铸件/管件/IMG_20220921_081133.jpg` |

### 修复

- **描述库跟着素材搬家**：142 份描述换目录 / 换文件名，216 份原地刷新头部
  （`source_file` / `source_path` / `process` / `sub_process`），共 153 份头部确实过期；
  重建 18 份 `00_汇总索引.md`，并给 7 个空工序补占位索引，控制台下拉框立刻跟上新品类。
- **孤儿描述隔离**：素材已不在库里的 2 份描述（`厂区_场景/厂房/20`、
  `铸件/管件/IMG_20220921_081133`）移出描述库，避免召回挑到"文件不存在的素材"。
- **asset_id 跟着迁移**：描述路径变了，素材 ID 就变，登记表（新图加权）与使用台账
  （15 天冷却）同步改写；已导出素材的冷却没有因为目录调整而丢。
- **位次口径跟上新品类**（`platforms.py`）：检测类位次把 `生产流程` 列入候选
  （扫描搬家后否则再也召回不到）；关键词补 `浇筑 / 黄模 / 涂料 / 浸涂 / 浆料`。

### 验证

- 全量测试 **321 项**全绿（新增 2 项：扫描搬去生产流程后检测位次仍能召回、
  浇筑与黄模两个新工序能被对应位次召回）。
- 真实素材库核对：358 份描述 ↔ 363 个媒体文件，**0 份描述找不到素材文件**；
  整库冷却中 12 张（含迁移 ID 后的两张）保持不变。

---

## [1.13.0] — 2026-09-13

**导出即进入冷却：点"导出这一帖的素材"后，包内素材开始计 15 天**（媒体库契约 v1.5 → v1.6）。

### 问题

导出**没有写台账**。冷却的唯一触发入口是每张素材卡片上的"标记已用于内容"按钮，
需要人工逐张去点。于是导出 → 召回 → 再导出，同一张图会被反复挑中，
页面"冷却中 N 张"永远是 0。

这与契约口径相反：契约 §2.1 写的是"素材**实际进入生成内容或发布**时调用
`RecallLedger.mark_used`"，而导出包就是原图 + 说明 + 文案，人拿着它去平台发——
**导出正是"进入发布"那一步**，本该触发冷却。

### 修复

- `/api/export` 成功后，把**真的复制进包**的素材写入台账；`content_id` = 导出目录名，
  同一次导出重复调用幂等，不会重复消耗冷却。
- 返回值新增 `used`（本次新计入冷却的素材 ID）与 `cooldown_days`；
  界面提示改为"已导出 N 个文件到：… ，M 张素材进入 15 天冷却"，并立即刷新冷却计数。
- **没复制成功的素材不记冷却**（文件缺失、复制失败），避免白扣 15 天。

### 验证

- 全量测试 **319 项**全绿（新增 3 项：导出后素材进入冷却、冷却期内不再被召回、
  没复制成功的素材不记冷却）。

---

## [1.12.0] — 2026-09-11

**先查重再识别：重复素材不再产生模型费用**（媒体库契约 v1.4 → v1.5）。

### 问题

原来的顺序是"**先识别、后查重**"：重复文件照样会被送去识别（图片约 2,000 token、
视频约 3,000 token），等识别费花完，才在入库那一步被拒。白花钱。

### 修复

- **把查重提到识别之前**。命中即直接返回"已在库中"，**完全不调用模型**。
- 查重范围不只是登记表：既有素材库（318 份描述、老图）**同样查**，按**内容哈希**判定，
  与文件名无关。
- **性能**：全库 1.34 GB / 336 个文件，不可能每次上传都重算哈希。
  实现为**先按字节数过滤**（`stat` 几百个文件仅数毫秒），只对尺寸相同的极少数文件真算哈希。

  实测（真实素材库）：

  | 场景 | 耗时 | 结果 |
  | --- | --- | --- |
  | 上传既有素材（2.16 MB 图） | **38 ms** | 命中，跳过识别 |
  | 上传既有视频（6.70 MB） | **41 ms** | 命中，跳过识别 |
  | 同一张图改 1 个字节 | 72 ms | 未命中，正常识别 |
  | 全新素材 | 65 ms | 未命中，正常识别 |

- **浏览器侧预查重**：页面用 `crypto.subtle` 先算 SHA-256 调 `/api/precheck`，
  命中则**连文件都不上传**——对 200 MB 的视频尤其省事。
  浏览器不支持时自动跳过；服务端在 `/api/describe` 里**再查一次**作为权威判定。

### 顺带修掉一个数据损失隐患

既能素材（老图）不在登记表里，所以光靠内容哈希查不出来。如果新上传一个**同名但内容不同**
的文件，原描述会被直接覆盖——**不可逆**。现在同名描述已存在时一律拒绝，
并明确写"拒绝覆盖"。

### 验证

- 全量测试 **316 项**全绿（新增 8 项：命中登记表/既有库都不调用模型、
  改一个字节不算重复、视频重复同样跳过、字节数过滤只哈希同尺寸文件、拒绝覆盖同名描述）。
- 真实素材库实测见上表。

---

## [1.11.0] — 2026-09-11

**实拍视频可被识别并入库**（媒体库契约 v1.3 → v1.4）。

### 先确认了一件事：接口不支持视频输入

实测三种送法都失败：

| 送法 | 结果 |
| --- | --- |
| `input_video` + `video_url` | `400 unknown variant input_video, expected one of input_text, o…` |
| `input_video` + `detail` | 同上 |
| 视频字节塞进 `input_image` | `400 unsupported image` |

所以视频必须**先抽静帧、再当多图**送模型。而本机原本没有任何 ffmpeg，
解 H.264 也不可能用纯 Python 做——新增依赖 **`imageio-ffmpeg`**（自带静态 ffmpeg 二进制）。

### token 实测（你关心的一点）

同一段实拍视频，不同抽帧配置：

| 抽帧配置 | 帧合计 | 输入 token |
| --- | --- | --- |
| 1 帧 @1280px | 132 KB | 791 |
| 4 帧 @1280px | 528 KB | 3,008 |
| **4 帧 @768px** | 261 KB | **1,184** |
| 6 帧 @768px | 393 KB | 1,750 |

服务端按像素量折算，所以**缩小尺寸比减少帧数更划算**。默认取 4 帧 @768px——
输入成本与一张原图（约 1,170）基本持平。

真实端到端一段 6.7MB / 2.2 秒视频：**输入 1,569 + 输出 1,481（含思考 1,190）= 3,050 token**，
耗时 12 秒。输出侧与图片同量级，**不需要额外调高描述上限**（4,000 够用，且已有截断自动放大）。

### 新增

- `pulse/services/media/video.py`：探测时长/分辨率、抽帧、错误分类。
  ffmpeg 来源优先级：`PULSE_FFMPEG` → `imageio-ffmpeg` → PATH。
- 描述器支持多帧输入（`describe_frames`）：系统提示里说明"这些是同一段视频的连续画面"，
  实测模型能正确写出"同一段约 2.2 秒视频的连续 4 帧，镜头自左向右平移"。
- 入库接受视频：描述文件按库里既有约定命名 **`<文件名带扩展>.md`**（如 `2.mp4.md`），
  头部 `content_type: "视频描述"`；视频不计入图片容量，单独统计。
- 控制台：上传接受 `image/*,video/*`；识别完成后显示**本次消耗的 token**
  （含思考 token），让成本可见。

### 配置

`PULSE_VIDEO_FRAMES`（默认 4）、`PULSE_VIDEO_FRAME_WIDTH`（默认 768）、`PULSE_FFMPEG`（可选）。

### 验证

- 真实视频端到端：抽帧 → 识别（`source=vision`）→ 入库为 `2.mp4.md`
  → 容量报告"视频 20 个、图片容量不变"。
- 仓库内新增 7KB 测试视频（ffmpeg 生成的测试图案），让抽帧链路**不依赖网络与模型**即可回归。
- 全量测试 **308 项**全绿（新增 21 项）。

### 注意

`imageio-ffmpeg` 自带 ffmpeg 二进制，**安装后 `.venv` 体积增加约 84 MB**。
这是视频识别的必要代价——没有解码器就无法从视频取画面。

---

## [1.10.3] — 2026-09-11

**确认并修复"token 超出限制"这条真凶**。

### 实测证据（12 张真实实拍图，覆盖 12 个品类）

| 指标 | 实测值 |
| --- | --- |
| 思考 token | 最少 264｜**最多 1199**｜平均 680 |
| 输出 token | **最多 1429**（上限 2000） |
| 撞上限次数 | 0 / 12 |
| 输入 token | 最多 1183（11MB 与 0.2MB 图片都是 ~1170，服务端自行压缩） |

结论：**输入侧没有风险**，但**输出侧只剩不到 40% 余量**。
这个模型是推理模型，思考也算输出 token——画面更复杂、带标牌文字时很容易越过 2,000，
一旦越界就是 `status=incomplete` + 正文为空 → 退回基础描述 → **入不了库**，
正是"视觉识别未完成，不能入库"的成因之一。

### 修复

- **默认描述输出上限 2,000 → 4,000**（`PULSE_VISION_MAX_TOKENS`）。
  注意这是**上限而非收费项**，调大不会增加正常调用的成本。
- **被截断时自动放大预算重试一次**：新增 `OutputTruncatedError` 与
  `escalated_budget()`（`max(上限×3, 上限+4000)`，封顶 16,000）。
  识别与短文生成两条链路都接上了——不再"一截断就退回"。
- `.env.example` 补上实测数据与说明。

### 验证

- 全量测试 **287 项**全绿（新增 5 项：截断异常类型、预算放大算法、
  截断后重试成功、二次仍截断则如实报错、默认上限余量）。

---

## [1.10.2] — 2026-09-11

**"视觉识别未完成，不能入库"给出真因** + 消除两个诱因。

### 问题

控制台报"视觉识别未完成，不能入库。请检查 .env 里的视觉模型配置，然后重新选图。"
——但**这句话把原因写死了**。实际可能是 Key 失效、超时、网络抖动、响应被截断，
只有第一种情况才该去看 .env。真因被埋在下面一行灰色小字里，很容易漏掉。

### 修复

- **失败时回传真实原因**：`/api/describe` 新增 `vision_error` 字段，
  页面把它直接写进门禁提示（`原因：<真实错误>`），不再笼统指 .env。
  没配 Key 时给出明确措辞"未配置 PULSE_VISION_API_KEY（见仓库根 .env）"。
- **新增"视觉模型自检"按钮**（上传区顶部，`POST /api/vision-check`）：
  一键真实调用一次模型，直接告诉你是哪一阶段不行——分 `config`（没配 Key）、
  `model`（模型不能识图）、`request`（鉴权 / 网络 / 截断）三种，并附服务端原文与处理建议，
  同时显示当前模型、接口地址、超时、Key 是否已配置。不用再翻 .env 猜。

### 消除诱因

- **网络抖动只重试一次**（超时 / 连接中断 / 网关 5xx / 429）：
  "大图超时"会让识别直接退回基础描述、进而入不了库，重试一次能挡掉多数偶发。
  鉴权类错误（401）不重试——Key 错了重试也没用。
- **默认超时 45s → 90s**：11MB 实拍图实测就要 13 秒，45 秒对大图偏紧。
  `.env.example` 已同步；已把本机 `.env` 的 `PULSE_VISION_TIMEOUT` 从 45 调到 90。

### 排查结论

用 5 张真实图片（含 11MB）跑通识别链路，**全部成功并拿到入库凭据**；
走真实 HTTP multipart 上传同样正常。自检也确认当前 `.env` **可用**。
所以那次失败不是配置问题，更可能是网络偶发——现在重试 + 自检按钮都能覆盖。

### 验证

- 自检接口三种情况实测：正常 → "可用"；错 Key → `HTTP 401 Invalid API key`；
  无 Key → "未配置 PULSE_VISION_API_KEY"。
- 全量测试 **282 项**全绿（新增 11 项，含重试行为与错误透传）。

---

## [1.10.1] — 2026-09-11

**修复禁用态按钮文字读不出来**（导出按钮"看不见"的根因）。

### 修复

- **禁用态按钮的标签与背景对比度只有 1.42:1**（可读性要求 ≥ 4.5:1），
  近乎白字配浅灰底——按钮看着就是个灰块，标签等于不存在。
  受影响的是两个**默认处于禁用态**的按钮：

  | 按钮 | 位置 | 何时可点 |
  | --- | --- | --- |
  | 上传并入库 | 上传区 | 视觉识别成功后 |
  | 导出这一帖的素材 | 召回区 | 执行召回后 |

  改为深灰字配浅灰底（**4.82:1**），禁用态依然可读。
  这是 1.5.0 给"上传并入库"加禁用样式时引入的，1.10.0 的导出按钮继承了同一个问题。
- **导出按钮位置下移**：原先排在召回结果**上方**，4 个位次的长图一出，
  按钮就被挤到看不见的地方。现移到结果**下方**，与"复制导出文件夹路径"并排成一条操作栏，
  视觉流程变成"召回结果 → 导出 → 生成短文"。
- 提示文案订正：原写"先在**下面**执行召回"，而召回表单其实在上面。

### 验证

- 新增 2 项**对比度守护测试**：直接解析页面 CSS 里的颜色并计算 WCAG 对比度，
  低于 4.5:1 即失败——这类"样式把文字洗掉"的问题以后会被测试挡住。
- 真实页面 JS 在最小 DOM 沙箱里跑通导出按钮全流程 **9/9**：
  召回前禁用、召回后可点、点击调用 `/api/export`、载荷带平台与位次、
  导出后显示落盘目录与复制路径按钮。
- 全量测试 **271 项**全绿。

---

## [1.10.0] — 2026-09-11

**召回结果加导出功能**（媒体库契约 v1.2 → v1.3）。

### 新增

- **素材包导出**：召回结果可一键导出成文件夹，落在素材库旁边的
  `菲美得产品图片/../Pulse导出/<平台名>_<时间>/`（可用 `PULSE_EXPORT_DIR` 改）。
  文件夹里是：

  | 内容 | 说明 |
  | --- | --- |
  | `01_…`、`02_…` | 按**位次顺序**复制的素材原图，视频一并带上，文件名带品类 |
  | `说明.txt` | 每个位次要什么画面、实际用哪张、画面描述、报告口径出处 |
  | `文案.txt` | 有短文时写入：正文 + 标签 + 第一条评论 + 英语母版 + 发布前自查 |

- **零修饰**：只做字节级复制（`shutil.copy2`），不裁不压不调色——报告 §0.1 取消了全部后期加工。
- **不覆盖**：重名目录自动加序号，绝不静默盖掉上一次导出。
- **所见即所得**：导出用的是页面**当前显示**的位次与素材（由页面原样回传）——
  导出时重跑召回会因加权随机挑出别的图。
- **缺失如实报告**：素材文件不在磁盘上时计入 `missing`、写进 `说明.txt`，
  界面显示"有 N 条素材没找到"，不静默少导。

### 验证

- 真实图库端到端：LinkedIn 导出 4 张共 9.6 MB，Facebook 正确带上
  **浇铸现场视频**（6.7 MB mp4）共 14.5 MB，文件名按位次排序，
  `说明.txt` 含位次用途与报告出处。
- 全量测试 **269 项**全绿（新增 18 项）。

---

## [1.9.0] — 2026-09-11

**按平台召回加上图片预览与短文生成**（媒体库契约 v1.1 → v1.2）。

### 新增

- **素材预览**：召回结果直接显示缩略图（`GET /api/asset-image?asset_id=…`），
  视频用可播放的 `<video>`。支持 `Range` 请求（206），否则视频拖不动进度。
  定位文件**不使用**描述头部的 `source_path`——那里是别的机器上的绝对路径
  （`D:/菲美得/…`）；改为从描述文件的相对路径推目录、按文件名查找，
  文件名只取 basename 且解析结果必须落在素材目录内（防路径穿越）。
- **短文生成**：`pulse/services/media/captions.py` 把报告 §2.1/§3 的文案模式固化成
  `CaptionSpec`，按平台生成并逐条校验。页面在召回结果下方给出生成面板，
  可填补充要求、生成后直接编辑复制。

| 平台 | 结构 | 长度 | 标签 | 语言 |
| --- | --- | --- | --- | --- |
| LinkedIn | 钩子行→痛点→能力证据→产品范围→CTA→标签 | 600–1,200 | 3–5 | 英语 |
| Facebook | 场景描述→一句结论→提问收尾→标签 | 150–400 | 1–2 | 英语 |
| TikTok | 钩子→一句结论→标签 | ≤150 | 4–5 | 英语 |
| VK | 企业介绍→工艺→产品→设备→合作方式 | 500–1,500 | 2–5 | **俄语**（另存英语母版） |

- **校验回显**：长度、标签数与规范、emoji 数、禁用语（报告 §8.3）、
  未核实参数（`find_unverified_claims`）、外链位置、VK 俄语、折叠区。
  校验**不阻断**生成，只把结果如实标出，由用户判断。
- **不做静默降级**：模型不可用或输出不完整时直接报错，不返回模板拼凑的文本。

### 修复

- **短文生成返回空正文**：`deepseek-v4.1-flash` 是推理模型，写一篇 LinkedIn 短文时
  思考就吃掉 4,000 tokens，把输出预算耗尽、正文一个字都没出，而错误只报
  "返回内容不是 JSON"，完全没法排查。实测后修三处：短文思考强度设为 `low`、
  输出预算单独放宽到 8,000（`PULSE_CAPTION_MAX_TOKENS`）、
  并新增 `check_response_complete` 把 `status=incomplete` 的原因直接说清楚。
- `_loads_json_object` 解析失败时带上原文片段（截断类问题一眼可辨）。
- 外链校验原先按"是否需要首条评论"判断，逻辑写反了；改为由 `link_in_body_allowed`
  决定（LinkedIn / Facebook / TikTok 正文不得有链接，VK 允许）。
- `VisionDescriber._post` 的 HTTP 调用抽成模块级 `post_json`，描述与短文共用，
  避免两处各写一份请求与报错逻辑。

### 验证

- 真实图库 + 真实模型端到端：LinkedIn 四张位次图全部预览成功（回传字节数与磁盘文件一致）；
  四个平台短文全部生成，LinkedIn 1,162 字符 / 5 标签、TikTok 132 字符 / 5 标签、
  VK 1,163 字符俄语，校验基本全绿。
  Facebook 生成 416 字符、超出 400 上限——校验如实标出「！长度」，
  这正是校验该起的作用。
- 全量测试 **251 项**全绿（新增 31 项）。

---

## [1.8.1] — 2026-09-11

**仓库整理：清除开发过程遗留文件，并让全部文档版本与计数对齐**。

### 清理

- 删除 `Pulse海外社媒Agent开发文档_v0.2.1.docx`——已被 **v0.3** 完全覆盖
  （v0.3 在其基础上新增媒体资产库与召回策略、FR-15~FR-19）。
  `AGENTS.md` §1 文档优先级已同步改指 v0.3；旧版仍可从 git 历史取回。
  这是沿用本项目既有做法（v0.2 曾在 v0.2.1 到位后被删除）。
- 删除仓库内 13 处 `__pycache__`／`.pyc` 与素材工具目录下 1 处缓存。
- 删除工作区根的两张开发期控制台预览图（非交付物）。

### 版本与计数对齐

- `README.md`：头部"当前版本"由 V1.0.0 改为 **V1.8.0**；标签/发布示例、
  分支约定由 1.0 改为当前值；素材计数订正为
  **318 份素材描述 + 13 份汇总索引**、实拍素材 341 个文件。
- `pulse/tasks/TASKS.md`：版本管理节由 V1.0.0 更新为 **V1.8.0 / 契约 1.1**；
  基线测试计数 20 → **21 项**；补记本轮整理清单。
- `pulse/docs/dispatch/A1_content.md`、`A6_verifier.md`：素材计数与基线计数对齐；
  新增"`社媒成片/` 17 张已停用图不得补描述"的说明。
- `AGENTS.md`：文档优先级清单改指 v0.3；素材文件数订正。
- `.gitignore`：注释中的素材计数订正。

### 记录

- 在 `README.md` §5 与 `TASKS.md` 版本管理节写明**版本漂移教训**：
  1.4.1–1.7.1 期间只打 git tag、未同步 `pyproject.toml` / `pulse.__version__` /
  `CHANGELOG.md`，而守护测试看不到 tag，导致漂移未被发现。
  发布时**四处必须同时改**。

### 验证

- 全量测试 **220 项**全绿；`pulse/__version__` 与契约版本输出 `1.8.1 1.1`。
- 核对项：仓库内无 `__pycache__`／`.pytest_cache`；`git status` 除本次改动外干净。

---

## [1.8.0] — 2026-09-11

**契约 v1.1：VK 转正式运营**，并补齐 1.4.1–1.7.1 的版本元数据与变更记录。

### 契约变更（v1.0 → v1.1）

- **VK 由"冻结"转为正式运营（P1）**。依据 VK 法务评审通过的结论
  （《菲美得_四平台推荐风格与方式报告_v1》§8.1，2026-09-11），用户同日确认转正。
- `Platform` 枚举新增 `VK = "vk"`；TikTok 维持"暂不投入"，**仍不入枚举**。
- 新增 VK 必填项 `options.owner_id`（**必须为负数的社区 ID**，正数会发到个人墙，已拦截）
  与可选 `from_group`（布尔）。
- 平台优先级更新为：P0-A = LinkedIn + YouTube；**P1 = Reddit + Facebook + VK**；
  P2 = Instagram；暂不投入 = TikTok。
- **附带留痕义务**（写进 AGENTS.md §3.4）：每季度制裁名单筛查、新询盘出口对象筛查、
  俄语审校记录、VK 独立素材台账。法务通过 ≠ 从此不用管。
- VK 是唯一非英语平台，对外文案为俄语、由英语母版翻译派生。
  契约中已注明该口径，但**未**在代码层强制校验（`Caption` 目前只有 `text` / `text_zh`）。

### 修复

- **版本元数据漂移**：`pyproject.toml` / `pulse.__version__` / `CHANGELOG.md`
  此前停留在 1.4.0，而 git tag 已到 v1.7.1。本次一次性追平到 1.8.0，
  并补写 1.4.1–1.7.1 的变更记录。

### 验证

- 契约基线 **21 项**全绿（`test_02` 由"排除 VK"改为"包含 VK、排除 TikTok"，
  新增 `test_02b` 校验 VK 社区 ID 规则）。
- 全量测试 **220 项**全绿。

---

## [1.7.1] — 2026-09-11

**区分"位次为空"是没素材还是在冷却期**。

### 修复

- 按平台召回时，某个位次挑不到图可能是两种情况：真的没有这种画面，或者有但都在
  15 天冷却期内。原来一律提示"建议补拍"，会让人白跑一趟。现在接口返回
  `blocked_by_cooldown`，两种情况的页面提示分开。

### 验证

- 新增 2 项测试；全量 219 项通过。

---

## [1.7.0] — 2026-09-11

**召回改为按平台下拉选择**。

### 新增

- `pulse/services/media/platforms.py`：把《四平台推荐风格与方式报告》§3 里
  "每个平台该配哪些画面、几张、什么顺序"变成可执行数据。四个平台各一组**画面位次**。
- 召回支持 `platform` 参数，按位次逐格挑图；位次挑不到就留空并提示补拍，
  不拿别的图凑数。页面回选区改为"目标平台下拉 + 每格条数 + 可选关键词"。

### 修复

- **汇总索引文件被当成图片素材**：原判定只比对固定文件名 `00_汇总索引.md`，
  而库里存在 `00_发泡工段汇总索引.md` 这类异名索引，会被召回并虚增容量统计。
  现改为按 `00_` 前缀 + 头部 `content_type: 汇总索引` 双重判定。

### 验证

- 新增 18 项测试；全量 218 项通过。

---

## [1.6.0] — 2026-09-11

**品类改由图片自动判定，修复上传表单列宽错位**。

### 新增

- `pulse/services/media/categories.py`：品类清单由目录扫描得出（不硬编码）；
  品类判定优先级为"模型判定 → 关键词兜底 → 调用方已选 → 留空待人工"。
- 识别时把既有品类清单喂给视觉模型，要求只能从清单里选；控制台的品类/子类改为下拉框。

### 修复

- **上传表单列宽错位**：原布局用 `grid-template-columns: repeat(auto-fit, minmax(180px,1fr))`，
  列数不确定导致列宽忽宽忽窄、标签基线对不齐。改为四列固定网格 + `minmax(0,1fr)`，
  标签统一 20px 行高、输入框统一 36px 高。
- 目录名与描述头部不一致的问题（如 `人员/会议与培训`、`发泡（白模成型）`）：
  位次匹配改为只锁定顶层品类，细分靠关键词。

### 验证

- 新增 25 项测试；全量 201 项通过。前端逻辑经最小 DOM 沙箱 17/17 验证。

---

## [1.5.0] — 2026-09-11

**入库许可：必须先完成视觉识别才允许入库**。

### 新增

- 识别成功签发入库凭据 `vision_ticket`，绑定图片内容哈希、有效期 1 小时；
  入库无凭据一律 **403**。前端按钮在识别成功前为灰色不可点，
  **服务端同样校验**，绕过页面直接调接口也进不来。
- 应急开关 `PULSE_MEDIA_REQUIRE_VISION=0`（仅限视觉服务长时间故障时使用）。

### 验证

- 真实图片端到端：未识别入库 → 403；识别后带凭据 → 200。
  前端状态机经 DOM 沙箱 13/13 验证；全量 176 项通过。

---

## [1.4.1] — 2026-09-11

**修复视觉识别 400**。

### 修复

- **根因**：OpenCode Go 强制要求 `x-opencode-session` 请求头，缺失时任何请求都返回
  `400 MissingSessionID`。与密钥、模型、请求体格式均无关。
- 请求自动附带会话头（可用 `PULSE_VISION_SESSION` 覆盖）。
- **报错不再只说 "400 Bad Request"**：新增 `VisionAPIError`，把服务端错误类型、
  原文与中文处理建议一并抛出。
- 默认模型改为用户指定的 `deepseek-v4.1-flash`（实测可识图）。

### 验证

- 自检显示"可用"；真实图片端到端 `source=vision`；全量 167 项通过。

---

## [1.4.0] — 2026-09-11

**视觉模型接入改为 OpenCode Go + DeepSeek，并新增配置自检**。

### 变更

- **接入形态**：OpenCode Go 使用 Responses API（`https://opencode.ai/zen/go/v1/responses`），
  描述器同时支持 `responses` 与 `chat`（`/chat/completions`）两种形态，用
  `PULSE_VISION_API_STYLE` 切换，默认 `responses`。
- **默认模型**：`deepseek-v4-flash-vision-exp`。模型目录显示
  `deepseek-v4-flash` / `deepseek-v4-pro` / `deepseek-flash` **只支持文本输入**，
  拿它们识图会直接失败，因此配置成这三个模型时会在调用前拦截并给出中文提示。
- **配置自检**：新增 `python -m pulse.console.launcher --check-vision` 与
  `检查视觉模型.bat`，用一张 8×8 探针图验证"地址 / 密钥 / 模型能否识图"，
  失败时区分 config（未填 Key）、model（模型不支持图片）、request（网络或鉴权）三个阶段。
- **随仓库提供空配置**：`.env`（已 gitignore，Key 留空待填）与 `.env.example`（含说明）。

### 验证

- 未填 Key：自检返回"未配置 PULSE_VISION_API_KEY"。
- 用无效 Key 实测：接口返回 `401 Unauthorized`（`/zen/go/v1/responses`），
  证明地址与请求形态正确，只差有效 Key。
- 测试基线：**161 项全绿**（1.3.0 的 156 项 + 本次 5 项）。

---

## [1.3.0] — 2026-09-11

**素材描述自动生成：上传图片不再需要手填描述**。

### 新增

- **描述生成模块** `pulse/services/media/describe.py`：
  - 视觉模型路径：调用 OpenAI 兼容的多模态接口识别画面（配置 `PULSE_VISION_API_KEY`
    即启用），提示词强制"只描述肉眼可见内容，禁止推测材质 / 公差 / 单重 / 产能"；
  - 基础信息兜底：未配置模型时，用文件名、拍摄时间、分辨率、品类等**可见事实**
    自动拼装描述，并明确提示"画面内容待补充"；
  - 参数防编造：`find_unverified_claims` 检出模型输出的牌号 / 吨位 / 公差 / 产能等
    画面不可见参数，作为警告返回人工核对（AGENTS.md §3.7）。
- **控制台交互改造**：上传表单不再要求手填摘要 / 关键词 / 细节；选择图片或切换品类即调用
  `POST /api/describe` 自动生成并回填（仍可直接修改）；入库接口在描述为空时自动生成。
- **配置样例** `.env.example`：视觉模型地址 / 密钥 / 模型名 / 超时。
- **测试** 13 项（`pulse/services/media/tests/test_describe.py` 9 项 + 控制台 4 项）。

### 说明

- 未配置视觉模型不报错：自动降级为"基础信息描述"；模型调用失败也会降级并在页面提示原因。
- 图片尺寸解析用标准库完成（PNG / JPEG / GIF / BMP / WebP），不新增第三方依赖。
- 测试基线：**156 项全绿**（1.2.0 的 143 项 + 本次 13 项）。

---

## [1.2.0] — 2026-09-11

**一键启动：给非技术同事的素材库控制台入口**。

### 新增

- **双击启动**：仓库根目录 `一键启动_素材库控制台.bat`——自动进入仓库目录、
  调用 `.venv` 解释器、挑选空闲端口、自动打开浏览器，并用中文提示启动状态与容量预警。
- **一键建快捷方式**：`创建桌面快捷方式.bat`——在桌面生成「Pulse素材库」图标，
  以后从桌面双击即可。
- **启动器模块** `pulse/console/launcher.py`：路径解析（缺目录时给中文提示，不抛栈）、
  端口挑选（8765 被占用时自动换端口）、地址构造、浏览器自动打开；
  `python -m pulse.console.launcher` 也可直接调用。
- **页面「三步上手」引导**：控制台首页顶部说明上传、看预警、标记使用三个动作。
- **测试** 10 项（`pulse/console/tests/test_launcher.py`）。

### 说明

- 台账文件默认写到 `.pulse/media_ledger.sqlite3`，已加入 `.gitignore`，不会污染仓库。
- `.bat` / `.cmd` 在 `.gitattributes` 中固定 CRLF，避免 cmd 解析异常。
- 测试基线：**143 项全绿**（1.1.0 的 133 项 + 本次 10 项）。

---

## [1.1.0] — 2026-09-11

**素材库入库与召回策略（新增媒体资产域 + 图形化控制台）**。

### 新增

- **媒体资产库域** `pulse/services/media/`：
  - 素材目录扫描与描述解析：`catalog.py`
  - 使用台账（sqlite，幂等）：`ledger.py`
  - 召回策略（15 天冷却 + 新图加权 + 加权随机采样 + 容量预警）：`policy.py`
  - 实拍图入库（写描述 MD、重建汇总索引、内容哈希查重）：`ingest.py`
  - 新增素材登记表：`registry.py`、策略配置：`config.py`
- **图形化素材库控制台** `pulse/console/`：纯标准库 HTTP 服务 + 内嵌页面，
  支持上传入库、容量红色预警、冷却状态查看、模拟召回与"标记已用于内容"。
- **素材库契约** `pulse/contracts/MEDIA_LIBRARY.md`（媒体域接口与业务规则）。
- **测试** 32 项（`pulse/services/media/tests/` 26 项 + `pulse/console/tests/` 6 项）。

### 业务决策（2026-09-11 确认）

- **冷却触发口径**：只有素材**实际进入生成内容 / 发布**才计入冷却；检索命中不计。
- **品牌级素材池**：素材池按品牌隔离，当前品牌 = `沧州菲美得`。
- **红色预警阈值**：可召回容量低于 **112 张**（约一周用量）即红色预警。
- **存量口径**：既有图库全部视为**老图**，不论此前是否被使用过，不享受新图加权。
- 既有图库无入库时间，故新增素材登记表 `_媒体登记表.json` 区分新图 / 老图。

### 说明

- 测试基线：**132 项全绿**（1.0.0 的 100 项 + 本次 32 项）。
- 工业件铁律（AGENTS.md §3.6）在入库层强制执行：仅接受实拍图，不接受文生图产品图。

---

## [1.0.0] — 2026-09-10

首个冻结版本：**接口契约冻结 + 发布网关域交付**。

### 新增

- **工程接口契约 v1.0（冻结）**：`pulse/contracts/INTERFACES.md` 定义统一发布对象 `UnifiedPost`、
  平台白名单（VK / TikTok 不得进入枚举）、素材 `license_status` 规则、`ErrorClass` 三分法
  （可重试 / 不可重试 / 轮询）、ID 前缀与时间前缀规范、`PublishResult` "受理 ≠ 发布" 语义。
- **跨域共用类型**：`pulse/shared/`（`models`、`enums`、`ids`、`__init__`）与 20 项契约基线测试。
- **发布网关域（A2）**：`pulse/services/publish/`
  - 网关主流程与幂等键透传：`gateway.py`
  - 状态机与本地存储：`state.py`、`store.py`
  - 平台适配器：LinkedIn、YouTube，以及测试用 `fake.py`；统一基类与错误模型：
    `base.py`、`errors.py`
  - **半自动兜底**（P0 能力，非降级方案）：`semi_auto.py`
  - 传输层：`transport.py`
  - 域内单元测试：适配器、契约形状、网关、待定终结、半自动（共 80 项）
- **多 Agent 协同治理基线**：`AGENTS.md`（目录所有权与铁律）、`pulse/docs/多Agent协同开发方案.md`
  （分工原理与波次设计）、`pulse/docs/dispatch/`（A1–A6 派工单）、`pulse/tasks/TASKS.md`（任务板）。
- **版本管理与持续集成**：`.gitattributes`（统一 LF）、`.github/workflows/ci.yml`
  （`main` 推送与 PR 跑全量 pytest，`v*` 标签自动创建 Release）。

### 说明

- 测试基线：**100 项全绿**（`pulse/shared/tests` 20 项 + 发布网关域 80 项），
  运行方式 `python -m pytest -p no:cacheprovider`。
- 平台优先级：P0-A = LinkedIn + YouTube；P1 = Reddit + Facebook；P2 = Instagram；
  **VK 冻结**（合规红线）；TikTok 暂不投入。
- 业务数据（`菲美得产品图片/`、`外贸公司/`、`RAG知识库/`）属项目数据，不入代码库。

### 待办（不在 1.0.0 范围内）

- A1 内容生产域、A3 调度与账号域仍在并行开发中，交付后进入 1.1.0。
- A4 合规 / A5 平台前端 / A6 独立验证于 W2 波次启动。
