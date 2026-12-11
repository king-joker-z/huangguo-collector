# 全量审核报告（2026-12-11，基线 2.2.0 工作树）

本轮为只读审核：不改代码、不启服务做 UI 复现。方法为逐文件精读 + 交叉验证 + 全量测试与编译检查。
所有结论都带 `文件:行号` 证据；标 **（潜在）** 的是需要特定条件才触发、未在运行中复现的项。

审计范围：`app/`（后端 60+ 文件，约 2.6 万行）、`web/`（app.js 7431 行 / style.css 2051 行 / index.html）、
`tests/`（47 个测试文件、477 条用例）、`Dockerfile*`、`docker-compose*`、`.github/workflows/*`、脚本与依赖。

---

## 0. 结论摘要与优先修复顺序

项目整体工程质量**高于一般个人项目**：477 条后端测试全绿、编译通过、路由已按域拆分、进度契约已抽象、
HLS 代理有 HMAC 签名与重定向白名单、路径/子进程/SQL 基本都做了防护。**没有发现可直接利用的 SQL 注入、
命令注入或任意文件读写**。

但仍存在几类实打实的问题，按“会造成数据错误或安全问题”的优先级排列：

**P0（先修，影响数据正确性或暴露面）**
1. **单连接 + 跨线程事务泄漏**：一个线程在 `transaction()` 中时，其它线程的 `execute()` 写会被并进同一事务，事务回滚时这些“看起来已提交”的写入会静默丢失（可能造成字幕重复认领/双份翻译、任务状态错乱）。见 D1。
2. **无鉴权 + 无 CSRF + 可配置地址导致 SSRF**：`/api/creator-subs`、`/api/film/video` 会把用户 URL 原样在服务端请求（可打内网/云元数据）；所有无 body 的 POST 可被任意网页跨站触发。见 S1、S3。默认绑 127.0.0.1 缓解，但一旦按文档允许局域网访问即放大。
3. **进度/终态口径错误**：写真标签、写真扫描、封面补全、标题翻译多处把“已处理”当“成功”写进 `done`，失败被 `progress` 契约钳成 0；写真扫描在细节阶段被停止仍报 `done`。用户会看到“100% 完成、0 失败”的假象。见 T1–T4。
4. **下载完成判定过松**：时长无法校验（远端 ffmpeg 回退、#EXTINF 解析失败）时仍标记 `done` 并清更新标记，被 CDN 静默截断的残片可能入库。见 P2。

**P1（体验/可靠性，明显但不致命）**
- HLS 分片下载期间**取消/暂停/停机不生效**（`should_cancel` 只看 canceled，不看 paused/stop_event）。见 P1。
- 部署可复现性：base 镜像 tag 不可变检测是坏的（manifest 永远存在）、**依赖全部 `>=` 无锁定**、**CI 不在 PR 上跑**、**容器 root 运行**、测试依赖 httpx 进生产镜像。见 Q1–Q5。
- 写真采集/合并 stop→重新入队可能并发出两个 worker；ASR 模型常驻不释放；调度器同一 tick 只跑一个到期任务。见 T5–T7。

**P2（结构/清理）**
- 前端 `libraryAbort` 死代码导致搜索并发全表扫描、`loadPhotoList` 与 `renderToken` 竞态、失败横幅一旦关闭永不恢复。见 F1–F3。
- `db.py` / `app.js` 超大文件、重复排序表、N+1 写、缺索引等。见 D5–D7、F8。

> 说明：现有 `docs/architecture-audit-2026-12.md` / `docs/progress-refactor-2026-12.md` 是 2.0.2→2.2.0 的
> 历史审计与改造记录。本报告是**对当前 2.2.0 工作树的独立复核**，不重复其描述，只列当下仍成立的问题。

### 验证基线（本轮实跑）
- `python -m unittest discover -s tests -t . -q` → **Ran 477 tests, OK**（Python 3.14.0，36s）。
- `python -m compileall app` → 通过。
- `node --check web/app.js` → **未执行**：本机没有 node。
- 版本单源一致：`app/config.py:10` = `2.2.0`，`index.html` 用 `?v=__VERSION__`，两个 compose 标签 = 2.2.0。
- 工作树处于“路由拆分后未提交”状态：`git status` 显示 `app/api_routers/{art,covers,creator_subs,dramas,duplicates,images,playback,scan,schedules,settings,subscriptions,system,tags,title_sync,title_translate,updates}.py` 全部是未跟踪文件。见 Q13。

