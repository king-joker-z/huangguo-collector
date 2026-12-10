# 架构与进度体系审计（2026-12-10，基线 2.0.2）

本轮只做只读审计，没有改代码。方法：逐文件读代码 + 规模统计 + 调用关系梳理；没有启动服务做 UI 复现，下面每条都标了代码位置，修复时按位置逐个验证。

审计对象：`app/`（32 个 Python 文件）、`web/`（app.js / style.css / index.html）、`tests/`。

---

## 0. 结论

进度条的问题不是「某几个条画错了」，而是**没有统一的进度契约**：

- 后端每个管理器自己定义一套字段：`done/total`、`page/pages`、`detail_done/detail_total`、`done_cues/total_cues`、`current_done/current_total`、`progress`、`scanned/total`……单位有集、本、张、页、条、百分比。
- 前端每个页面自己写一套渲染：13 处进度条 + 3 处纯数字，10 套 CSS 类，百分比算法有 `Math.round`、`toFixed(0)`、`toFixed(1)`、写死 100%、无总数时假装 3%。
- 任务状态有的落库（下载、字幕、维护任务），有的只在内存（写真扫描/采集/合并/标签/修复、封面、补图、翻译），重启即丢，前端也没有统一的「终态」展示。

模块隔离的问题同样不是「文件太大」这一件事，而是**没有分层和生命周期边界**：`runtime.py` 在 import 时创建全局单例和数据库连接；`api.py` 一个文件 132 个路由、同时干 DTO 组装和业务编排；`db.py` 一个类 165 个方法、19 张表、23 处 ALTER；`photos.py` 一个类同时管 5 个后台任务；前端 7034 行单文件、205 个顶层函数、85 个共享状态字段。

**建议的修复顺序：先统一进度契约并修 8 个 P0 展示问题（1 天内可发 2.0.3），再拆前端进度组件与轮询（2–3 天），最后动后端分层与写真任务拆分（按周迭代）。不要先动 db.py。**

---

## 1. 规模基线

| 位置 | 规模 | 备注 |
|---|---|---|
| `app/api.py` | 2936 行，132 个路由，166 个函数 | 单文件涵盖短剧、下载、写真、字幕、设置、调度、本地文件 |
| `app/db.py` | 3730 行，165 个方法 | 19 个 `CREATE TABLE`、23 处 `ALTER TABLE` 迁移内联在类里 |
| `app/photos.py` | 1099 行，40 个函数 | 扫描 / 采集 / 合并 / 标签 / 修复共用一个类、一把锁 |
| `app/subtitles.py` | 1935 行 | 单集处理函数 200 行 |
| `app/downloader.py` | 1295 行 | `_download_once` 单函数 362 行 |
| `web/app.js` | 7034 行，205 个顶层函数，371 个箭头函数 | 一个 IIFE，无模块、无构建 |
| `web/app.js` 状态 | 61 个顶层字段 + `photo` 子对象 24 个字段 | 全部可变、全局共享 |
| `web/app.js` DOM | 99 处 `innerHTML`，61 个 `addEventListener` | 字符串模板 + 事件委托 |
| `web/app.js` 网络 | 167 处 `await api(` | 每个视图自己发请求、自己轮询 |
| `web/style.css` | 1997 行 | 10 套进度条样式 |
| `tests/` | 42 个文件，454 条用例，10466 行 | 全部是 Python；没有前端测试、没有 API 契约测试 |

后端全仓 238 处内联 `SELECT`、30 处 f-string 拼 SQL、20 处 `scope_table()` 分表名拼接。

---

## 2. 进度体系现状矩阵

