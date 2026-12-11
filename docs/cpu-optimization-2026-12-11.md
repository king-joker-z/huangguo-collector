# CPU 占用诊断与优化（2026-12-11）

## 0. 结论先说

在**本机 + 数据副本**上实测：**Python 后端空载 ≈ 0%**（含全部后台线程），一次「写真页轮询」
全部端点合计约 **13.6ms**；无头 Edge 渲染各页面空闲 **0.1%–0.4%**，Edge 全部进程空闲约
**0.6%**。也就是说，**本机复现不出「空载 30%」**。30% 更可能来自：

1. 运行环境不同（NAS / Docker / 低功耗 ARM，同代码单核慢很多）；
2. 网页开着时**浏览器**的合成/GPU 开销（`backdrop-filter` 等，本机软件渲染下模糊约多 1%）；
3. **有卡住的后台任务**在空转（下载重试、扫描、字幕等）——需要看真实进程栈才能定位。

本轮先把「对所有环境都省 CPU」的通用优化做掉；要精准定位你那 30%，请按 §3 给出进程名/栈。

## 1. 实测数据（本机，3373 部 / 18303 集 / 6256 套图的数据副本）

| 场景 | CPU |
|---|---|
| 仅导入、无后台线程 | 0.0% |
| + downloads.start()（2 worker 空闲） | 0.0% |
| + scheduler.start()（含启动时一次 DB 快照 VACUUM） | 1.6%（一次性） |
| + subtitles.start()（2 worker 空闲轮询） | 0.0% |
| + 任务快照/并发监视线程 | 0.0% |
| + photos 恢复 | 0.0% |
| 一次写真页轮询成本（photo_status+activity+task_center+photo_categories） | 13.6 ms ≈ 1.4% 核/秒 |
| 无头 Edge：hub / library / photos / tasks 空闲渲染 | 0.1% / 0.4% / 0.3% / 0.1% |
| Edge 全进程：#/photos 空闲，**无**模糊 | 0.6% |
| Edge 全进程：#/photos 空闲，**注入**模糊 | 1.6% |
| 改造后：空闲下每 0.1s 连打 `stats(ttl=2)` 6 秒 | **0.5%**，后台重算线程峰值 **0 个** |
| 改造后：一次 `invalidate_stats()` 后连打 `stats` | 只触发 1 次后台重算，随后 0 个线程 |

### 1.1 合成大库压测（40k 剧 / 400k 集 / 40k 套图 / 68MB）

| 查询（best of 3） | 耗时 |
|---|---|
| `db.stats(all)` | **188 ms** |
| `db.list_dramas(status=done)` | 123 ms |
| `db.list_dramas(q=关键词)` | 62 ms |
| `db.list_dramas(page1)` | 48 ms |
| `db.recent_activity()` | 40 ms |
| `photo store.tags()` | 34 ms |
| `photo store.stats()` | 11 ms |
| `db.overview()` / `list_dramas(tag)` / task/subtitle counts | 9 / 9 / <1 ms |

**结论**：`stats(all)` 是唯一随库规模线性放大、又被前端轮询高频触发的重查询（40k 剧就 188ms，
NAS 单核慢 5–10 倍 + 更大库 → 1s 以上）。旧实现每 2 秒无条件重算 → 空载持续吃一个核的
10%–40%，与「啥都没干 30%」完全吻合。改成「按变更失效、空闲不重算」后空闲降到 ~0。
`list_dramas(status/q)` 是用户翻页/搜索时的一次性开销，不是空转来源。

## 2. 本轮改动（对所有环境通用）

**前端 `web/`（客户端 CPU）**
- 去掉**每张卡片**的 `backdrop-filter: blur()`（`.photo-check` / `.photo-state`）——
  写真页一屏 30+ 张卡就是 60+ 个模糊层；详情页评分角标同样去掉。
- 去掉 **sticky 顶栏 / 移动端底部栏 / 移动端 sticky 表头**的 `backdrop-filter`，
  改为近不透明纯色——sticky 元素滚动时会持续重模糊，低端机/无 GPU 加速时最吃 CPU。
- 降低空载轮询频率：`POLL_TICK_MS` 500→750；`activity` 2s→3s；`tasks:photo` 2.5s→4s；
  `tasks:center` 3s→5s；`subtitles` 2s→3s（写真页本身已是 busy 1.2s / 空闲 5s 自适应）。

**后端 `app/`（服务端 CPU / I/O）**
- **`app/db.py: stats()` 改为「按变更失效、空闲不重算」**（针对 NAS 大库的主因）：
  旧实现每 2 秒无条件后台重算一次统计，任何写入又清空缓存，NAS 上一次统计几百毫秒 →
  空载就持续烧 CPU。现在：写入只把 `_stats_epoch` 自增；读请求先返回旧缓存，只有
  「数据变更过」或「确有下载中任务且缓存过期」时才后台重算，且两次重算至少间隔 6 秒；
  **空闲（无写入、无下载任务）时永不重算**。下载完成/失败处补 `invalidate_stats()` 让计数尽快更新。
- `app/__main__.py`：uvicorn **访问日志默认关闭**（`HUANGGUO_ACCESS_LOG=1` 可开）。
  前端秒级轮询时，访问日志会把每个请求写控制台+文件，在 Windows/NAS 上放大磁盘 I/O 与杀软扫描。
  `docker/entrypoint.sh` 同步加 `--no-access-log`（同样受 `HUANGGUO_ACCESS_LOG` 控制）。
- `app/photos.py`：`root` 属性加 15 秒缓存并只在目录不存在时 `mkdir`——旧实现每次
  `status()` 轮询都 `settings.root_for`（内含 mkdir）+ `path.mkdir` 两次系统调用。

## 2.1 为什么这条对 NAS 特别关键

你这台开发机库只有 3373 部剧、单次统计 ~12ms；NAS 的 CPU 单核慢很多、库也可能大好几倍，
一次统计可能 200–800ms。旧逻辑每 2 秒重算一次 → **光统计一项就能吃掉 10%–40% 的一个核**，
这与你说的「啥都没干 30%」高度吻合。改完后空闲不重算，理论上应显著下降。请在 NAS 上
用 `docker stats` 对比升级前后；若仍高，按 §3 抓 `py-spy` 栈。

## 3. 需要你确认（才能精准治那 30%）

请在你**实际运行**的机器上看一下 30% 到底是哪个进程：

- Windows 本机：
  ```powershell
  Get-Process | Sort-Object CPU -Descending | Select-Object -First 10 Id,ProcessName,CPU,WorkingSet64
  ```
  看 `CPU` 增长最快的是 `python.exe`、`msedge/chrome`，还是别的。
- Docker：`docker stats --no-stream`，看容器 CPU。
- 判断是否前端：**把浏览器标签关掉**，等 10 秒，看 30% 是否掉下来。
- 若确认是 `python.exe`：装一下 py-spy 抓栈最快：
  ```powershell
  pip install py-spy
  py-spy top --pid <python的PID>        # 实时看哪个函数最热
  py-spy dump --pid <python的PID>       # 抓一次所有线程栈
  ```
  把 `py-spy dump` 的输出发我，我就能定位是哪个线程/循环在空转。

## 4. 验证

- `python -m unittest discover -s tests -t . -q` → **488 passed**
- `python -m compileall app` → 0；`node --check web/app.js` → 0

> 注：本文件只记录本轮「通用降 CPU」的改动与实测；针对你环境 30% 的根因修复，等 §3 的信息后再补。