---

## 1. 安全（S）

前提：**服务没有任何登录/鉴权（设计如此）**。`app/main.py` 只挂了 GZip 与慢请求两个中间件，没有认证、
没有 CORS、没有 CSRF、没有安全响应头。默认监听 `127.0.0.1`（`app/main.py:34-49`），这是主要缓解措施；
但 `docker/entrypoint.sh:14-18` 在容器内监听 `0.0.0.0` 且 `--forwarded-allow-ips="*"`，是否对外由宿主机端口绑定决定。

### S1（High，已确认）SSRF：`/api/creator-subs` 与 `/api/film/video` 服务端请求任意用户 URL
- 位置：`app/api_routers/creator_subs.py:90-110`、`:235-246` → `app/creators.py:71-122`、`:125-154`
  → `app/adapters/ph.py:220-238`、`app/adapters/ph.py:198-200`。
- 证据：`creator_from_url()` 直接取用户 URL 的 `parsed.netloc` 拼 `page_url`（`ph.py:237`），
  `creators.add()` 对 `page_url`/`profile_url` 调 `scraper._get_text(candidate)`（`creators.py:85`）；
  `add_video()` 保留任意 `http(s)` 地址后 `scraper.fetch_detail(site_id, url=url)`（`creators.py:154`）。
  `HttpClient.get_text`（`scraper.py:87-91`）用 `requests` 自动跟随重定向，**没有 host/IP/scheme 白名单**。
- 影响：任意能访问该服务的客户端（局域网内任一台，或反代暴露时）可以 `POST {"url":"http://169.254.169.254/..."}`
  让服务器请求内网/云元数据/本机端口，并回显解析结果（标题、封面等）→ 半盲 SSRF + 跟随重定向。
- 修复：在 `creator_from_url`/`add_video`/`fetch_detail` 校验 host 必须等于 `site_base` 的 host（或显式允许列表）；
  在 `HttpClient.request` 解析目标 IP，拒绝 loopback/私网/link-local/`169.254.169.254`，并像 `hlsproxy._fetch_upstream`
  那样逐跳校验重定向。

### S2（Medium，已确认）可配置 `ph_base` 造成的两步 SSRF
- 位置：`app/api_routers/system.py:156-171`（`/api/site-check`）→ `app/settings.py:97-106`（`_validate_url` 接受任意 host）。
- 影响：`PUT /api/settings`（无鉴权）先把 `ph_base` 设成内网地址，再 `GET /api/site-check?source=ph` 让服务器连内网。
- 修复：同 S1 的出网防护；探测前校验目标不是私网/环回地址。

### S3（Medium，已确认）无 body 的状态变更 POST 可被跨站触发（CSRF）
- 位置：`app/main.py:83-130`（无 CORS/CSRF/Origin 校验）；典型无 body 的 POST：
  `tasks.py:195-204`（`/downloads/pause|resume`）、`scan.py:50-78`（`/scan`、`/scan/cancel`）、
  `dramas.py:255-258`（`/open-root`）、`/tasks/{id}/(pause|resume|cancel|bump)`、`/photos/scan/stop` 等。
- 影响：用户访问恶意网页时，`<form method=POST action="http://127.0.0.1:8765/api/scan">` 这类“简单请求”无需预检
  就能让服务器执行（暂停下载、取消任务、开始扫描、在宿主机打开文件夹等）。带 JSON body 的接口因无 CORS 预检会被浏览器拦。
- 修复：所有状态变更路由要求 JSON body 或自定义头（如 `X-Requested-With`），加 CSRF token，校验 `Origin/Referer`；
  补 `X-Frame-Options`/CSP 防点击劫持。

### S4（Medium，潜在/按设计）`download_root` 允许任意绝对路径并可被 mkdir 创建
- 位置：`app/settings.py:109-115`（只校验 `os.path.isabs`）、`app/settings.py:430-434`（`root_for` 里 `mkdir(parents=True)`）、
  `app/api_routers/settings.py:198-227`。
- 影响：无鉴权客户端可把下载根设为任意绝对路径（含 UNC 共享），触发服务端在该处建目录、写文件、探测 SMB。
- 修复：限制下载根在允许的基目录内，或改为只能由环境变量/管理员设定。