| 任务 | 后端进度字段 | 前端渲染 | 百分比来源 | 终态表现 | 重启后 |
|---|---|---|---|---|---|
| 短剧采集 `scan.py` | `page/pages`、`detail_done/detail_total` | 顶部 `#scan-banner` + `#scan-fill` | 两阶段二选一 | 隐藏 + toast | 丢失，回 idle |
| 短剧下载 `downloader.py` | 每条 `progress` 0–100、`speed`、`size` | 队列行 `q-bar`；任务中心纯数字 | 单条百分比 | 行徽标变完成 | 保留（tasks 表） |
| 字幕 `subtitles.py` | `done_cues/total_cues`、`stage`、`avg_seconds`、`eta_seconds` | 行内 `sub-bar` + KPI 磁贴 | 条数百分比 | 行状态 | 保留（字幕表） |
| 封面补全 `covers.py` | `total/done/fixed/failed` | 顶部 `#cover-banner` | 集数 | 隐藏 + toast | 丢失 |
| 补图 / 集封面 `covers.py` | `total/done/fixed/failed/missing` | 仅状态文字 | 不画条 | 文字 | 丢失 |
| 重采 `jobs.py` | `progress` 只有 5 / 30 / 100 | `tcJobHTML` **完全不渲染 progress** | 无 | 状态文字 | 保留（maint_jobs） |
| 标题翻译 `translate.py` | `done/total`、`retry_ids` | 顶部 `#translate-banner` | 条数 | 保留失败可重试 | 丢失 |
| 写真扫描 `photos.py` | `total/done`=分类数，`page/pages`=单分类页数 | 写真页 banner；任务中心纯数字 | `current_total \|\| total` | 非 running 直接消失 | 丢失 |
| 写真采集 | `done/total`=套图数，`current_done/current_total`=图片数 | 同上 | 同上 | 同上 | 队列恢复，进度从 0 起 |
| 写真合并 | `done/total`=套图数，`current_done/current_total`=页数 | 同上 | 同上 | 同上 | 合并队列恢复 |
| 写真标签 | `done/total`，失败只加 `failed` | 同上 | `done/total` | 同上 | 丢失 |
| PDF 叠图修复 | `scanned/total`、`phase` | banner | 本数 | 非 running 消失 | 丢失 |
| 乱码标题修复 | `scanned/total`、`repaired` | banner | 本数 | 非 running 消失 | 丢失 |
| PDF→CBZ | `scanned/total`、`converted` | banner | 本数 | 非 running 消失 | 丢失 |

这张表本身就是问题：**14 个任务、7 种字段命名、6 种单位、4 种终态处理**。

---

## 3. 进度问题清单

### P0（用户每天能撞上，先修）

**P0-1 写真扫描：两个阶段挤在一个条里，先长时间 0%，再 100% 假死**

- 证据：`app/photos.py:333` 把 `total` 设成分类数，`:359/:363` 每扫完一个分类才 `done += 1`；单分类的页码只写进 `page/pages`（`:410-411`）。前端 `web/app.js:2784-2792` 只读 `current_total || total`，从不读 `page/pages`。
- 现象：8 个分类、某个分类上千页时，条长时间停在 `0/8`；扫完所有分类后 `done == total`，但还要跑 `_sync_details_for_ids`（`:372-373`，逐本抓详情，可能几分钟），条显示 100% 却仍在 running，文字变成「同步标签 3/120」。
- 修法：扫描拆成显式两阶段 `phase=list / detail`，进度用「分类 + 页」的复合值：`done = 已完成分类的页数 + 当前页`、`total = 已知总页数（未知则 indeterminate）`；详情阶段单独 `phase=detail`、`done/total = new_ids`。

**P0-2 写真采集：永远显示「准备下载」，当前套图和图片进度从不更新**

- 证据：`app/photos.py:574` 只在启动时写 `collect_job["current"] = current or "准备下载"`；之后整个下载循环没有再把 `current` 设成套图名。`:750-753` 更新 `current_done/current_total` 的条件是 `current == f"套图 #{set_id}"`，但全文件没有任何地方这样赋值（grep 只有 `:574`、`:795` 两处写 `current`），所以这两个字段是死字段。
- 现象：30 本套图的采集，banner 一直「准备下载 · 0/30」，直到某一本下载完才跳到 `1/30`，看不到正在下哪本、下到第几张。
- 修法：进入 `_collect_one` 时写 `current = f"套图 #{id} {title}"`，每次 `set_image_done` 后更新 `current_done/current_total`；前端优先展示「当前本 i/n 张 + 总队列 x/y 本」两层进度。

**P0-3 写真标签同步：失败不计入完成，条永远到不了 100%，结束即消失**

