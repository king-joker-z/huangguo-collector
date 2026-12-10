# 进度体系与任务持久化改造落地报告（2026-12-10，2.1.0）

对应审计：`docs/architecture-audit-2026-12.md`。本文只记「改了什么、怎么验证、还剩什么」，
不重复审计里的现象描述。

## 0. 一句话结论

审计的阶段 0（P0-1~P0-8）与阶段 1（轮询收口、P1-1~P1-6）已经全部落地；阶段 2 的
「任务持久化」部分（`jobs` 表、任务注册表、`/api/jobs`、任务中心统一列表、重启标中断）
也已落地。**阶段 2 后半的物理拆分（photos/api/db 三个大文件）与阶段 3 的分层、ES modules
没有做**——审计第 7 节明确要求这几步按周迭代、不要一次改完，这里保留单文件但把行为收口，
后续拆分只搬代码不改逻辑。

验证：后端 `python -m unittest discover -s tests` → **471 条通过**；
`node --check web/app.js` 通过；Playwright（msedge headless）打开 `#/photos`、`#/tasks`
无 pageerror / console error；`/api/jobs`、`/api/task-center` 结构由新增契约测试锁定。

## 1. 逐条状态

### P0（阶段 0，2.0.3 起）

| 编号 | 状态 | 落点 |
|---|---|---|
| P0-1 扫描两阶段 | 已修 | `photos._scan_worker/_scan_category`，`phase=list/detail`，未知总页数 → indeterminate |
| P0-2 采集 current/图片进度 | 已修 | `photos._collect_current_locked`、`sets` 字典、`_collect_one` |
| P0-3 标签失败计数与终态 | 已修 | `photos._tag_worker`，`done` 只计成功、`failed` 单列、终态 partial/error/canceled |
| P0-4 任务中心映射 | 已修 | `photos.photo_progress_summary()`，前端补「合并」行 |
| P0-5 维护任务进度 | 已修 | `covers.recollect_drama(progress=…)` + `tcJobHTML` 进度条 |
| P0-6 字幕 ASR 假 0% | 已修 | `subtitles` `total_cues=0` + 音频进度文案，前端 indeterminate |
| P0-7 终态保留 | 已修 | `photoJobHTML` 终态 10 分钟 + 关闭按钮 + `photoTerminalVisible` |
| P0-8 合并双层进度 | 已修 | `_merge_progress` 写 `sub_done/sub_total` |

### P1（阶段 1，2.1.0）

| 编号 | 状态 | 落点 |
|---|---|---|
| P1-1 队列整体进度/ETA | 已修 | `DownloadManager.summary()` 新增 `speed/remaining_bytes/eta_seconds`；`queueOverallHTML()` |
| P1-2 100% 假象/3% 假条 | 已修 | `pct()` 改 floor、下载中封顶 99、`setBarFill()` 无总数画 indeterminate |
| P1-3 轮询硬上限 | 已修 | `pollSubscribe` 无上限 + 连续 3 次失败提示「立即重试」；`watchJob`/`watchTranslateJob` 重写 |
| P1-4 五套启动+轮询 | 已修 | `runJob({start,status,onUpdate,onDone,onLost})`，NFO/本地同步/补图/集封面/Artwork 已迁移 |
| P1-5 单位与文案 | 已修 | 统一 `progressHTML` 的 unit/count，写真 4 任务 + 任务中心 + 字幕 + 队列共用 |
| P1-6 轮询叠加 | 已修 | 单 ticker、同名去重、最多 3 在途、后台 15s、失败退避 30s；`pollStopPrefix('photo:')` 离页清理 |

### P2

| 项 | 状态 | 说明 |
|---|---|---|
| 增量更新避免 transition 跳变 | 未做 | 仍整块 innerHTML；下载队列本来就有 `patchQueueRows` |
| 任务无 updated_at | 已修 | 写真横幅/任务行显示「更新于 12 秒前」，>45 秒直说「没更新，上游可能较慢」 |
| 移动端隐藏 `.task-bar` | 已修 | 小屏保留 4px 进度条 |
| 无 aria | 已修 | `.jprog .track` 输出 `role=progressbar` + `aria-valuenow/busy` |

### 阶段 2 / 3（结构类）

| 项 | 状态 | 说明 |
|---|---|---|
| `jobs` 表 + 任务注册表 | 已做 | `app/job_registry.py`，写真 4 任务 + 扫描/封面/补图/翻译快照，2 秒一次、签名去重、running 节流 |
| 重启标中断 | 已做 | `mark_interrupted()` 在 PhotoManager 构造时执行；终态 10 分钟内回填展示 |
| `GET /api/jobs` | 已做 | `tasks` 统一列表（含 `progress`），旧 `jobs` 保留兼容 |
| 写真页与任务中心同一份映射 | 已做 | 都读 `photo_progress_summary` 的 `photo_*` 字段 |
| 扫描/标签 checkpoint 续跑 | 未做 | 当前策略是「明确标记已中断」，审计允许二选一 |
| `photos.py` 拆 5 个 service | 未做 | 见下节顺序 |
| `api.py` 拆 routers | 3 个域完成 | `photos`(21)/`subtitles`(12)/`tasks`(9+history) 已搬到 `app/api_routers/`；api.py 2971 → 1969 行 |
| `db.py` 拆 repositories | 未做 | 审计：最后做，不动 schema |
| 前端 7034 行改 ES modules | 未做 | 进度/轮询已单实现，拆分时只搬视图 |
| `create_app()` + Container | 未做 | 先包一层全局对象，不改调用方 |