### S5（Low）若干输入未校验 → 500 / 信息面
- 多处 `int()`/`max(0,int(...))` 直接作用于 body 字段，非数字即 500（`covers.py:32`、`images.py:39`、
  `creator_subs.py:100,209`、`dramas.py:176,265`、`photos.py:141,185,346,436,511,522`、`subtitles.py:95,96,101`）。
  建议统一 try/except 返回 400（`tasks.py:232-236` 已是正面例子）。
- `/api/subtitles/test-asr` 接受任意本地路径（`subtitles.py:182-206`），建议限制在下载根内。
- `/api/photos/{id}/pdf` 直接 `FileResponse(pdf_path)`（`photos.py:569-581`）未做根目录包含校验（当前 `pdf_path` 内部生成，**潜在**）。
- `/api/health`、`/api/logs/tail` 回显绝对路径与可能含 token 的日志（`system.py:124-153,280-298`）。
- `/covers`、`/avatars` 用 `StaticFiles` 默认跟随符号链接（`main.py:167-169`，**潜在**，需本地落盘符号链接）。

---

## 2. 数据完整性（D）

### D1（High，已确认）单连接 + 跨线程事务泄漏：并发写入可能被静默回滚
- 位置：`app/db.py:426-438`（全进程一条连接、`check_same_thread=False`）、`app/db.py:727-748`（`execute/_commit`）、
  `app/db.py:750-793`（`transaction()`）、`app/db.py:3343-3366`（`enqueue_subtitle_jobs` 直接用 `self.conn.execute` 写）。
- 证据：`transaction()` 在 `yield` 期间**不持有 `self.lock`**；其它线程 `execute()` 取 `self.lock` 后在**同一连接**上执行，
  `_commit()` 因全局 `_txn_active>0` 直接 `return` 不提交。扫描分页事务（`scan.py:486`）回滚时，会把期间
  字幕 worker 的 `claim_next_subtitle_job` / 照片 `update_set` / 任务状态等写入一起回滚。
  另外 `enqueue_subtitle_jobs` 在事务里绕过 `self.lock` 直接用 `self.conn.execute`，两个线程可能同时驱动同一连接。
- 影响：被认领为 `running` 的字幕任务回滚成 `queued` → 另一个 worker 再领一次 → 重复 LLM 花费、两线程写同一 `.zh.srt`；
  其它“成功返回”的写也可能丢失。
- 修复：写入子系统各自持线程本地连接（WAL 允许并发读），或把所有写收口到单一写者并尊重事务边界；
  至少让 `execute()` 在 `_txn_active` 时排队；`enqueue_subtitle_jobs` 改走 `self.execute`。

### D2（High，已确认）分页“原子”写入被吞异常破坏
- 位置：`app/scan.py:486-492`（`with self.db.transaction(): ... try: upsert_card() except: log; continue`）。
- 影响：`transaction()` 文档明确“吞掉单条错误只提交成功部分”。`upsert_card` 是多语句（dramas/触发器/_sync_drama_excluded/
  resolve_title_group），中途失败会留下半截行。既然要“整页回滚”，就不该在页内吞异常。
- 修复：改用 `upsert_cards_page(atomic=True)` 并让异常中止该页，或改为逐条容错、不做页事务。

### D3（Medium）写真写库非原子（先删后插、SELECT-then-INSERT）
- 位置：`app/photo_db.py:216-261`（`upsert_set`）、`app/photo_db.py:401-414`（`replace_images`）、`app/photo_db.py:104-136`。
- 影响：`replace_images` 先 `DELETE` 再逐张 `INSERT`（各自提交），中间崩溃/异常 → 套图变成 0 张图；
  `upsert_set` 的 SELECT 后 INSERT 有 `UNIQUE(source,site_id)` 并发竞态。建议包 `with db.transaction()` 或单语句 `ON CONFLICT`。

### D4（Medium，潜在）迁移用 `executescript` 会中途提交 DDL
- 位置：`app/db.py:569-708`，尤其 `DROP TABLE dramas` / `RENAME` 后 `self.conn.executescript(SCHEMA)`（`:686`）。
- 影响：`executescript()` 执行前隐式 `COMMIT`，DROP/RENAME 先被提交；后续失败时 `except` 回滚无法撤销已提交的 DDL，
  可能留下缺索引/触发器的半迁移状态；DROP 与 RENAME 之间被强杀会丢 `dramas` 表。