- 证据：`app/photos.py:480` `total = len(ids)`，成功才 `done += 1`（`:507`），失败只加 `failed`（`:511`）；前端 `pct(done,total)`（`web/app.js:2791`）。`photoJobHTML` 在 `job.state !== 'running'` 时直接 `return ''`（`:2783`）。
- 现象：1000 本里 30 本失败，条停在 97%，然后 banner 直接消失，没有任何「完成 970 / 失败 30」的收尾。
- 修法：终态进度用 `done + failed` 作为分子、`total` 为分母；banner 在终态保留 5–10 秒并显示结果、可手动关闭；失败数单独标红。

**P0-4 任务中心的写真页：合并进度不显示，KPI 不认扫描/标签**

- 证据：`web/app.js:1806-1808` 只映射 `scan / collect / tag`，没有 `merge`；而 `photoBannersHTML()`（`:2853-2856`）要读 `p.merge`，所以直接进 `/tasks?group=photo` 时「正在合并 CBZ」永远不会出现。`app/api.py:272` 的 `photo_state` 只取 `collect.state`，扫描中/标签中仍显示「待采 N」。
- 修法：任务中心复用同一份 status 映射函数；`photo_state` 改成按优先级取 `scan > collect > merge > tag`，并把 phase 带出来。

**P0-5 维护任务（重采等）有 progress 字段，前端根本不画**

- 证据：`app/jobs.py:194-204` 写入 `progress=5/30/100`；`web/app.js:1663-1679` 的 `tcJobHTML` 只渲染 state/title/time/message/logs，没有进度条。
- 现象：重采一部剧时任务中心只有一行「进行中」，不知道卡在哪。
- 修法：`JobManager` 把 progress 细化为阶段（详情/海报/分集封面），`tcJobHTML` 加统一进度条；或者直接并入统一 jobs 接口。

**P0-6 字幕任务：ASR 阶段进度恒为 0%**

- 证据：`app/subtitles.py:1830` 在 ASR 期间只写 `done_cues=count`，`total_cues` 要到翻译阶段 `:1873` 才写入；`web/app.js:4515-4517` 在 `total=0` 时 `p=0`，文案是 `${done}/?`。
- 现象：转写是最长阶段，进度条一直空着，只有「12/?」。
- 修法：ASR 阶段用 `phase=asr` + indeterminate 动画 + 已识别条数/音频时长；不要假装 0%。

**P0-7 所有写真任务「完成即消失」，没有终态**

- 证据：`photoJobHTML` 的 `if (!job || job.state !== 'running') return ''`（`web/app.js:2783`），扫描/采集/合并/标签/三个修复全部走这个函数。
- 修法：终态保留 banner（成功绿色、失败红色、部分成功黄色），显示 `完成数/失败数/耗时`，提供「查看结果」「关闭」；页面刷新后从 status 恢复最近一次终态。

**P0-8 写真合并：进度条每合并一本就归零，队列进度完全看不到**

- 证据：`app/photos.py:901-904` 的 `_merge_progress` 把 `current_done/current_total` 写成**当前这一本的页数**；`_merge_one` 开始下一本时又重置成 0（`:929-932`）。前端 `photoJobHTML` 优先读这两个字段（`web/app.js:2784-2785`），于是条在每本之间 0→100→0 循环，而 `merge_job["done"]/["total"]`（队列套图数）永远不显示。
- 修法：进度分两层——外层 `done/total` 是本队列套图数，内层 `sub_done/sub_total` 是当前本的页数；组件同时展示「第 3/10 本 · 本内 45/120 页」。

### P1（体验明显，但不阻塞）

**P1-1 下载队列没有整体进度和 ETA。** 只有每条任务的百分比和顶部数量磁贴（`queueTilesHTML`，`web/app.js:2026-2044`），30 集一起下时不知道总体还剩多久。后端 `tasks` 没有累计已下载字节，只有单条 `progress/size`；要么加 `downloaded_bytes`，要么用「完成集数/总集数 + 当前速度」估算。

**P1-2 百分比取整制造 100% 假象；无总数时画 3% 假条。** `pct()` 用 `Math.round`（`web/app.js:174-177`），99.6% 显示 100%；`updateCoverBanner`（`:707`）、`updateTranslateBanner`（`:774`）、`updateScanBanner`（`:813`）在 total=0 时把宽度设成 3%。规则应统一：running 时最大 99%，100% 只属于终态；无总数用 indeterminate，不画假宽度。

