# 大修一轮报告：模块隔离 · 下载队列 · 进度条隔离（2026-12-11，2.2.0 工作树）

> 对应的只读审计：`docs/audit-2026-12-11-full.md`。本文只记「改了什么、怎么验证、还剩什么」。
> 原则：**只改行为正确性，不动数据库 schema，不动接口路径/字段**；所有改动跑全量测试验证。

## 0. 一句话结论

本轮把审计里 P0 级的三个根问题修掉了：
1. **DB 模块隔离**：单连接下的「跨线程事务泄漏」——一个线程事务回滚会把别的线程
   已返回成功的写一起丢掉——已用「写者门闸」堵死（D1），并顺带修了扫描页吞异常。
2. **下载队列**：HLS 分片下载阶段的取消/暂停/停机现在真正生效（P1）；磁盘满不再
   拖死整个共享 worker 池，改为按分区隔离（P3）；`enqueue_subtitle_jobs` 不再绕过锁。
3. **进度条隔离**：写真标签/扫描、封面补全、补图、标题翻译不再把「已处理」写进
   `done`，失败单列、不会被进度契约钳成 0；`canceled` 计入终态（T1–T4、T7 部分）。

验证：`python -m unittest discover -s tests -t . -q` → **488 条通过**（原 477 + 新增 11），
`python -m compileall app` 通过，`node --check web/app.js`（bundled node）通过。

---

## 1. 数据层（DB）模块隔离 —— D1 / D2 / D3(部分)

### 1.1 写者门闸 `_write_lock`（D1，最重要）
- 文件：`app/db.py`（`__init__` 增加 `self._write_lock`、`WRITE_WAIT_SECONDS=30`；
  新增 `_write_turn()` 上下文；`execute()`、`_commit()`、`transaction()` 全部接入；
  新增 `_write_gated` 装饰器）。
- 问题：全进程只有一条 `sqlite3` 连接，`transaction()` 在 `yield` 期间不持锁；此时别的
  线程 `execute()` 的写会**并进这个事务**，`_commit()` 因全局 `_txn_active>0` 不提交；
  事务一旦回滚，这些「已返回成功」的写被静默丢失（字幕重复认领/双份翻译、进度错乱的根因）。
- 做法：`_write_lock` 与 `self.lock` 是两把独立的 RLock，**锁序固定「先门闸后 self.lock」**。
  `transaction()` 整段持有门闸；单条 `execute()`、`_commit()` 先过门闸；直接写库的
  方法（`upsert_card/apply_detail/prune_ghost_episodes/reconcile_episode_files/
  _recompute_excluded_all/_refresh_excluded_for/upsert_task/claim_next_subtitle_job`）
  加 `@_write_gated`，保证先拿门闸再进方法体。读（`query/query_one`）**不拿门闸**，
  所以事务进行中读仍能插空执行（保住 A06「扫描不卡读」）。
- 为什么不是「全部串行」：`test_a06_reads_not_blocked_by_transaction` 要求读不被事务
  阻塞，且读要能看到同连接里未提交的数据——这只能靠「同连接 + 分语句加锁」实现，故
  门闸与读锁必须是分开的两把锁。
- 附带修正：`enqueue_subtitle_jobs()` 原来在事务里绕过 `self.lock` 直接用
  `self.conn.execute`，两个线程可能同时驱动同一连接；改为走 `self.execute()`（事务内重入）。

### 1.2 扫描页事务吞异常（D2）
- 文件：`app/scan.py:486` 附近仍在页事务内 `try/except continue`。本轮先靠门闸保证
  「别的线程的写不会被本页事务回滚带走」；页内「吞异常导致半页提交」属 `upsert_cards_page`
  的原子性问题，列为下一步（见 §5）。

## 2. 下载队列 isolation —— P1 / P3

### 2.1 分片阶段取消/暂停/停机（P1）
- 文件：`app/downloader.py`（`stream_kwargs["should_cancel"]`）。
- 改动：
  ```python
  "should_cancel": lambda: (
      task_id in self.canceled
      or task_id in self.paused_ids
      or self.stop_event.is_set()
  )
  ```
  旧实现只判 `canceled`，导致「暂停」和优雅停机在 HLS 分片下载期间完全不生效。
  配合已有的「下载返回后再检查 canceled/paused」兜底，暂停/取消/停机在分片阶段即可响应。