- 修复：整套重建放进显式 `BEGIN…COMMIT`，并用迁移版本行做幂等保护（升级前先备份 `data/huangguo.db`）。

### D5（Medium）热路径 N+1 与缺索引
- `scan` 每张卡都跑 `_sync_drama_excluded` + `resolve_title_group`（`db.py:871-1013`，含相关子查询）→ NAS 上扫描极慢。
  建议按 title_key 批量解析、仅在标签/模块变化时重算排除。
- `retry_failed` 每条任务 2 次 commit（`downloader.py:379-407`），建议包一个 `transaction()`。
- `subtitle_path_busy` 按 `video_path+state` 查无索引（`db.py:3451-3460`），每个入队都全表扫。建议
  `CREATE INDEX idx_subtitle_jobs_video_state ON subtitle_jobs(video_path,state)`。
- 每次启动都做多张全表 UPDATE + 全量去重扫描（`db.py:451-565`），大库冷启动慢。建议用 `schema_meta` 版本标志只跑一次。

### D6（Low）重复/死代码与一致性
- `list_duplicate_groups`（`db.py:1409-1463`）与 `next_queued_subtitle_job`（`db.py:3491-3494`）仅供测试；
  `get_scan_run`/`get_schedule` 先取全表再线性找（`db.py:3687-3691`、`:2336-2340`）。
- 任务排序表在两处定义且不一致：`db.py:2440-2447` 的 `auto` 含 `failed`/`paused`，`api_routers/tasks.py:39-44` 不含 →
  同一“auto”排序在“含隐藏/不含隐藏”两条路径结果不同。建议单一来源。
- `subtitle_jobs.drama_id` 无外键（`db.py:236-255`），当前无删除剧集路径所以暂时是潜在孤儿风险。

---

## 3. 下载 / 采集流水线（P）

### P1（High，已确认）HLS 分片下载期间取消/暂停/停机不生效
- 位置：`app/downloader.py:941-944`（`should_cancel=lambda: task_id in self.canceled`）、`:959-963`（暂停只在下载返回后才检查）、
  `:149-158`（`shutdown` 只 kill ffmpeg 进程）；执行点 `app/scraper.py:807-813`、`ph.py:1296-1377`、`youzi.py:914-950`。
- 影响：分片下载阶段没有 ffmpeg 进程可 kill；`should_cancel` 不看 `paused_ids`/`stop_event`，于是一个“波次”要把整集所有分片
  下完才响应。用户点取消/暂停要等几分钟；优雅停机也打断不了分片下载。
- 修复：传入同时检查 `canceled/paused_ids/stop_event` 的判据，并在每个分片 chunk 循环内检查；停机设专用 abort 标志再 join worker。

### P2（High，已确认）被截断/无法校验的下载仍标记 `done`
- 位置：`app/downloader.py:634-655`（`_check_duration` 无法校验时返回提示）、`:1166-1192`（`warning_text` 写进 `error` 但 `state="done"`）。
- 影响：远端 ffmpeg 回退、`#EXTINF` 解析失败、`seg_info["duration"]` 为 0 时无可靠基线，ffmpeg 静默跳过死分片仍 exit 0 →
  截断文件被存成 `done`、自动打“已下载”、清更新标记。属于静默的媒体损坏。
- 修复：把“未校验”作为重试/`failed`（或至少阻止自动打完成标记并显式提示），或从 master playlist 的 `#EXTINF` 求和拿可靠基线。

### P3（Medium）
- **ph 分片不校验 Content-Length**（`ph.py:1513-1544`）：被截断的分片可能被当完整并存进缓存（`scraper.py:643-660`、`youzi.py:750-767` 都校验了，ph 是例外）。
- **AES-128 无显式 IV 时丢 `#EXT-X-MEDIA-SEQUENCE`**（`scraper.py:574-577`、`:858-876`）：重建本地 playlist 从 0 开始编号 → 非 0 起始的流会解错 IV（**潜在**，多数 VOD 从 0 起）。
- **单个低磁盘分区可饿死整个共享 worker 池**（`downloader.py:481-489`、`:519-528`）：worker 会阻塞在 `_wait_for_disk` 等自己分区，其它有空间分区的任务跑不了。
- **崩溃遗留 `.part.mp4` 永不清理**（`downloader.py:900-911` 写在目标目录，`:94-113` 启动只扫 `TMP_DIR`）。
- **playlist 读取失败直接抛错而非回退 ffmpeg**（`scraper.py:688-690`、`youzi.py:805-812`），白白消耗一次重试。