**P1-3 轮询有硬上限，超时后 UI 永久停在「进行中」。** `watchJob` 最多 180 次 × 1.2s（`web/app.js:1301`），`watchTranslateJob` 最多 300 秒（`:5300`），超限直接 return，不提示、不改状态。NAS 上重采大库或翻译几千条时必然撞上。应改成「无上限 + 连续失败 N 次才标记失联」，并显示「进度连接已断开，点此重试」。

**P1-4 五份完全同构的「启动 + 轮询」代码，再加四个任务专用轮询。** `web/app.js:5967、5996、6028、6063、6264`（NFO 重建、本地同步、补图、集封面、封面刷新）都是 `POST → setInterval(GET status) → 非 running 清定时器 → toast`，间隔 2s / 2.5s / 3s 不等，`catch` 里各自清定时器；另有 `watchJob`（`:1278`）、`watchTranslateJob`（`:5299`）、三个写真修复轮询各写一套。任意一个状态字段改名，要改九处。应收敛成一个 `runJob({start, status, onUpdate})`。

**P1-5 进度单位和文案不统一。** 同一屏里出现「集 / 本 / 张 / 页 / 条 / %」，空值有 `—`、`?`、`0` 三种写法；写真任务中心用 `done/total` 纯数字（`photoTaskJobRows`，`:1722`），同一任务在 banner 里又是进度条。应定义 `unit` 字段，由组件统一格式化。

**P1-6 轮询请求叠加。** `pollLoop` 2/8/15s（`:6999-7017`）、`photoPollTick` 1.2/5/15s（`:3166-3172`）、任务中心 3s 和写真任务中心 2.5s（`:1782、:1882`）、字幕链式 2/15s（`:4615`）、队列 1.2s（`:2307`）、修复 1.2s、5 个 action 轮询、`watchJob` / `watchTranslateJob`。写真页同时有 activity 2s + photo 1.2s + queue 1.2s，NAS 上就是持续的小请求风暴。应做一个调度器：同一时刻最多 3 个在途请求、按路由订阅、页面隐藏统一降频、错误退避。

### P2（结构性，随重构一起解决）

- 进度条整块 `innerHTML` 重绘，CSS `transition` 每次从 0 开始，视觉上会「跳」；增量更新只对下载队列做了（`patchQueueRows`），其他都没有。
- 大多数任务没有 `updated_at` 展示，用户无法判断「卡住」还是「慢」；只有乱码修复用「12 秒没动」做了猜测（`web/app.js:2804-2805`）。
- 移动端 `.task-bar` 直接 `display:none`（`style.css:1039`），小屏看不到详情页任务进度。
- 没有 `aria-valuenow` / `role=progressbar`，读屏软件读不到。

---

## 4. 进度体系的目标设计

### 4.1 后端：一个契约，所有任务共用

新增 `app/domain/progress.py`：

```python
@dataclass
class Progress:
    state: str          # idle|queued|running|done|error|partial|canceled
    phase: str          # listing|detail|download|merge|asr|translate|repair
    done: int = 0
    total: int | None = None   # None = 未知，前端画 indeterminate
    unit: str = ""             # 集|本|张|页|条
    failed: int = 0
    # 当前子项（当前分类的页 / 当前套图的图片 / 当前集的字幕条），没有就 None
    sub_done: int | None = None
    sub_total: int | None = None
    sub_unit: str = ""
    message: str = ""
    started_at: str = ""
    updated_at: str = ""
    finished_at: str = ""
    eta_seconds: int | None = None
```

约束：

1. `state=running` 时 `done < total`（有 total 的话），100% 只允许出现在终态。
2. `done + failed <= total`；失败单独计数，不混进 done。
3. 终态必须带 `finished_at`、`message`，并保留至少 10 分钟供前端展示。
4. 所有长任务注册到统一 `jobs` 表（`kind/payload/state/progress_json/created_at/updated_at`），重启后能列出「上次中断」，写真扫描/标签带 `checkpoint` 支持续跑。

对外只暴露两个只读接口：

- `GET /api/jobs?group=&kind=` → 运行中 + 最近终态
- `GET /api/jobs/{id}` → 单任务

旧的 `/api/photos/status`、`/api/subtitles`、`/api/activity` 保留字段做兼容，但内部从同一份 Progress 生成。

### 4.2 前端：一个组件，所有地方共用

新增 `web/js/components/progress.js`：

```js
renderProgress({state, phase, done, total, unit, failed, message, eta})
```