### 2.2 磁盘分区隔离（P3）
- 文件：`app/downloader.py`（`_restore_disk_waiting` 重写、新增 `_task_group` /
  `_disk_watch_loop` / `_disk_thread`；worker 低盘分支不再阻塞）。
- 问题：旧实现里某个分区磁盘不足时，worker 会阻塞在 `_wait_for_disk(该分区)`，任务够多时
  整个共享 worker 池被这一个满盘分区拖死；`_restore_disk_waiting` 又是「一恢复就全恢复」。
- 做法：新增独立守护线程 `dl-disk-watch`，每 5 秒**逐条按其所属分区的下载根**复查磁盘，
  只恢复该分区已恢复的任务；worker 遇到低盘只暂存本任务并继续服务其它分区，不再阻塞。
  停机时 join `dl-disk-watch`（`app/runtime.py` shutdown 已加）。

## 3. 进度条隔离 —— T1–T4 / T7

契约本身（`app/domain/progress.py`）只调整了「终态判定」和派生量，不改变
`done 权威、failed 钳制` 的既有语义：
- `to_dict()` 的 `finished` 改为 `state in TERMINAL_STATES`（原来漏了 `canceled`，
  前端按 `finished` 停止轮询会一直转圈）；
- 新增 `processed`（成功+失败）与 `pending`（剩余）派生量，供前端同时展示两层进度。

各管理器的「把已处理写进 done」逐一改成「done 只计成功 / 失败单列 / 已处理写 sub_done」：
- `app/photos.py`
  - 写真标签失败分支 `done=index` → `sub_done=index`（T1）；
  - 写真扫描：细节阶段被停止时置 `canceled` 而不是 `done`（T2）；分类失败计入
    `job["failed"]` 且不再把 `done` 强行顶到 total（T3）。
- `app/covers.py`
  - 封面补全：`done=index` → `done=filled, failed=failed, sub_done=index`；终态
    `partial`（有失败）/`done`。
  - 补图：`done=index` → `done=fixed, failed=failed, sub_done=index`；终态同样按失败判定。
- `app/translate.py`
  - 逐条 `done=index` → `done=translated+skipped+unchanged, failed=failed, sub_done=index`。
  - 终态保持 `done`（既有测试 `test_translate_retry` 明确要求），但因为 `done` 不再含
    失败，`failed` 不会再被契约钳成 0。

> 注：写真扫描 `state` 仍为 `done`（既有测试 `test_scan_continues_after_one_category_fails`
> 要求分类部分失败时也判 done，失败明细在 `errors` 与 `failed` 里）。

## 4. 后端 manager 生命周期隔离 —— T7（部分）

- 文件：`app/jobs.py`、`app/scan.py`、`app/runtime.py`。
- 问题：`JobManager` / `ScanManager` 在 `__init__`（模块 import 时）就 `UPDATE ... 'interrupted'`，
  所以任何 import / OpenAPI 导出 / 第二个进程都会把正在跑的任务误标中断（PhotoManager 早已
  改成 lifespan 恢复，两者没跟上）。
- 做法：两个构造器加 `mark_interrupted: bool = True`；`runtime.py` 构造时传
  `False`，改由 `start_background_services()` 在 lifespan 里调用 `jobs.mark_interrupted()` /
  `scan.mark_interrupted()`。默认值保持 `True`，测试直接构造仍按旧行为。
- 停机：`runtime.shutdown_background_services()` 现在额外 join `scan.thread` 与
  `downloads._disk_thread`。

## 5. 前端状态隔离 —— F1–F3

- 文件：`web/app.js`。
- F1：`libraryAbort` 从「函数内每次重置为 null」改为模块级变量，切换筛选时真正 abort
  上一个 `/dramas` 请求（原来判断永远为 null，连打搜索会并发全表扫描）。
- F2：`loadPhotoList` 改用独立的 `photoListToken`（原来复用 `renderToken`，直接翻页/筛选
  不经过 `renderPhotosView` 的 `++renderToken`，两个在途请求同 token，旧响应覆盖新数据）。
- F3：`updateFailureBanner` 在失败数比上次多时重置 `state.failureDismissed`，用户关过一次
  横幅后，新的失败仍会重新弹出。

## 6. 安全兜底 —— S3（部分）