### P4（Low）
- 内部取消/换代码路径 `proc.kill()` 后未 `proc.wait()` → 可能短暂僵尸进程（`downloader.py:1095-1106`）。
- `_generations` 字典只增不减（`downloader.py:79-80,177-194`）。
- `ffprobe.exe` 回退路径写死 Windows（`downloader.py:612-615`），Linux 下相邻名为 `ffprobe`。
- 本地合并 HEVC 缺 `-tag:v hvc1`（`downloader.py:972-989` 对比远端 `:1041-1042`）。
- `hlsproxy` 不读 `settings.proxy`（`hlsproxy.py:60-68`）；token 仅由 `url|expires` 派生可秒级碰撞覆盖鉴权头（`hlsproxy.py:101-127`，`secrets` 未用于生成 token）。
- 文件名总长度未按 Windows MAX_PATH 预算（`nfo.py:38-45`，`media_title` 截断后又追加 `[site_id]`）。

---

## 4. 后台任务与进度（T）

### T1（High，已确认）写真标签：套图消失时 `done = index` 覆盖成功计数
- 位置：`app/photos.py:832-835`（失败分支 `job["done"] = index`），成功分支是 `+= 1`（`:859`）。
- 影响：某套图在列取与处理之间消失时，`done` 跳到“已处理序号”，`failed` 也 +1；`Progress.__post_init__`
  再把 `failed` 钳成 `total-done` → 真实失败被抹掉，进度条显示无失败。应写 `sub_done=index`，失败分支不动 `done`。

### T2（High，已确认）写真扫描：细节阶段被停止仍报 `done`
- 位置：`app/photos.py:646-664`（`_sync_details_for_ids` 在 `scan_stop` 时静默 return，随后无条件 `state="done"`、`done=total`）。
- 影响：用户在“同步详情”阶段点停止 → 不抛异常 → 不进 `canceled` 分支 → 扫描报 100% 完成；调度器据此当作成功。应在同步后检查 `scan_stop` 置 `canceled`。

### T3（High，已确认）写真扫描：部分分类失败仍报 done/100%，失败数不计
- 位置：`app/photos.py:593-645`（`failed_cats` 只是局部变量，从不写 `job["failed"]`）；`:659-664` 强制 `done=total`。
- 影响：一半分类被限流，`state=done`、`done==total`、`failed=0`，失败页永远不再补扫。应把失败计入 `failed` 并置 `partial`。

### T4（High，已确认）进度契约被违反：`done` 写“已处理”，失败被钳成 0
- 位置：`app/covers.py:107-113`（封面补全 `done=index`、`failed=failed`）、`app/covers.py:394-398`（补图同样）、
  `app/translate.py:764-778`（翻译 `done=index`）；钳制逻辑 `app/domain/progress.py:131-135`。
- 影响：全部失败时 `done==total` → `failed` 被钳成 0 → 前端显示“100% 完成、0 失败”，与契约“done 只计成功”相反。
  另外这些 worker 结束时无条件 `state="done"`（`covers.py:114-119`、`translate.py:710-728`），有失败/未处理也报成功。应 `done` 只计成功、按 `failed>0` 置 `partial`。

### T5（Medium）写真采集/合并 stop→重新入队可能起两个 worker
- 位置：`app/photos.py:929-951`、`:1001-1044`、`:1237-1262`、`:1334-1346`。
- 影响：`finally` 里“重置为 done/worker=None”和“若 stopped_early 且有队列就重启”之间，`start_collect` 可能先看到 `worker_alive=False` 又起一个；
  两个 `_collect_worker` 各写不同 `collect_job` dict，一个写进无人读的孤儿 dict，进度冻结/错乱。建议用单一 epoch/一代一个 owner。