规则：

- `total == null` → indeterminate 条纹动画 + 「已处理 N 条」，不显示百分比。
- `state == done` → 100%，绿色，文案「完成 · 用时 3:12」。
- `state == error/partial` → 红色/黄色，文案「完成 970 · 失败 30」。
- running → `Math.min(99, Math.floor(done / total * 100))`。
- 统一 `aria-valuemin/max/now`。

CSS 只保留一套 `.progress`（尺寸 `sm/md`、色调 `ok/warn/bad`），删掉 `.pbar / .q-bar / .sc-bar / .sub-bar / .photo-banner-bar / .card-progress .bar / .sub-progress .bar / .task-bar / .scan-progress / .storage-bar` 十套中的九套。

### 4.3 轮询：一个调度器

`web/js/core/poll.js`：

```js
poll.subscribe('activity', 2000, refreshActivity, {when: () => !document.hidden});
poll.subscribe('photo.status', 1200, refreshPhotoStatus, {when: isPhotoRoute});
```

特性：同名 key 去重、在途请求不重发、页面隐藏统一降到 15s、连续失败 3 次退避到 30s、路由切换自动取消订阅。目标是全站同时最多 3 个在途轮询。

---

## 5. 模块隔离与可维护性

### 5.1 后端

**B1 全局单例 + import 副作用（最根本的一条）**

`app/runtime.py:25-70` 在模块导入时就 `Database()`、`Settings()`、`build_providers()`、创建 12 个管理器；`app/main.py:30-31` 在导入时 `ensure_dirs()`、`setup_logging()`。后果：

- 任何 `import app.api` 的脚本/测试都会连真实数据库、读真实设置；
- 无法在同一进程起两个实例（测试、预览、多租户都别想）；
- 已经被迫打补丁：`DeferredPhotoManager`（`runtime.py:35-62`）专门拦 `_restore_pending`，只为避免 import 时起线程——这是设计债的直接证据；
- `shutdown_background_services()`（`:92-127`）要逐个数每个管理器停谁，新增一个任务就得改这里。

目标：`create_app()` + `Container`，所有单例在 lifespan 里构建，路由通过 `Depends` 拿依赖。分两步：先加 `Container` 包住现有全局对象（不改调用方），再把路由改为依赖注入。

**B2 api.py 是「路由 + 业务 + DTO」三合一**

132 个路由、166 个函数里，真正薄的只有 CRUD；`/task-center`（`api.py:243-288`）一次调用 5 个管理器、拼 20 多个字段，`/activity`（`:227-240`）拼 4 个。任何字段改名都要同时改管理器、api、前端三处。前端还没全用：`task-center` 返回的 `scan/covers/subtitles/photos/backup` 五个字段前端一个都没读（grep 无引用），纯浪费查询。

目标：`api/routers/{dramas,downloads,photos,subtitles,tasks,settings,schedules,local}.py` + `services/` 编排；router 只做参数校验和 `ok()`，跨模块聚合放 service。先拆写真（21 个路由、边界最清楚），最后拆 dramas（16 个路由但逻辑最重）。

**B3 db.py 是「连接池 + 19 张表 + 迁移 + 统计」四合一的上帝类**

3730 行、165 个方法，顶部 23 处 `ALTER TABLE` 迁移；`stats()` 192 行、`list_dramas()` 175 行。20 处 `scope_table(group)` 把分区表名拼进 SQL，30 处 f-string 拼 SQL——表名/字段改名没有编译期保护。

目标：`db.py` 只保留连接、事务、`execute/query`、迁移 runner；按表簇拆 `repositories/{drama,episode,task,subtitle,photo,settings}_repo.py`。**这一步不动 schema**，纯搬方法，风险最低，但收益最大（后续每个功能只改一个 repo）。

**B4 photos.py 一个类五个后台任务、一把锁**

扫描、采集、合并、标签、三种修复共用 `self.lock` 和 7 个 job dict；`_collect_worker`、`_merge_worker`、`_scan_worker`、`_tag_worker` 各自起线程，状态字段靠约定。已经出现的问题：`collect_job["current"]` 死字段（P0-2）、`current_total` 只在不可能的条件里更新、`job` 字段有的在锁内写有的在锁外写（`photos.py:795`、`:930`）。