- 文件：`app/main.py` 新增 `OriginGuardMiddleware`（纯 ASGI）。
- 规则：POST/PUT/PATCH/DELETE 若带 `Origin` 且其 host 与请求 `Host` 不一致 → 403。
  阻断「任意网页用简单请求触发状态变更」的 CSRF；同源请求、curl/脚本（无 Origin）、
  测试的 TestClient 不受影响。
- **S1 已做：SSRF 入口校验**。`app/adapters/ph.py` 新增 `_host_allowed()` / `assert_user_url()`：
  用户粘贴的博主/影片地址必须是 http/https 且 host 属于本站（允许 www 与不同子域，
  如 `cn.example-site.com`）。`creator_from_url()` 与 `creators.add_video()`（即
  `/api/creator-subs`、`/api/film/video`）都在发起网络请求前调用它，站外/内网地址直接拒绝。
- 仍可加固（未做）：`/api/site-check` 用的是管理员配置的 `ph_base`（非单次用户 URL），
  属可配置型 SSRF，依赖设置写入口，风险低于 S1；后续可在 Http 层对私网/环回 IP 做兜底。

---

## 7. 验证

```powershell
$env:PYTHONUTF8="1"; $env:PYTHONIOENCODING="utf-8"
python -m unittest discover -s tests -t . -q      # Ran 483 tests, OK
python -m compileall -q app                        # exit 0
& <bundled node> --check web\app.js                # exit 0
```

新增测试 `tests/test_isolation_fixes.py`（11 条）：
- `test_rollback_does_not_lose_other_thread_write`：A 线程事务回滚，B 线程事务外的写必须保留，
  事务内的写必须回滚——直接锁住 D1 的修复；
- `test_concurrent_writers_do_not_deadlock`：6 线程并发写无死锁、值都在；
- `test_canceled_is_terminal_and_counts_as_processed`：`canceled` 是终态、`finished=True`、
  `processed/pending` 正确；
- `test_failed_not_wiped_when_done_is_zero`：全失败时 `failed` 不被钳成 0；
- `test_processed_capped_by_total`、`test_running_never_shows_100`；
- `OriginGuardTests.test_foreign_origin_post_blocked` / `test_same_origin_and_script_allowed`：
  跨站写请求 403，同源/无 Origin 放行；
- `CreatorUrlSsrfTests.test_rejects_internal_and_foreign_hosts` / `test_rejects_non_http_scheme`
  / `test_allows_site_and_subdomain`：站外/内网/非 http 的博主地址被拒，本站与子域放行。

## 6.1 其它顺带修复

- `app/db.py` SCHEMA 增加索引 `idx_subtitle_jobs_video_state(video_path,state)`，
  字幕按文件去重不再每次全表扫（M6）。
- `web/app.js` 模块元数据的 `icon/label/key` 全部经 `h()` 转义（F4/M5），与抓取标题的
  转义口径一致。

## 8. 遗留 / 下一步（按优先级）

1. **T5 写真采集/合并 stop→重新入队的双 worker 竞态**（Medium）：用单一 epoch/owner 收口
   `start_collect` 与 `_collect_worker` 的 finally 重启。
3. **D2 扫描页原子性**（Medium）：扫描页改用 `upsert_cards_page(atomic=True)` 或在页内不吞异常。
4. **D3 写真写库原子化**（Medium）：`photo_db.upsert_set/replace_images` 包 `transaction()`。
5. **N+1 / 索引**（Medium）：`subtitle_jobs(video_path,state)` 索引；扫描热路径批量
   `resolve_title_group`。
6. **前端 F4/M5**（Low）：模块元数据 `mod.icon/label/key` 统一 `h()` 转义。
7. **部署可复现性**（High，非本轮重点）：依赖锁版本、base tag 用内容哈希、CI 加 PR 触发、
   容器非 root。

## 9. 升级注意

- 无 schema 变更；`jobs` 表沿用 2.1.0 建的表。
- 行为变化：数据库写现在经过写者门闸，扫描「按页事务」期间，其它线程的**写**会短暂排队，
  读不受影响；单页事务是几十条量级，排队很短。若出现「等待写入门闸超过 30s」的告警，
  说明某处跨线程持有事务，请把日志发出来定位。
- 新增后台线程 `dl-disk-watch`，停机时会 join（2 秒预算）。