### T6（Medium）
- **ASR 本地模型常驻不释放**：`_unload_idle_models` 只在缓存命中时调用（`subtitles.py:72-81`、`:526-531`），队列空了也不释放 0.5–3GB 模型。
- **`enqueue()` 在请求线程同步做重活**（`subtitles.py:1504-1569` 全文查询+逐目录 scandir），大库时接口超时。建议放后台。
- **调度器同一 tick 只启动一个到期任务**（`scheduler.py:340-391` 首个 `return`；`:393-402` `_skip_schedule` 把冲突任务直接顺延一个周期），同一分钟两个扫描会漏跑一个。
- **`fail_streak` 无锁读改写**（`subtitles.py:1705-1722`），多 worker 下“连续 3 次限流自动暂停”可能失效/延迟。
- **取消与失败竞态**：`_mark_terminal_if_active`/`cancel_subtitle_job` 是“先读后写”非原子（`subtitles.py:1724-1742`、`db.py:3531-3538`），应改条件 UPDATE。
- **补图缺剧集时 `continue` 跳过进度更新**（`covers.py:354-356`），末尾命中会让条永远到不了 100%。

### T7（Low / Info）
- `Progress.to_dict()` 把 `CANCELED` 算 `terminal` 但不算 `finished`（`domain/progress.py:193-195`），前端按 `finished` 判断会一直转圈。
- `photos.stop_event` 是死字段（`photos.py:122-123`，只在 `runtime.py:204` 置位，无人读）。
- `CoverBackfillManager`/`ImageRepairManager`/`TitleTranslateManager`/扫描线程无 `stop()`/join，停机被硬杀，重启无“中断”快照（`runtime.py:185-232`）。
- `JobManager`/`ScanManager` 在 `__init__`（模块 import 时）就 `UPDATE ... 'interrupted'`（`jobs.py:37-38`、`scan.py:70`）；
  与 PhotoManager 已改成 lifespan 恢复不一致，import 就会改库。应移到 `start_background_services()`。

---

## 5. 前端（F）

### F1（Medium，已确认）`libraryAbort` 是死代码 → 搜索时并发全表扫描
- 位置：`web/app.js:1212-1218`。`let libraryAbort` 每次调用 `loadLibrary()` 都重置为 `null`，`if (libraryAbort) libraryAbort.abort()` 永远不触发。
- 影响：连续输入搜索会并发发出多个 `/dramas` 全表查询，只有 `renderToken` 挡住 DOM，挡不住浪费的 NAS 查询与乱序 `state.items` 写。
- 修复：把 controller 提到模块级，发新请求前 abort 上一个。

### F2（Medium）`loadPhotoList` 读 `renderToken` 不自增 → 列表请求竞态
- 位置：`web/app.js:3450-3453` vs `:3484`。翻页/筛选直接调 `loadPhotoList()` 时不自增 token，两个在途请求同一 token，后到（可能更旧）的覆盖 `p.items`。修复：独立 `photoListToken`。

### F3（Medium）失败横幅一旦关闭永不恢复
- 位置：`web/app.js:120`（`failureDismissed:false`）、`:1073`、`:7240-7243`。关闭后整个会话都不再显示，即使之后又出现新失败。修复：`summary.failed` 增加时重置。

### F4（Medium）模块元数据未转义（配置来源，非抓取标题）
- 位置：`web/app.js:857-859`（`${mod.icon}`/`${mod.label}`/`${mod.key}` 原样进 innerHTML）、`:5300`、`:3087`、`:5228`。
- 说明：`MODULES` 来自 `/api/modules`（配置）。虽然**不是抓取标题**，但与项目其余处统一用 `h()` 的做法不一致，属防御纵深缺口。建议包 `h()`。

### F5（Medium）手机端写真 KPI 仍是 6 列导致溢出
- 位置：`web/style.css:1744`（`repeat(6, …)`）；媒体查询 `:1932-1934` 只缩字体不换列数。建议 `max-width:620px` 时改 3 列或 2 列。

### F6（Low）
- `tcTile` 不转义（`web/app.js:1937-1953`，`s.photo_label` 流入 innerHTML）；`item.module` 进 class 未转义（`:1406`、`:1410`、`:1661`）；外链 `href` 未校验 `javascript:`/`data:`（`:3289`）。
- 多处 `catch {}` 静默（`loadModules/loadStats/loadTags/loadHealth/refreshQueueLive/refreshPhotoStatus` 等，`:908,915,929,935,2320,2700,3565,4991`）。
- `hls.min.js` 的 `?v=` 写死 `1.15.16`（`:5560`），与版本单源不一致；`renderToken` 全局共享易回归。