目标：拆 `services/photo/{scan,collect,merge,tag,repair}.py`，共享 `PhotoStore`；每个 service 只暴露 `start/stop/status`，job 用 `Progress`；采集与合并之间用队列解耦，不共享可变 dict。

**B5 两套 provider 体系**

短剧走 `providers.build_providers()` + `scraper.py` + `adapters/ph.py`；写真走 `PhotoManager.scrapers` + `adapters/{xiuren,danryoku}.py`。命名上还有 `scraper / scrapers / provider / source` 四个词指同一件事。短期不必合并，但应统一接口命名和注册入口（`adapters/registry.py`），否则新增一个写真站点要改 `runtime`、`photos`、`api` 三处。

**B6 状态持久化策略不一致**

- 落库：下载任务（`tasks`）、字幕（`subtitle_jobs`）、维护任务（`maint_jobs`）；
- 只在内存：写真扫描/采集/合并/标签/修复、封面补全、补图、标题翻译。

结果就是用户已经遇到的：重建容器后扫描和标签任务消失、进度归零，且没有「上次中断」记录。统一到 `jobs` 表后，前端只需要认识一种任务。

**B7 停机收尾靠「尽力而为」**

`runtime.py:92-127` 对 `covers/images` 没有 `stop()`，只能 join 超时；日志里自己也承认是残留项。统一任务注册表后，每个 service 实现 `stop()`，停机按注册表逆序停。

### 5.2 前端

**F1 单文件 IIFE + 85 个共享状态字段**

`web/app.js:63-127` 的 `state` 61 个字段，`photo` 子对象 24 个；任何视图都能改任何字段。典型串扰：`refreshActivity()` 里根据当前路由直接 `loadDetail`、`refreshQueueLive`、`renderTaskCenter`（`:677-684`），数据刷新函数反过来驱动视图。

目标：`core/state.js` 只放会话级状态（group、route、settings）；每个视图一个 store（libraryStore、photoStore…），视图卸载即释放；跨视图通信走事件，不直接读别人的状态。

**F2 路由是 17 分支 if/else，每个分支自己加载、自己轮询、自己渲染**

`render()`（`:6905-6971`）一个函数 17 个 `else if`；每个 `renderXxxView()` 内部再 `innerHTML` 整页、`bindXxx()`、`setInterval`。新增页面要改 5 处（NAV_GROUPS、GROUP_ROUTES、render、renderXxx、action switch）。

目标：`views/{hub,library,drama,downloads,tasks,photos,subtitles,settings,...}.js`，每个导出 `{mount(params), unmount()}`；路由表 `{pattern, view, group}` 声明式注册。

**F3 事件处理是一个巨型 switch**

`handleAction`（`:5310` 起）按 `data-action` 分支，几百个 case，任何按钮改名都可能漏改。目标：每个视图注册自己的 action handler，`core/actions.js` 只做分发。

**F4 静默失败 32 处**

`catch (_) {}` 遍布 `refreshActivity`、`refreshPhotoStatus`、`pollLoop`。后端 500 时页面继续显示上一帧「进行中」，用户以为卡住。至少要把「最后一次成功更新时间」显示出来，并在连续失败时给一条黄色提示。

**F5 没有构建、没有模块、没有前端测试**

`web/index.html` 直接 `<script src="/static/app.js?v=2.0.2">`，没有 `package.json`。好消息是不用引入打包器：浏览器原生 ES modules 就够，`<script type="module" src="/static/js/main.js?v=...">`，按目录拆文件即可，部署仍是静态文件、base 镜像不受影响。测试用 Playwright（本机已有 Edge）做 8 条路由冒烟 + 进度组件单测（`node:test`）。

**F6 版本号三处硬编码**

`app/config.py:VERSION` + `web/index.html` 的 `style.css?v=`、侧栏版本、`app.js?v=`。2.0.1 就是因为 index.html 还停在 1.15.31 导致前端缓存不刷新。应改成构建/启动时注入：`/api/health` 返回版本，前端用 `?v=${version}` 动态加载；或 entrypoint 渲染模板。至少加一条测试断言三处一致。

### 5.3 测试

454 条用例全在后端，覆盖的是「方法级行为」；没有一条验证「任务状态机」和「API 返回结构」。写真/字幕这类多阶段任务，最该测的是：

