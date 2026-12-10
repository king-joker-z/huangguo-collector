"""API 路由拆分（按域拆文件）。

现阶段只做「边界」：每个模块一个 `APIRouter`，由 `app.api` 统一挂载。
跨模块的管理器暂时仍通过 `app.api` 的全局对象取，等 `Container` 落地后再换成
`Depends`——这样测试里的 `mock.patch.object(api, "photos")` 继续有效，
拆分不会顺手把测试全部改一遍。

已拆出（2026-12-10）：

- `photos.py`：`/api/photos*` 21 个路由、三个修复任务子系统
- `subtitles.py`：`/api/subtitles*` 12 个路由
- `tasks.py`：`/api/tasks*`、`/api/downloads/*`、`/api/history`

`api.py` 里对 `tasks` / `clear_tasks` / `history` 与四个任务查询辅助函数做了
重新导出，仅为了不动现有测试与 `task_center` 的调用点；`Container` 落地时删掉。
"""