### F7（Info）结构与可访问性
- 单文件 IIFE 7431 行、`handleAction` 约 1400 行 ~200 case；大量 `confirm()`/`prompt()`；卡片非 button、模态无焦点陷阱/`aria-modal`、toast 无 `aria-live`；轮询整块 innerHTML 重绘。

### F8（已验证的“非问题”，避免误伤）
- **“设置接口把 API Key/Cookie 明文回传并在 DOM 显示”是误报**：后端已脱敏——`settings.py:411-414` 的 `all_redacted()` 对敏感键返回 `""`，
  `/api/subtitles/config` 明确返回 `llm_key=""`/`asr_key=""`（`api_routers/subtitles.py:145-152`），保存空串表示“保持原值”（`settings.py:205-210`）。
  前端拿到的是空串，无泄漏。
- **抓取标题/NFO/文件名/标签的 XSS 防护是到位的**：`h()`（`web/app.js:156-160`）在标题、文件名、标签、错误、日志、封面 alt 等处一致使用；
  全仓无 `eval`/`new Function`/`document.write`/`insertAdjacentHTML`。
- 进度数学正确：`pct()` floor、running 封顶 99（`web/app.js:197-201,217-254`）；`api()` 有 45s AbortController 超时。

---

## 6. 测试与部署（Q）

### Q1（High，已确认）base 镜像 tag 不可变检测是坏的 → 可能用旧依赖构建
- 位置：`.github/workflows/base.yml:39`（永远推同一个 tag `...:base-py312-ffmpeg-1`）、
  `.github/workflows/docker.yml:60-73`（“Wait for base image”只 `docker manifest inspect`，老 tag 已存在永远立刻通过）。
- 影响：`requirements.txt` 变更时，应用镜像可能与 base 构建竞态、或在 base 构建失败后仍基于旧 base 构建，
  CI 却显示绿色 → 发布陈旧/带漏洞的 Python 包。
- 修复：base tag 用 `requirements.txt` 内容哈希（如 `base-py312-<hash>`），两个 workflow 共同派生并按 digest `FROM`。

### Q2（High，已确认）CI 不在 PR 上运行
- 位置：`docker.yml:3-7`、`base.yml:3-10` 只有 `push:[main]/tags/workflow_dispatch`，**没有 `pull_request:`**。
- 影响：477 条测试和镜像冒烟只在合并到 main 后跑，坏代码能先合入、main 可能发出坏 `latest`。建议给 test job 加 `pull_request`（build/push 加 `if` 排除 PR）。

### Q3（High，已确认）依赖全 `>=`、无锁文件/哈希
- 位置：`requirements.txt:1-14`，12 条依赖 0 个 `==`、0 哈希，无 lock/constraints。构建不可复现，上游 minor 升级可能悄悄弄坏或引漏洞。
- 建议：`pip-tools` 生成带哈希的锁定 `requirements.txt`，至少加兼容上界。

### Q4（High，已确认）容器以 root 运行，卷内文件 root 所有
- 位置：`Dockerfile`、`Dockerfile.base` 全文无 `USER`；`docker/entrypoint.sh:8-18` 以 UID 0 `mkdir` 并 `exec uvicorn`。
- 影响：无鉴权服务 + root；NAS bind mount 里文件变成 root 所有，Emby/Jellyfin 可能读不了；一旦 RCE 即容器 root + 宿主卷写入。
- 建议：建非 root 用户，`chown /data /downloads`，`USER appuser`，文档给出 UID/GID 映射。

### Q5（High，已确认）测试专用 httpx 进生产镜像
- 位置：`requirements.txt:4-5`（注释自认“运行期不直接使用”），`app/**` 无 httpx 引用，仅 `tests/test_gzip_policy.py:14` 用。
  但 `Dockerfile.base:24` 安装整份 `requirements.txt` → httpx 进 base/生产镜像。建议拆分 `requirements-dev.txt`。