- `running` 期间永远不会出现 100%；
- `failed > 0` 时终态是 `partial` 而不是 `done`；
- 重启后 `jobs` 表能列出中断任务；
- `/api/jobs` 的字段集合稳定（契约测试）。

前端 0 测试是最大盲区：7034 行、167 个请求、13 个进度条，任何重构都没有安全网。先补 8 条路由冒烟 + 3 个进度场景截图，成本半天，收益很大。

---

## 6. 分阶段改造路线

### 阶段 0：止血（0.5–1 天，发 2.0.3）

1. 新增 `Progress` 数据类 + `progress_from_job()` 适配器（不要求所有管理器立刻改）。
2. 修 P0-1 至 P0-8：写真扫描两阶段、采集 current、标签终态、任务中心 merge 映射、`tcJobHTML` 进度条、字幕 ASR indeterminate、写真 banner 终态保留、合并双层进度。
3. 前端加一个 `renderProgress()`，先替换写真 4 个 banner + 任务中心 + 字幕行；其余暂不动。
4. 加 4 条后端单测（99% 上限、failed→partial、终态保留、phase 字段）。

验收：写真扫描从开始到结束，任何一个时刻条都在动或明确显示「不确定」；标签同步结束能看到「完成 N / 失败 M」；任务中心能看到合并进度。

### 阶段 1：前端收口（2–3 天，发 2.1.0）

1. 原生 ES modules 拆分：`core/{api,state,router,poll,format,dom}.js`、`components/{progress,banner,modal,job-row}.js`、`views/*.js`。
2. 6 份 action 轮询收敛成 `runJob()`；3 个全局轮询收敛成 `poll.subscribe()`。
3. 替换剩余 9 处进度条；删 9 套 CSS。
4. 加 Playwright 冒烟 8 条 + 进度组件单测。

验收：`app.js` 只剩 bootstrap（<100 行）；单文件最大 <600 行；写真页轮询请求从 3 路降到 1 路；所有条 running 不超过 99%。

### 阶段 2：写真与任务持久化（3–4 天，发 2.2.0）

1. `photos.py` 拆 5 个 service + `PhotoStore`；job 全部走 `Progress`。
2. 新建 `jobs` 表（或扩 `maint_jobs`），写真扫描/采集/合并/标签、封面、补图、翻译全部注册；扫描/标签带 checkpoint，重启续跑或明确标记「已中断」。
3. `/api/jobs` 上线，旧接口保留兼容字段。
4. 写真任务中心与写真页共用同一份 status 映射。

验收：重建容器后任务中心能看到「上次中断：写真扫描 3/8 分类」；扫描可以从断点继续；同一任务在写真页和任务中心显示完全一致。

### 阶段 3：后端分层（按周迭代）

1. `create_app()` + `Container`，去掉 import 副作用（先包一层，不改路由）。
2. `api/routers/photos.py` 试点（21 个路由），再 downloads、subtitles，最后 dramas。
3. `db.py` 拆 repositories（不动 schema），逐表搬方法，每搬一个跑全量测试。
4. 统一 provider 注册入口与命名。

验收：单文件 <800 行；`api.py` 只剩 router 注册；新增一个写真站点只改 `adapters/` + `registry`；全量测试仍 454+ 通过。

---

## 7. 风险与边界

- **不要先拆 db.py。** 它被所有模块依赖，先动会制造大面积冲突；先做 api/router 和 service，repo 最后搬。
- **不要一次重写前端。** 原生 ESM 可以按视图逐个迁，旧 `app.js` 和新模块并存，路由切一个验一个。
- **写真任务持久化要迁移数据库。** 升级前备份 `data/huangguo.db`；迁移只加表/加列，不改旧列。
- **依赖隔离保持不变。** 以上全部只改 `app/` 与 `web/`，`Dockerfile` 仍是 `FROM base-py312-ffmpeg-1`，发版只推几 MB 应用层。
- **进度契约先兼容后统一。** 旧字段保留一个版本，前端切换完成后再删，避免 NAS 上旧容器和新前端混跑时白屏。

---

## 8. 一句话优先级

如果只做一件事：**把「任务状态 + 进度」抽成一个后端契约和一个前端组件**。它同时解决 P0-1 到 P0-8、P1-2、P1-5，也是后续拆分 photos.py、统一轮询、做任务中心的前提。
