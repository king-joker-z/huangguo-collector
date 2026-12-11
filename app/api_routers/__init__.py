"""API 路由拆分（按域拆文件）。

每个模块一个 `APIRouter`，由 `app.api` 统一挂载。跨模块的管理器暂时仍通过
`app.api` 的全局对象取，等 `Container` 落地后再换成 `Depends`——这样测试里的
`mock.patch.object(api, "photos")` 继续有效，拆分不会顺手把测试全部改一遍。

已拆出（2026-12-11，全部完成）：

- `photos.py`：`/api/photos*` 21 个路由、三个修复任务子系统
- `subtitles.py`：`/api/subtitles*` 12 个路由
- `tasks.py`：`/api/tasks*`、`/api/downloads/*`、`/api/history`
- `dramas.py`：`/api/dramas*`、`/api/actor-options`、`/api/open-root`、批量操作
- `settings.py`：`/api/settings*`、`/api/fs/*` 与文件系统根校验
- `creator_subs.py`：`/api/creator-subs*`、`/api/film/video` 与博主页诊断
- `schedules.py`：`/api/schedules*`、`/api/scan-marks/full`
- `system.py`：health/site-check/stats/overview/activity/task-center/assets/
  日志/维护任务/jobs/modules/providers
- `duplicates.py`、`updates.py`、`subscriptions.py`、`tags.py`
- `scan.py`、`covers.py`（含 `/covers/backfill`）、`nfo.py`、`art.py`
- `title_sync.py`、`images.py`、`title_translate.py`、`playback.py`

`api.py` 里对测试直接调用的路由函数与 `task_center` 用到的查询辅助函数做了
重新导出；`Container` 落地时删掉。
"""