## 2. 阶段 2 后半 / 阶段 3 的落地顺序（建议）

1. **写真 service 拆分**：`services/photo/{scan,collect,merge,tag,repair}.py`，共享
   `PhotoStore`；每块只暴露 `start/stop/status`，job dict 换成 `Progress`。验证：
   现有 `test_photos*`、`test_progress_contract` 全绿 + 写真页冒烟。
2. **api 拆 routers**：先 `api/routers/photos.py`（21 个路由、边界清楚），再
   downloads/subtitles，最后 dramas；跨模块聚合放 `services/`。验证：`test_api_contract`
   全绿 + 每个路由的 method/path 快照对比。
3. **Container**：把 `runtime.py` 的 12 个单例装进 `Container`，lifespan 构建，
   路由通过 `Depends` 取；`DeferredPhotoManager` 这个补丁随之删除。
4. **db repositories**：逐表搬方法（`drama/episode/task/subtitle/photo/settings`），
   每搬一个跑全量测试；不动 schema、不改 SQL 语义。
5. **前端 ESM**：`web/js/core/{api,state,router,poll,format,dom}.js` +
   `components/{progress,banner,job-row}.js` + `views/*.js`，路由表声明式注册；
   `poll.js` 直接搬现在的 `pollHub`，`progress.js` 搬 `progressHTML/jobProgress`。
6. 每步都保留旧路径一个版本做灰度（审计第 7 节「先兼容后统一」）。

## 3. 升级与回滚

- 升级前备份 `data/huangguo.db`（本版只新增 `jobs` 表 + 唯一索引，不改旧表）。
- 镜像：`docker compose up -d --build`（两个 compose 标签已到 `2.1.0`）；
  只拉镜像不重建会拿到 2.0.3，因为 2.1.0 还没 push。
- 回滚：应用层镜像回到 `2.0.3` 即可；`jobs` 表留着不影响旧代码（旧代码不认识它）。
- 行为差异：容器重建后，任务中心会出现「上次中断」记录（写真扫描/采集/合并/标签、
  封面补全、补图、翻译、短剧扫描），这是新行为，不是故障。

## 4. 复现验证

```powershell
$py="C:\Users\xyr\AppData\Local\Programs\Python\Python314\python.exe"
$env:PYTHONUTF8="1"; $env:PYTHONIOENCODING="utf-8"
Set-Location "D:\Users\xyr\Desktop\DeepSeek\huangguo-collector"
& $py -m unittest discover -s tests -q
node --check web\app.js
```

前端冒烟用临时数据目录起 uvicorn，再 Playwright `channel="msedge", headless=True`
打开 `#/photos` 与 `#/tasks`，断言 `pageerror` / `console error` 为 0、任务中心
「最近任务」行数正确。

## 5. 续做记录：路由拆分（2026-12-10 晚）

**做法**：只搬运，不改行为。

- 新增 `app/api_common.py`：`ok()` / `fail()` 从 api.py 挪出，全项目唯一实现。
- 新增 `app/api_routers/photos.py`（581 行）：写真 21 个路由、`_photo_item` /
  `_photo_tree`、标题修复 / PDF 修复 / PDF→CBZ 三个任务子系统及其线程与锁。
- 新增 `app/api_routers/subtitles.py`（251 行）：字幕 12 个路由 +
  `_subtitle_job_with_progress`。
- 新增 `app/api_routers/tasks.py`（296 行）：任务/下载队列 9 个路由、`/history`，
  以及四个任务查询辅助函数（`_list_tasks_inclusive` 等）。
- `app/api.py` 2971 → 1969 行（-34%）：三个域整段删除，顶部
  `include_router`；清掉只被搬走段落使用的导入（`sqlite3` / `DB_PATH` /
  `FileResponse` / `cover_file_names` / `LOCAL_MODEL_*` / `attach_progress`）。
- 循环依赖的处理：子路由不在模块顶层 `from ..api import photos`，而是
  `_api()` 运行时 `from .. import api`。这样 `mock.patch.object(api, "photos")`
  依旧生效（`test_api_settings_fix`、`test_jobs_api` 已验证）。
- 测试兼容：`tasks` / `clear_tasks` / `history` / 四个任务辅助函数在 api.py
  重新导出，`api.tasks(...)` 这类直接调用不受影响；`task_center` 也照旧用。

**没改的东西**：路径、查询参数、返回 JSON 字段、404/409 文案、线程名、
`photo_progress_summary` 的调用点（仍在 api.py 给 task-center 用）。

**验证**：`471 tests OK`、`compileall` 通过；临时数据目录起 uvicorn，
`/api/photos/*`（status/categories/列表/title-repair/pdf-repair/cbz/scan/stop）、
`/api/subtitles*`（status/pending/config/logs/pause/resume/clear）、
`/api/tasks`、`/api/tasks?compact=1`、`/api/history`、`/api/downloads/pause|resume`、
`/api/task-center` 全 200；不存在的 set / 任务返回 404 / 400；
`app.openapi()` 119 条路径、无 method+path 重复。

**下一步（按剩余体量）**：`dramas`（295 行）→ `settings`（196）→
`creator subs`（190）→ `local title sync`（145）→ `schedules`（120）→
`nfo`（118）→ `duplicates`（102）→ `art refresh`（101）→ 其余小块；
`health/overview/task-center` 这类聚合路由留到最后，等 `Container` + `Depends`
一起改。全部搬完后 api.py 预计只剩装配与聚合。