### Q6（Medium）
- `docker/entrypoint.sh:17-18` `--proxy-headers --forwarded-allow-ips="*"`：任意来源的 `X-Forwarded-For` 都被信任，可伪造 IP/协议。建议限定为代理地址/CIDR。
- `docker-build.sh:4-8` 仍写死 `1.15.11` 且不传 `--build-arg VERSION`（`docker-build.bat` 是对的）→ shell 构建的镜像版本错标为 dev/1.15.11。
- 两个 compose 的 `version: "3.9"` 已过时（Compose v2 无需），会告警。
- CI 无 `coverage` 阈值、无 lint/type-check（`docker.yml:30-33`）。
- Actions 全用可移动大版本 tag（`@v4/@v5/@v3…`）而非 commit SHA，供应链风险（这些 job 持 DockerHub 凭据）。
- 核心抓取器 `app/scraper.py`、`adapters/xiuren.py` 无直接解析测试（只经 Fake 使用）；`build_providers` 未被测试调用。
- Python 版本错配：README 称 3.10+、Docker/CI 用 3.12、本机 3.14；CI 只测 3.12。
- `faster-whisper` 无条件安装且重；`subtitles.py:303` 用到 `numpy` 但**未在 requirements 声明**（仅经 faster-whisper 传递依赖），一旦去掉 ASR 会 `ImportError`。

### Q7（Low）
- `console.err.log`/`console.out.log` 仍写着 v1.15.11 的旧启动日志（`console.err.log:3`），与 2.2.0 不符，易误提交。
- `.gitignore` 比 `.dockerignore` 少 `downloads/`、`huangguo-downloads-test/`、`_probe/`、`_tools/`；`.dockerignore` 未排除 `tests/ docs/ README.md`。
- 4 个 `@unittest.skipUnless(ffmpeg)` 测试在无 ffmpeg 环境会静默跳过；`time.sleep`/轮询线程测试有轻微 flaky 面。
- `web/hls.min.js`（541KB）为 vendored 大文件，无来源/许可说明。
- **Q13 工作树未提交**：路由拆分产物大量是 untracked（见第 7 节），此时打 `2.2.0` tag 会发出缺 router 的镜像；必须先原子提交整套拆分再打 tag。

---

## 7. 已验证的“非问题”与做得好的地方

- SQL 全部参数化；动态表/列名来自白名单或 `re.sub` 清洗（`db.py:2963-2991`），**未发现注入**。
- 子进程一律参数列表、无 `shell=True`（`downloader.py:619-628,1058-1068`、`subtitles.py:243-287`）。
- HLS 播放代理安全：HMAC 签名+过期、逐跳重定向白名单、跨域去鉴权头（`hlsproxy.py:101-115,261-300,332-334`）。
- `/cover-thumb` 有 `relative_to(COVERS_DIR)` 包含校验；`/fs/*` 用 resolve 后 `_fs_within` 限制根、名字禁分隔符（`settings.py:39-71,178-195`）。
- 敏感设置 `all_redacted` 脱敏，默认绑 `127.0.0.1`（`main.py:34-49`）。
- 数据库 pragma 良好（WAL、`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=30000`、大 cache/mmap），迁移列都带默认值且用 `PRAGMA table_info` 守卫（幂等）。
- 测试质量好：477 条、几乎无空断言；覆盖路径穿越 403、脱敏、绑定默认、HLS 白名单、重启中断、并发分片、进度契约、路由清单/gzip 契约；`tests/__init__.py` 在导入前把数据目录指向临时目录，不污染真实库。
- 前端抓取数据转义到位、进度数学正确、`pollHub` 统一轮询（去重/限流/退避/后台降频）。

---

## 8. 建议的落地顺序（如果只做三件事）

1. **修 D1（并发写串事务）**：这是唯一会“静默丢已提交写”的地方，风险最高、最难事后发现。改线程本地连接或严格单写者，并让 `enqueue_subtitle_jobs` 走 `self.execute`。
2. **补 S1/S3（SSRF + CSRF）**：给“用户 URL”和“可配置基址”加 host/IP 白名单与逐跳校验；给状态变更 POST 加 CSRF/Origin 校验。同时把默认绑定与“是否允许局域网”的提示放在最显眼处。
3. **修 T1–T4/P2（进度与下载终态）**：让 `done` 只计成功、失败单列、取消/部分失败置 `canceled/partial`；下载“未校验/截断”不得判 `done`。这直接决定用户信任度。

其余（部署可复现性 Q1–Q5、写真/调度并发 T5–T6、前端竞态 F1–F3）作为第二批；
`db.py`/`app.js` 拆分、N+1、索引、死代码清理作为持续重构项。

---

*本报告仅作审核，未改动任何代码；所有 `文件:行号` 均基于当前工作树（2.2.0）。*
