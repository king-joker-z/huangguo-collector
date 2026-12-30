# CHANGELOG v2.3.25
## 2.3.25 xHamster 支持用户视频页订阅 + 跨站同名博主去重
### 新增
- **xHamster `/users/<名字>/videos` 订阅**：贴 `https://xhamster.com/users/mynewlygoing/videos`（或 `/users/<名字>`）自动识别，`creator_key=users/<名字>`，`page_url=.../users/<名字>/videos`；分页 `.../videos/{n}`，页数读 `window.initials.maxVideoPages`
  - 用户页 DOM 只渲染前 10 张完整卡片、后 20 个 `video-thumb` 是懒加载空壳；列表改从 `window.initials.videoListComponent.videoThumbProps` 解析（整页 30 条 title/URL/封面/时长/views）
  - 用户名从 `.user-name` 解析；详情 `creator_key` 也支持 `users/<名字>` 类型
- **跨站按博主同名去重**：添加博主时若同名博主已在另一个站点订阅（比较忽略大小写/多余空白），先不添加、不下载头像、不落库，返回 409 并提示「同名博主已在该站点订阅；如要换站点，请先删除原订阅」；同站同名不拦

### 测试
- `tests/test_xhamster.py` 扩到 18 条（用户页 URL/列表/分页/名称、跨站同名冲突与删除后重试）
- 全量 **588 条测试通过**，`node --check web/app.js` 通过

# CHANGELOG v2.3.24
## 2.3.24 xHamster 支持频道 / 色情明星订阅 + 单个影片添加
### 新增
- **xHamster 订阅支持三类主页**：`/creators/<名字>`、`/channels/<名字>`、`/pornstars/<名字>`。贴 `https://xhamster.com/channels/nu-cosplay` 或 `https://xhamster.com/pornstars/myra-moans` 自动识别，`creator_key` 为 `channels/nu-cosplay`、`pornstars/myra-moans`。
  - channels / pornstars 主页本身就是视频列表，主区块是 `section[data-role="thumb-list-block"][data-block="best"]`；分页路径 `/<kind>/<slug>/{n}`（读 `lastPageNumber`）
  - 频道名从 `h1`（去掉「Porn Videos…」后缀）解析、头像取 `landing-info__logo-image`；详情 `creator_key` 也支持 channels/pornstars 类型
- **xHamster 单个影片添加**：「演员订阅 → ＋ 单个影片」现在支持粘贴 `https://xhamster.com/videos/<slug>-<idHash>`；抓页面 `videoModel.id` 以 `xh_<数字ID>` 入库（与演员订阅列表 ID 一致，不会重复），`source=xh`、`module=xh_creator`；重复添加会提示已在媒体库

### 测试
- `tests/test_xhamster.py` 扩到 15 条：单影片添加（含重复）、channels/pornstars URL 规范化、频道名称/头像、best 主列表、详情 creator_key 三种类型
- 全量 **585 条测试通过**，`node --check web/app.js` 通过

# CHANGELOG v2.3.23
## 2.3.23 新增 xHamster 站点订阅 + 1080 最高画质 + 演员订阅按站点筛选
### 新增
- **xHamster 站点订阅**：新增 `xh` 来源与 `xh_creator`（xHamster 博主）模块，归欧美影视。`演员订阅 → 添加博主` 贴 `https://xhamster.com/creators/<名字>` 自动识别（`creator_key=creators/<名字>`，列表 `.../newest`）；`xh_base` 默认 `https://xhamster.com`，设置页可改。
  - 列表只取 `section[data-role="thumb-list-block"][data-block="newest"]` 的 `div.video-thumb[data-video-id]`，排除「Porn Videos of Other Creators」推荐区；分页为路径式 `.../newest/<n>`（读 `window.initials.paginationComponent.lastPageNumber`）
  - 详情：h1 标题、`videoTagsComponent.tags` 标签、duration/views/rating/created；播放：HLS master 变体 + `downloadDropdownComponent.sources.mp4` h264 直链
- **演员订阅面板可按站点筛选**：全部站点 / Pornhub / xHamster 三个按钮（数量），每张博主卡显示站点徽标（Pornhub/xHamster）
- **最高画质 1080**：xHamster `get_playback` 合并 h264 mp4 直链（144–720）与 HLS master 的 1080 变体（AV1），`stream_url('hevc')` 取 1080

### 修复
- **演员订阅 page_url 被改成主页 URL**：`add()` 在 `/videos` 页临时 403 退到 profile 页时，旧 `parse_listing` 误命中「最热」2 条导致 `page_url` 写成无 `/videos` 的地址，upload tab 变 `.../upload` 404、头像也抓不到。现在 page_url 永远用规范 `.../videos`；`list_url` 兼容旧坏数据；`refresh` 自动纠正并补头像
- **xHamster 下载「播放列表反复拉取失败」**：其 HLS 变体是直接列分片的媒体播放列表（无 #EXT-X-STREAM-INF），`_load_segments` 以前当 master 解析返回 None。现在支持媒体播放列表；并优先 h264 mp4 直链（之前只到 720p 太糊）、合并 HLS 1080
- **下载失败清理崩溃**：`_cleanup_tmp` 把 sqlite3.Row 传 `nfo.is_movie` 触发 AttributeError；`_process` 的 drama 改 dict
- **ph 适配器稳健性**：`_blocked` 识别 leastFactor 挑战页/维护页，`_get_text` 对 HTTP 403/挑战页重试；补 `#claimedRecentVideoSection`/`#claimedUploadedVideoSection` 主列表选择器；头像路径兼容 Windows 反斜杠

### 测试
- 新增 `tests/test_xhamster.py` 11 项 + `test_ph.py` 4 项 + 前端站点筛选 1 项
- 全量 **581 条测试通过**，`node --check web/app.js` 通过

# CHANGELOG v2.3.22
## 2.3.22 下载队列批量取消 + 删除演员订阅时连带取消任务
### 新增
- **下载队列支持批量取消**：活动任务行可勾选，工具条新增「全选筛选结果」「取消选中 N 条」「按当前筛选取消 N 条」（当前分区 + 搜索词 + 状态一起生效）；媒体库批量条也新增「取消下载」。
- 新接口 `POST /api/tasks/bulk-cancel` 支持 `ids` / `drama_ids` / `group+q+states` 三种方式；`GET /api/tasks/ids` 供全选筛选结果使用。批量走与单条取消相同的 `downloads.cancel`（下载中杀进程、状态置 canceled、分集回 pending）。
- **删除演员订阅会连带取消该博主还在排队 / 下载中 / 暂停的任务**：同时清掉 `scan_pending_auto_download` 和扫描内存中的待自动下载，接口返回 `cancelled` 数量。

### 修复
- 修复删除演员订阅后，之前自动下载入队的任务仍在队列里继续下载的问题（原来删除只删 `creator_subs` 行，不碰 tasks）。
- 队列页原来没有批量入口，`/api/tasks/clear` 又禁止清 queued/downloading/paused，导致已入队任务没法按筛选批量移除。

### 测试
- 新增 `tests/test_queue_bulk.py` 6 项：按筛选取消、ids 跳过非活动、drama_ids、task_ids 筛选、drop_pending_auto、删订阅取消任务 + 清 pending。
- 全量 **565 条测试通过**，`node --check web/app.js` 通过。

# CHANGELOG v2.3.21
## 2.3.21 欧美影视：演员订阅可选「已上传 / 标记」视频
### 新增
- **演员订阅可选视频来源**：pornstar 主页有两条视频列表——「已上传的视频」（`/pornstar/<slug>/videos/upload`）和「标记的视频」（`/pornstar/<slug>/videos`）。添加博主时新增「采集哪些视频」两个复选框，可只选已上传、只选标记，或两个都选（默认都选）；博主卡片显示来源徽标（仅上传 / 仅标记 / 上传+标记），下拉可随时切换。
- **`creator_subs.video_sources` 新列**（`tagged` / `upload` / `both`，默认 `tagged`）：老订阅行为不变，启动时自动迁移补列。
- 上传列表沿用现有解析与翻页：upload tab 为 `sub:{id}:upload` → `.../videos/upload`；「立即采集」会把该订阅选中的列表全部扫到。
- 粘贴 `.../videos/upload` 地址时自动识别为上传列表；`/api/creator-subs/{id}/probe` 支持 `?source=upload`。

### 测试
- 新增 5 项单元测试：上传 tab 与 URL、both 双 tab、URL 提示、来源推断、立即采集扫到上传 tab。
- 全量 **559 条测试通过**，`node --check web/app.js` 通过。

# CHANGELOG v2.3.20
## 2.3.20 翻译 LLM 回退修复：Key 可留空 + 推理模型空 content 重试
### 修复
- **OpenAI 兼容源不再强制要求 Key**：只要求已填接口地址，Key 留空时不发送 `Authorization` 头，可直接接本地推理服务（vLLM / Ollama / Magnitude 等）；`source_status()` 的可达性判断同步放宽。
- **推理模型返回空 content 不再冒充译文**：推理默认开启会把 `max_tokens` 全部消耗在推理过程上，`content` 为 null、`finish_reason=length`，旧逻辑会把它当作失败或原文。现在改为两轮尝试：先带 `reasoning={"effort":"none"}` + `max_tokens=512`；若 `content` 为空则去掉该参数、放宽到 `max_tokens=1000` 重试。
- **服务端拒绝 `reasoning` 参数时自动降级**：首轮 HTTP 4xx 且响应体包含 `reasoning` 字样时，记录警告并改用无该参数的请求重试，不再直接报错。
- **多行回复只取第一行**：避免模型把解释或拒答文字带进译名。

### 界面
- 翻译设置页帮助文案补充：本地推理服务 Key 可留空；服务只监听 `127.0.0.1` 时需端口转发或反向代理暴露给 NAS。

### 测试
- 新增 `test_llm_base_only_without_key_works`：仅填地址、Key 为空时源可用且不带 `Authorization`。
- 新增 `test_llm_content_none_not_returned_as_none`：首轮 `content` 为 null，扩预算重试成功，共 2 次请求。
- 新增 `test_llm_reasoning_rejected_falls_back`：首轮 400 拒绝 `reasoning`，次轮去掉该参数成功。
- 本版按用户要求跳过本机测试，测试由 GitHub Actions 的 test job 执行。

# 更新日志（CHANGELOG）

## 2.3.19（2026-12-19）—— 博主影片页：点击头像看该博主的影片

### 新增
- 欧美影视「演员订阅」页：博主卡片头像与名字改为可点击按钮（悬停显示 ▶ 提示），点击进入 `#/creator/<id>` 专属影片列表。
- 博主影片页页头：头像、名称、影片数 / 已下载 / 下载中 / 待翻译统计 + 「立即采集」「翻译标题」「返回演员订阅」。
- 复用媒体库完整工具栏与筛选：未下载 / 下载中 / 部分下载 / 已完成 / 有更新 / 收藏 / 已订阅状态筛选、只看未下载、搜索、排序、分页、全选筛选结果与批量操作。

### 细节
- 进入不同博主时自动重置搜索/状态/标签/排序，只保留 `creator:KEY` 精确筛选；后台刷新（采集/翻译结束）保留当前状态筛选。
- 从博主影片页点进详情，详情页「返回」回到该博主影片页并保留筛选；离开博主页回媒体库/演员订阅时自动清除博主筛选。
- 博主页隐藏全局演员下拉与全局状态计数，进度条改用该博主自己的 已下载 / 影片数；侧栏高亮演员订阅、移动端底栏高亮媒体库。

### 测试
- 新增 `tests/test_frontend_creator_videos.py`：路由、头像/名字入口、状态筛选兼容、详情页来源返回守卫。
- 全量 **551 条通过**；`node --check web/app.js` 通过。

## 2.3.18（2026-12-19）—— 一键到顶 / 到底

### 新增
- 页面右下角新增浮动「到顶 / 到底」按钮（`#scroll-dock`）：长列表页滚轮翻页太慢，点一下即可滚到页面顶部或底部；尊重系统 `prefers-reduced-motion`，开启时改为瞬间跳转。
- 页面可滚动时按钮自动显示，短页面不占位；处于顶部时「到顶」禁用、处于底部时「到底」禁用；滚动、窗口缩放、异步内容变化（`ResizeObserver`）都会实时刷新状态。
- 按钮层级（z-index 19）低于顶栏、批量条、移动底部导航和弹窗，高于卡片悬停层，不遮挡底部保存条/批量条。

### 测试
- 新增 `tests/test_frontend_scroll_dock.py`：校验按钮结构、`scroll-top` / `scroll-bottom` 动作绑定与样式。
- 全量 **546 条通过**；`node --check web/app.js` 通过。

## 2.3.17（2026-12-13）—— 漫画按分类批量采集

### 新增
- 漫画工具栏新增「采集该分类未打包全部」；没有选中分类时显示「采集全部未打包（不限量）」。点击后先统计当前分类/搜索条件下未打包数量，确认后把整个筛选项入队，不再只取前 100 本。
- `ComicStore.collect_ids()`：按 `category/q/state/favorite` 筛选，每页 100 条自动翻页取完全部 id，支持 limit 截断；`ComicManager.start_collect(..., filters=...)` 接受筛选对象。
- `/api/comics/collect` 接受 `filters`；`limit=0` 表示当前筛选全部。原有 `state/limit` 兼容路径和「快速采集前 100 本」保留。

### 行为
- 分类批量固定使用 `state=undone`，只采集待打包、失败、缺页待补的漫画，不会把已打包的重新下载；队列仍走现有并发、限速、缺页容忍和停止逻辑。
- 统计数量与列表使用同一套筛选条件；搜索词有值时也会一起带上并在确认框提示。

### 测试
- 新增 `test_collect_ids_filters_by_category_and_state`：分类 + undone 过滤、limit 截断、ids 去重。
- 新增 `test_collect_filter_category_queues_only_that_category`：扫描 3 个分类后按单分类批量入队，仅进入该分类的 4 本。
- 全量 **543 条通过**；`node --check web/app.js` 通过。

## 2.3.16（2026-12-13）—— 首轮缺页容忍 + 缺页比例

### 修复
- **首轮就带容忍值**：2.3.15 的容忍逻辑在 `_download_pages` 首轮仍传 `allow_missing=0`，必须等首轮失败、刷新页表成功后才在第二遍生效；刷新页表失败时整本仍会判失败。现在首轮直接按 `max(绝对下限, 总页数×比例)` 下载，坏页在范围内直接进入打包流程。
- **刷新页表失败不拖垮整本**：首轮已有可打包结果时，刷新页表只作为“尽量补缺页”的增强；刷新失败、刷新后仍缺页，都回退到首轮结果打包，不再把几百页只坏一两页的书标成失败。
- **新增缺页比例**：`comic_missing_page_ratio`，默认 1%，允许页数按总页数放宽并封顶 20；例如 193 页允许 2 页、211 页允许 3 页；「允许缺页上限」设 0 时严格，比例不生效。
- 缺页记录的总页数按最终采用的页表计算；补充 `_refresh_album` 统一刷新页表与章节页数。

### 测试
- 新增 `test_packs_when_refresh_page_table_fails`：首轮 1 页坏图、刷新页表失败，仍生成缺页 CBZ 并标部分完成。
- 新增 `test_missing_limit_scales_with_book_size`：19/185/193/211/1000 页的允许缺页数符合“绝对下限 + 1% 比例”，上限 0 严格。
- 全量 **541 条通过**；`node --check web/app.js` 通过。

## 2.3.15（2026-12-13）—— 源站坏页容忍与缺页补采

### 新增
- **允许缺页上限**：设置项 `comic_missing_page_tolerance`，默认 `1`，范围 0–20。刷新阅读器页表后仍缺页、且缺页数不超过该值时，不再整本失败，而是用剩余页打包 CBZ，并标记为 `partial`（部分完成），错误栏记录缺页页码和原因。
- **缺页只补坏页**：`partial` 会保留工作目录；任务中心显示「补缺页」按钮，重试时按文件名跳过已下载页，只下载缺页；补齐后自动转为 `done`，并清理临时目录。即使接口收到 `force=true`，`partial` 也不会删工作目录。
- `comic_stats` 新增 `partial` 计数，CBZ 体积统计包含缺页 CBZ；前端「已打包」显示完整 CBZ + 缺页 CBZ，并提示待补数量。

### 修复
- 漫画采集 `_download_pages` 改为返回 `(文件列表, 错误列表)`；缺页在容错范围内继续合并，超出范围或一张都没下到才判失败。
- `mark_done` 支持写入 `state/error`，缺页 CBZ 不会在合并后被误标成完全完成。
- 任务中心失败列表纳入 `partial`，避免缺页本从所有列表消失。

### 测试
- 新增 `test_tolerates_one_permanently_broken_page_and_marks_partial`：第 2 页永久坏图、缺页上限 1，仍生成 3 页 CBZ 并标记缺页。
- 新增 `test_partial_retry_only_downloads_missing_page`：坏页修复后重试只下载第 2 页，另外 3 页复用，最终转为 `done`。
- 全量 **539 条通过**（约 47 秒）；`node --check web/app.js` 通过。

## 2.3.14（2026-12-13）—— 漫画单页空图重试、刷新阅读器页表

### 修复
- **单页“图片为空”不再立即判整本失败**：`download_image` 最多 4 次；空响应和 HTML/挑战页会识别并重试，无鉴权 query 的图片地址会追加缓存穿透参数，避免 CDN 负缓存继续返回空 body。
- **图片下载失败后刷新页表**：采集失败时重新读一次阅读器的 `mReader.initData`，用新的 `page_url` 再补下载缺失页；已下载的页按文件名复用，不重复下载。刷新后仍失败才判失败，工作目录保留，手动「重试」只补缺页。
- 图片请求显式带图片 `Accept`、站点 `Referer`、`Cache-Control: no-cache`，减少 CDN 以 200 返回空内容。

### 测试
- 新增 `test_refreshes_reader_pages_when_one_image_is_empty`：第 2 页首次空图，刷新页表后只补该页，最终 4 页 CBZ 正常落盘。
- 全量 **537 条通过**（约 47.8 秒）；`node --check web/app.js` 通过。

## 2.3.13（2026-12-13）—— 采集复用扫描详情、漫画自动采集只取本次新增

### 修复
- **写真采集重复打开详情**：扫描勾选「同步详情与标签」后，Xiuren/Danryoku 已经把完整图片 URL 写入 `photo_images`；采集时若记录完整且不是强制重采，直接复用库里的图片，不再打开第二次详情页。Wnacg 的轻量详情只有总页数、没有 page_url，采集仍要读阅读器，但会复用最近 512 本详情页解析缓存，不再重复打开详情页；缓存满或进程重启后回源。
- **漫画自动采集混入旧积压**：扫描后的自动入队以前调用 `start_collect(state="new", limit=N)`，会从全库 `new` 状态取头部，增量扫描可能把旧书重新塞回下载队列。现在 `ComicStore.upsert_listing(..., return_ids=True)` 返回本页新增 id，扫描累积 `new_ids`，自动采集只入本次新增的前 N 本；旧积压保持原状态。
- **写真/漫画自动入队上限 0 失效**：设置项写 0 时，`get_int(...) or 30` 会把它改成 30，写真侧 `if limit` 也把 0 当成「不截断」；现在 0 真正表示「扫描后不自动采集」，和设置页说明一致。
- **写真扫描无日志窗口**：新增 20 秒心跳线程，卡在列表页或详情页时日志仍会打印当前分类/页码、新增本数和标签进度；心跳只写日志，不伪造 `updated_at`，前端仍能按真实更新时间提示「上游可能较慢」。
- **详情队列停止收尾**：停止时先让消费者退出、再停心跳；异常路径也用 `try/finally` 保证心跳线程不会残留；队列哨兵在停止时不再继续阻塞发送。

### 测试
- 新增 `test_collect_reuses_images_from_scan_details`：扫描详情后采集只保留一次详情请求。
- 新增 `test_auto_collect_only_queues_books_from_this_scan`：旧 `new` 书不会被本次增量扫描的自动采集重新入队。
- 新增 `test_auto_collect_limit_zero_disables_queue`：漫画自动入队上限 0 真正关闭自动采集。
- 新增 `test_scan_auto_collect_limit_zero_disables_queue`：写真自动入队上限 0 不再把整批新增塞进队列。
- Cosplay 适配器测试覆盖扫描详情后采集复用详情缓存、只再读阅读器。
- 全量测试 **536 条通过**（约 47.6 秒）；`node --check web/app.js` 通过。

## 2.3.12（2026-12-13）—— 写真扫描改为「边翻页边抓详情」，不再扫完列表再跑第二遍

### 修复
- **详情阶段不再串行等待**：写真扫描勾选「同步详情与标签」时，每页新入库的套图会立刻进入详情队列，由 `photo_detail_workers` 个线程并行消费；后面的列表页继续翻，详情与列表重叠执行。以前必须等所有分类列表扫完，才切到 `phase=detail` 再逐本打开详情，用户看到的就是「扫一遍拿条目，再扫一遍拿标签」。
- **扫描进度仍是一个任务**：整体进度继续显示列表页 `done/total`，另外新增 `detail_done/detail_total/detail_failed`；前端写真扫描横幅会显示「标签 x/y」，详情失败计入 `failed`，不会把整轮扫描误报成 100% 完成。
- **有界队列 + 反压**：详情队列最多缓存 `photo_detail_workers * 8` 本，队列满时列表扫描会等待详情消费，不会像旧实现那样一次堆出上万个 future，也不会把内存顶爆。
- **停止/异常收尾**：停止扫描会同时通知详情消费者退出；正常结束会等队列里所有详情处理完再标记 `done`，避免扫描结束后详情线程还在改旧任务。
- **漫画模块不重扫列表**：漫画扫描本来就只读列表页，标签/页表只在采集或单本「同步详情」时打开详情页获取；列表接口没有标签字段，若要全量 8k+ 页 ×20 本都抓标签，会产生十几万详情请求（按 1.5 秒约 70 小时），因此没有把全量标签塞进漫画扫描。增量三页新增的标签在采集时自动补齐。

### 测试
- 新增 `test_scan_details_pipeline_consumes_queue_before_done`：5 页 ×20 本、100 条详情，验证队列与列表并行消费、扫描结束时 `detail_done=100`、无详情失败。
- 写真相关 66 条测试通过（`tests.test_photos`、`test_photos_multi`、`test_progress_contract`、`test_photo_sub_nfo_fix`）。

## 2.3.11（2026-12-13）—— 写真模块新增「绅士漫画 Cosplay」

### 新增
- **只取一个分类**：写真模块新增独立套图源 `wnacg_cos`，只读 `https://www.wnacg.com/albums-index-cate-3.html`（顶部「同人誌」下的第 7 个入口，Cosplay）。漫画模块仍只看三个漢化分类，两边列表、详情、任务队列、数据库和下载目录互不串。
- **列表不打开详情**：卡片直接取标题、封面、发布时间、页数；每页 20 本，分类共约 956 页。
- **采集走阅读器**：详情页只补标签与简介，再按「開始閱讀」进入 `photos-item-aid-*.html`，解析 `mReader.initData` 的 `page_url`；不使用详情页的下载按钮。页序按阅读器顺序写入写真图片表，最终合并为 `<写真根目录>/Cosplay/<标题> [wnacg_id].cbz`，不会写进漫画的 `/漫画`。
- **写真模块独立设置**：新增 `photo_wnacg_scan_interval`（默认 1.5 秒）和 `photo_wnacg_block_cooldown`（默认 60 秒），只作用于这个源，不复用漫画的扫描设置。

### 稳定性与性能
- 列表/详情请求全部走同一个 wnacg 主机限速队列；即使写真扫描页并发为 6，也按 1.5 秒/次排队发送，约 40 页/分钟，不会把并发变成请求风暴。
- 403/429 时全站冷却 60 秒并自适应把间隔加 0.4 秒（最高 3 秒），冷却结束从断点续扫；适配器不会在每次翻页时把自适应值重置回 1.5。
- 扫描时勾选「同步详情」只调用轻量 `fetch_summary`（只读详情页），不会为几万本打开阅读器；真正采集时才走完整详情 + 阅读器。写真扫描弹窗在同时选中 Cosplay 时默认不勾详情同步，避免一次扫描打开上万次详情页。
- 写真详情/标签同步兼容轻量详情：没有 `page_url` 时只更新总页数等元数据，不清空已有图片记录。

### 测试
- 新增 `tests/test_wnacg_cosplay.py`：分类入口、列表解析、轻量详情不读阅读器、完整详情取图、退避不被翻页重置、写真分类注册。
- 本地真实探测：Cosplay 分类第 1 页 20 本、总页数 956；单本详情 + 阅读器取到 47 张图；写真库两页扫描入库 40 本，分类为 `Cosplay`，轻量详情写回日期和总页数；另取 13 张的套图真实采集，CBZ 成功落盘到写真根目录的 `Cosplay/` 下。
- 全量 531 条测试通过。

## 2.3.10（2026-12-13）—— 修复漫画扫描“2 分钟没更新后消失”：限速器死循环 + 进度心跳 + 实测安全间隔

### 修复
- **扫描线程卡死**：`app/ratelimit.py` 的 `wait()` 在 403/429 冷却时，每次睡醒都会重新预约下一个发送时刻，`pause` 永远大于 0，单个扫描线程再也返回不了。NAS 上表现为某页之后 UI 一直“没更新”、Docker 也没有新日志，任务看起来“然后没了”。现在只预约一次，睡到预约时刻直接放行；冷却中的线程不预约，冷却结束后重新排队。
- **UI 误报“上游可能较慢”**：扫描任务此前只改 `done/current`，没有写 `updated_at`，前端超过 45 秒就显示“X 分钟没更新”。现在开始、每页进度、分类切换、自动入队、异常、终止都会写 `updated_at`，有进展时显示“更新于 N 秒前”。
- **静默等待过长**：网络层读超时不再叠加重试，列表请求超时降为 20 秒；页级重试仍由 `ComicManager` 负责，403/429 仍会打 WARNING 并进入全站冷却。
- **旧库配置自动迁移**：设置页保存时会提交整页字段，旧默认 0.65 秒/6 并发很可能已经写进数据库；启动时把恰好等于旧默认的值一次性改为 1.5 秒/3 并发，用户自定义的其它值保留，迁移只做一次。
- **可观测性**：扫描启动打印模式/分类/计划页数；每个分类开始和结束、每 20 页进度、终止结果都打日志；新增 20 秒心跳线程，卡在单页时日志仍会显示“任务仍在运行”，不再完全没有输出。

### 调整
- **默认扫描间隔改为 1.5 秒/页**：本地真实扫描三类各 200 页（共 600 页）实测，0.65 秒在第 56 页首次 429，自适应到 1.05 秒后第 143 页再次 429；自适应到 1.45 秒后，从第 143 页到第 600 页未再触发 429。1.5 秒约 40 页/分钟，首次全量 8500+ 页约 3.5 小时。
- 扫描并发保持 3；被 403/429 后仍会自动加 0.4 秒/页，最高 3 秒/页，冷却默认 60 秒。

### 测试
- 新增 `test_wait_returns_after_reserved_slot_instead_of_looping`，防止限速器再次出现“每睡一次又预约下一次”的死循环。
- 新增 `test_old_defaults_migrate_once_and_respect_later_user_value`，覆盖旧库 0.65/6 自动升级且只迁移一次。
- 本地真实站点 600 页扫描：完成 600/600，新增 12000 本，失败 0 页，用时 15 分 12 秒；仅第 56、143 页两次 429，均冷却后自动续扫。
- 全量 526 条测试通过（`python -m unittest discover -s tests -t .`，本机约 45 秒）。

## 2.3.9（2026-12-13）—— 漫画扫描防风控：全局限速 + 403/429 冷却 + 自适应降速

### 修复
- **扫描全局限速**：同一 `www.wnacg.com` 的所有列表页共享一个发送队列，默认 0.65 秒/页（约 92 页/分钟），扫描并发默认从 6 降到 3。首次全量 8500+ 页约 1.5 小时，之后全量完成只扫前三页，几秒结束。
- **403/429 全局冷却**：不再让 urllib3 对 429 盲重试；`WnacgScraper.get_text` 收到 403/429 后，同一 host 的所有扫描线程和分类一起冷却 60 秒，冷却结束后重新排队。已经睡在旧预约点上的线程也会重新检查冷却状态，不会在冷却期间继续发请求。
- **自适应降速**：每次被拦后，本次扫描的列表间隔自动加 0.4 秒（最高 2 秒/页）；恢复后继续从断点扫。日志会打印 `wnacg 请求被限流：HTTP 403 ...`，不再是“没日志、像卡死”。
- **可调设置**：设置页「漫画 → 采集」新增「扫描最小间隔（秒）」（默认 0.65）和「403/429 冷却（秒）」（默认 60）；站点仍频繁拦截时把间隔调到 1.0-2.0，不要同时把并发调高。
- **断点保留**：连续重试仍失败时任务以 `partial` 结束并保留 `next_page`，下次扫描从失败页继续，不会从头重扫。

### 测试
- 新增 5 个测试：403 冷却期间 `delay=0` 也必须等待、冷却中途生效时旧预约点不能提前放行、列表页使用 `scan_interval` 作为最小间隔、403 会触发全站 penalty 并自动降速、Cloudflare 200 挑战页会被识别而不是误判成全量完成。
- 全量 524 条测试通过（`python -m unittest discover -s tests -t .`，本机约 66 秒）。

## 2.3.8（2026-12-13）—— 漫画下载目录修正：最终目录不再拼成 /漫画/漫画

### 修复
- **最终下载目录**：新增设置 `comic_root` 与环境变量 `HUANGGUO_COMIC_ROOT`。填 `/漫画` 时 CBZ 直接写到 `/漫画/分类/标题 [站点ID].cbz`，不再叠加 `comic_subdir`；设置页新增「漫画最终下载目录（推荐直接填 /漫画）」，保存后即时失效路径缓存。
- **`/漫画` 挂载自动识别**：最终目录留空时，只要容器内存在 `/漫画` 目录（常见做法是把漫画单独挂载出来），漫画就优先写 `/漫画`，不会跟着全局 `download_root` 误写进 `/downloads/漫画`。
- **根目录与子目录去重**：旧配置里 `download_root` 本身已以「漫画」结尾时，不再重复拼成 `/漫画/漫画`，升级后路径不变。

### 测试
- `tests/test_comics.py` 新增 4 个测试：最终目录覆盖子目录、根目录与子目录去重、`/漫画` 挂载自动识别、无挂载时回退到根目录+子目录。
- 全量 518 条测试通过（`python -m unittest discover -s tests -t .`，本机约 118 秒）。

## 2.3.7（2026-12-13）—— 新增漫画采集（Wnacg / 漢化）

### 新增
- **漫画分区**：顶部导航新增「漫画」入口，采集 `wnacg.com` 顶部三个漢化分类：同人誌・漢化、單行本・漢化、雜誌&短篇・漢化。漫画有独立的 `comic_categories` / `comic_books` 表、扫描队列、采集队列、CBZ 合并队列与工作目录，和短剧、写真互不共享状态。
- **独立下载位置**：漫画使用 `group=comic` 的 `download_root` + `comic_subdir`（默认「漫画」），输出为「根目录 / 漫画 / 分类 / 标题 [站点ID].cbz」；设置页可单独修改，保存后立即失效路径缓存。
- **快速列表扫描**：列表页一次拿标题、封面、更新时间、页数/话数，列表阶段不打开详情页；分类页断点续扫，首次未全量时按 `next_page` 扫到总页数，全量完成后 `auto` 模式只扫前三页拿新增，手动支持 `auto / full / incremental`。
- **详情与阅读器分离**：真正采集时才打开详情页取作者、标签、简介与章节；图片清单来自阅读器 `/photos-item-aid-<aid>.html` 的 `mReader.initData.page_url`，不使用详情页的下载按钮。合集按话顺序合并成一本 CBZ。
- **CBZ**：图片按阅读器顺序写入；按文件头嗅探 webp/avif 并转 JPEG，JPEG/PNG 直通，可选限边长压缩；支持每本/每页转码并发与磁盘最低保留值。`ComicInfo.xml` 同时写入作者、简介、标签和来源页地址，方便 Komga 等阅读器识别。
- **漫画 UI**：新增漫画库、未打包/已打包筛选、分类筛选、扫描弹窗、详情弹窗、CBZ 下载、批量采集、收藏、独立漫画任务中心与漫画设置页（存储/采集/CBZ/运行状态）。

### 修复
- 漫画分类刷新后缓存未失效，导致首次扫描读到空分类。
- 扫描计划使用不可变 tuple，首次拿到尾页后无法扩展，首次全量只扫第一页。
- 强制重采时队列里的同一本可能排两遍；正在采集的本不允许强制重采，避免同一工作目录被并发清空。
- 停止采集后 `_collecting` 残留导致页面一直显示队列中、无法重开；worker 退出瞬间追加队列可能悬空，现在退出前补一次 handoff。
- CBZ 合并任务开始时未把 `merge_job` 置为 running；合并目录扫描会误把 `.part` 当图片。
- 图片下载按插入顺序等待会卡第一张；改为 `as_completed`，并按章并发取页表。
- 漫画分类/详情/页数/状态/封面/CBZ 更新后的缓存失效补齐；漫画封面 URL 的 `https:t4...` / `////t4...` 脏地址统一修复。
- 漫画分区磁盘保护接入 `min_free_gb`，低于保留值不再启动下载。
- 漫画下载目录修正：新增最终目录 `comic_root` / `HUANGGUO_COMIC_ROOT`，填 `/漫画` 时直接写 `/漫画/分类`，不再拼成 `/漫画/漫画`；未配置时若容器内存在 `/漫画` 挂载会自动优先使用，不会误写进全局 `/downloads`。设置页新增“最终下载目录”，保存后即时生效。
- 漫画列表扫描遇到 403/429 会按 8/16 秒退避做页级重试；仍失败时写 `WARNING` 日志，任务横幅显示最近错误，并明确提示「扫描中断、断点已保留」，不再显示成「扫描完成」让用户以为卡死。
- 手动扫描弹窗的「扫描后自动采集」默认关闭，避免只扫一眼就误入队几十本；定时任务仍按设置的上限自动采集。
- 停止采集后待采项的错误字段清空，不再把「已停止」显示成红色失败。
- 扫描结果区分「全量完成」和「还有分类需续扫」，被 `max_pages` 截断时不会误报全量完成。

### 测试
- 新增 `tests/test_comics.py` 15 个测试：分类/列表 upsert、断点续扫、`max_pages` 截断后续扫、页级重试、首次全量→前三页增量、阅读器尾逗号解析、采集生成隔离 CBZ（含作者/标签元数据）、最终目录优先级、`/漫画` 自动识别、根目录与子目录去重、API 装饰/收藏、定时任务 `auto + auto_collect`。
- 全量 519 条测试通过（本机约 47 秒）。

## 2.3.6（2026-12-12）—— 字幕队列支持停止 + 全项目审查修复（第二批）

### 新增
- **字幕队列「停止 / 启动」**：字幕页右上新增「停止队列」按钮；停止会**持久化**（`sub_queue_enabled=0`），进程重启后不再自动拉起字幕队列，需要手动点「启动队列」。新增接口 `POST /api/subtitles/stop`、`POST /api/subtitles/start`；状态里会显示「队列已停止」。原来的「暂停/继续」仍保留（进程内临时暂停）。

### 修复（第二批，配合 2.3.5 的修复一起发布）
- 定时任务：同刻到期的多个任务以前只启动第一个、其余顺延到次日（天天轮不到）；现在同一 tick 继续处理后面的，资源被占用时改为 10 分钟后重试。
- 写真扫描/采集：扫描入库改为「事务内不拿 manager 锁」，消除与采集侧锁序反转导致的偶发 30s 卡顿/采集失败。
- 字幕：`partial/failed` 的集用「加入队列」再入队时，不再被「`.zh.srt` 已存在→done」捷径误标完成，会自动重做补翻。
- 字幕：配置类失败（本地引擎未安装/模型加载失败）统一落 `skipped`，配好/装好后可自动恢复；队列空闲时会释放本地 whisper 模型内存。
- 翻译：LibreTranslate / LLM 备用源按设置的目标语言翻译（不再写死中文）。
- HLS 代理：上游 302 后用「最终 URL」改写相对分片地址，避免拼错。
- 定时任务：删除任务时同步清理调度器跟踪，`active_schedule_id` 不再指向幽灵任务。
- 维护任务：「重采」同一剧去重，避免并发重复抓取/写文件。
- NFO：目录冲突判定缓存的失效竞态（过期结果被写回、60s 内误判同目录）已修。
- 播放代理：不再用 `except Exception` 把所有异常吞成 502，真实错误可定位。

### 说明
- 本版包含 2.3.5 的全部修复 + 上述第二批修复；全量 500 条测试通过。
- 唯一未改的两处需较大改动、风险较高，建议后续单独处理：写真「停止采集」会顺带打断正在合并的 CBZ；柚子站点分片 401 时全局重引导游客会话可能影响其它并发下载。

## 2.3.5（2026-12-12）—— 构建：base 冻结，以后不再重下 170MB

### 构建
- **base 镜像冻结**：`base-py312-ffmpeg-1` 不再自动重建；`base.yml` 改为仅手动触发，并**拒绝覆盖已存在的标签**（避免同一 tag 内容漂移，让所有客户端被迫重下整层）。
- **应用层新增「额外依赖层」**：`requirements-extra.txt` 里新增/升级的 Python 包在应用镜像里安装（很小，通常 0~几 MB），**不触发 base 重建**。以后修 bug、加功能、升级单个依赖、回滚，NAS 都只下「应用层 + 小依赖层」几 MB。
- 示例：`pypdf>=4.0` 已从 base 挪到 `requirements-extra.txt`（在应用层安装，需要时可用，且不触发 base 重建）。
- `requirements.txt` 标注为「冻结的 base 依赖」，不要直接改；运行期依赖一律写 `requirements-extra.txt`。
- `docker.yml` 测试步骤同步安装 `requirements-extra.txt` 中的依赖。
- NAS 升级：`docker compose pull && docker compose up -d`（compose 只保留 `image:`，不要 `build:`）。

### 修复（全项目审查）
- 写真合并：停止/退出时 `merge_active` 未归还，套图被「已在合并中」永久挡住（只能重启）；过期/停机分支现在都会清理。
- 写真分类：`/photos/nav/refresh` 会把之前扫描记录的 `total_pages/total_sets` 覆盖成 0；现在只在导航确实带统计时更新。
- 写真扫描：详情同步失败以前只打日志、整轮仍显示 100%；现在计入 `failed` 并写 errors。
- 写真合并：旧成品改为「写库成功后再删」，避免库指向已删文件。
- 写真改名：兜底 `[id]` 文件名也查重，避免 POSIX 下 `rename` 覆盖别人的成品。
- 写真列表：xiuren 卡片封面优先懒加载真实地址、跳过 `data:` 占位图。
- NFO/海报：`cover_path` 为空时 `Path("")` 等于当前目录，导致站点封面兜底失效；已修正。
- 安全：`folder_template` 拒绝 Windows 盘符 / UNC 绝对路径；`_inside` 跨盘返回 False（原返回 True，路径穿越防护失效）。
- 下载：停机时等转码/重型闸门不响应 `stop_event`，可能残留新 ffmpeg；现在立刻退出。回退直连时残留空分片目录也清理。
- 下载：加密 HLS 分片用 Content-Type 挡掉 HTTP 200 的 HTML/JSON 错误页，避免坏分片被断点缓存永久复用。
- 写真：danryoku 图片下载改为流式并在超 40MB 中止（原来整包读进内存后才判断）。
- 字幕：中文轨识别支持 `zh-CN` / `zh-Hans` / `zh-TW` 等语言码。
- 翻译：空译文（纯符号）不再被当成「已存在」而误删原英文。
- 扫描：`pages` 传负数不再导致「零扫描却报 done」。
- NFO/art 重建：全部失败时终态改为 `error`。
- 前端：写真「收藏」筛选恒空、全选漏演员筛选、activity 轮询 `dynamicEvery` 不生效、写真任务中心 `null.total` 报错、目录选择器新建/检测漏传 group，均已修。
- 安全：敏感设置加密迁移成功后删除明文备份文件。

### 说明
- 本版含构建分层调整 + 全项目审查修复；运行时代码行为除上述 bug 修复外无变化；全量 500 条测试通过（`python -m unittest discover -s tests -t .`）。
- 2.3.4 因删 pypdf 触发的那次 base 重建是一次性的；之后不会再发生。

## 2.3.4（2026-12-12）—— 移除 PDF 相关功能（旧 PDF 已全部转成 CBZ）

### 移除
- **「PDF 转 CBZ」转换功能**：删除 `app/convert_photo_cbz.py`、`/api/photos/cbz/convert`、`/api/photos/cbz/status`、前端「PDF 转 CBZ」按钮与轮询，以及 `tests/test_photos_cbz.py` 里的转换用例。
- **「PDF 叠图/错位修复」功能**：删除 `app/repair_photo_pdf.py`、`/api/photos/pdf-repair`、`/api/photos/pdf-repair/status`、前端「修复 PDF 叠图/错位」按钮与轮询，以及 `tests/test_repair_photo_pdf.py`。
- **旧「CBZ 重编码」模式 + `app/photos_pdf.py`**：删除 `photo_cbz_raw` 设置与 `make_pdf` / `render_pages` / `write_pdf`。CBZ 现在只有「原图直通 + 按需压缩 / 兜底转码」一条路径，不再有「按 A4 版心重排再压」（画质有损、最慢）那条旧线。
- 清理纯 PDF 设置项 `photo_pdf_quality`、`photo_pdf_dpi`；`photo_pdf_workers` 保留，现表示「单本 CBZ 内并行缩放/转码页数」。

### 修复
- **写真列表扫描的 future 爆炸**：分类内页并发时会把「剩余全部页」一次性 submit 进线程池（大分类几千页会瞬间堆上万个 future）。现在按 `workers*4` 分批提交，内存与调度压力受控。
- **升级瞬间保存设置会 400**：2.3.4 删掉的 `photo_cbz_raw` / `photo_pdf_quality` / `photo_pdf_dpi` 若被老浏览器缓存的 app.js 一并提交，会因「未知设置键」导致整次保存失败。现在服务端直接忽略这几个已移除的键。

### 性能
- **采集图片批量落库**：每张图下载完以前要两次提交（图片路径 + `downloaded_images` 计数）。现在按「每 16 张或 0.5 秒」批量写一次（`PhotoStore.set_images_done_bulk`），断点续采的复用图片也批量写，封面/合并逻辑不变。
- **标签同步增量**：新增设置 `photo_tag_resync_days`（默认 7，0=每次全量）——最近 N 天已同步、已有标签且已知图片数的套图在「同步标签」时直接跳过，避免刚扫描同步完又把十几万本重抓一遍；跳过的本数会写进任务日志。

### 说明
- 已生成的 CBZ 与下载逻辑不受影响；数据库里 `pdf_path` / `pdf_size` / `pdf_url` 等字段名沿用（实际指向 `.cbz`），无需迁移。
- 老库里残留的 `photo_pdf_quality` / `photo_pdf_dpi` / `photo_cbz_raw` 配置行会被忽略，不影响运行。
- **构建：base 冻结，以后不再重下 170MB**：`base-py312-ffmpeg-1` 已冻结，`base.yml` 改为「仅手动触发 + 拒绝覆盖已有标签」；新增/升级依赖统一写 `requirements-extra.txt`，在应用镜像里装一小层。以后发版（修 bug、升级单个 Python 包、回滚）只下「应用层 + 小依赖层」几 MB。2.3.4 因删 pypdf 触发的那次 base 重建属于一次性。
- 全量 499 条测试通过。

## 2.3.3（2026-12-12）—— 下载并发真正生效 + 写真扫描/标签并发提速

### 修复
- **下载并发「设了 10 只跑两三路」根因**：下载 worker 池是全进程共享的，但设置页按分区保存（`{group}/concurrency`），而进程启动时 `configured_workers` 只读全局值。于是「在某个分区页把并发设成 10」只写了分区键，重启后又退回全局默认值（用户看到的就是设 10 只跑 2~3）。现在：
  - 保存设置时，`concurrency` / `site_concurrency` 始终写入全局作用域（`api_routers/settings.update_settings`）；
  - `Settings` 启动/reload 时把历史上按分区存的这两个键合并成一份全局值（取各分区最大值），并把分区行统一成同一值（`_migrate_pool_keys`），避免某个分区的旧值盖住全局值 / 保存该分区时把池子缩回去。
- 设置页并发提示由「重启后生效」改为「保存后自动生效」（后端本就支持运行时动态调整 worker 数量）。

### 性能
- **写真列表扫描并发**：`_scan_category` 以前逐页串行、每页之间还 `sleep(0.12)`；现在先取第 1 页拿到总页数，其余页用线程池并发抓取（新增设置 `photo_scan_workers`，默认 6），单页失败只跳过该页，不再连累整分类。
- **写真详情/标签同步并发**：`_sync_details_for_ids` 与 `_tag_worker` 以前逐本串行打开详情页（标签同步还每本 `sleep(0.08)`）；现在按 `photo_detail_workers`（默认 8）分批并发、随时可停，十几万本不再需要一两天。
- **写真“同步标签”不再一次只做 200 本**：前端改为按当前筛选同步全部，后台批次并发推进，可随时点停止。
- 写真适配器 `XiurenPhotoScraper.get_text` 改用线程局部 `requests.Session`，并发抓取不再共享同一会话。
- **「采集当前筛选全部」大库卡死**：`start_collect` 以前对每个 id 调用 `get_set`（连带查图片表）并逐条提交、且全程持锁；十几万本会卡很久并堵住状态轮询。现在改为一次批量取状态 + 每 500 本一条 `UPDATE ... state='queued'`（`PhotoStore.states_for_ids` / `mark_queued`）。

### 性能（采集与 CBZ 合并提速，画质不变）
- **采集不再逐张整图解码**：`download_image` 以前对每张图 `image.load()` 做完整性校验，6000×4000 大图约 0.2~0.4s/张、一本上百张就是几十秒纯 CPU。现在只解析文件头确认是有效图片（仍能拒掉 HTML/404 页面），原图字节原样落盘，**画质零影响**；真正的解码留到需要压缩/转码时再做。
- **采集并发默认上调**：`photo_workers` 默认 2→4、`photo_set_concurrency` 默认 1→2（默认总并发 4→8 路图片下载），设置页仍可随时调高/调低。
- **CBZ 合并按页并行缩放**：`write_cbz_from_files(..., max_workers=)` 让需要缩放/转码的页多线程并行处理（Pillow 在 C 层可真正并行，页序通过分批+按序写入保持不变），纯直通页仍流式拷贝不占内存。`photo_pdf_workers` 默认 2→4（1-8），一本 127 页从「单核逐页缩」变成「4 核并行缩」，约快 2~4 倍，`photo_cbz_quality` / 长边等画质参数完全不变。
- **CBZ 编码参数微调**：关闭 JPEG 的 `optimize/progressive`（只影响编码耗时与一点点体积，不影响画质），编码更快。
- **大包跳过全量 CRC 复读**：写完后 `testzip()` 会把整个 CBZ 再读一遍做 CRC，几百 MB 直通包很拖 IO；现在 >64MB 的包只校验页数，小包仍做全量 CRC。
- **详情/图片记录批事务**：`replace_images` 以前每张图一条 INSERT 各自提交，现在详情字段+整批图片一个事务写完，减少几百次提交。
- **旧 PDF→CBZ 转换流式化**：以前先把一个 PDF 的所有页字节一次性读进内存再打包，大 PDF × 多并发很容易把内存吃满，而且一次性把上万个任务全 submit 进线程池。现在新增 `write_cbz_stream()`，一页一页写进 zip（峰值内存只有一页），任务也分批提交（`app/convert_photo_cbz.py`）。

### 修复（写真 CBZ 专项）
- **同名套图并发合并写坏文件**：`_merge_one` 的临时文件名以前用 `os.getpid()`，同进程两个合并线程会写到同一个临时文件、互相截断；且 `_pdf_target` 只判断 `exists()`，两本同名套图并发时都会选中同一个 `.cbz`。现在临时名带 `set_id`，目标路径用 `_merge_targets` 占位，冲突的第二本自动加 `[id]` 后缀。
- **单页兜底转码失败会连累整本**：`write_cbz_from_files` 以前 `transcode` 抛异常会让整本 CBZ 失败（CHANGELOG 承诺的「某页解码失败不整本失败」此前只覆盖 shrink）。现在转码失败按原图打包并记 warning，其余页照常。
- **超过 999 页页序错乱**：页文件名固定 `:03d`，`1000.jpg` 会按字典序排到 `999.jpg` 前面。新增 `photos_cbz.page_name()`，按总页数补零（最少 3 位），直通/重编码/PDF→CBZ 三处统一使用。
- PDF→CBZ 的页数校验失败错误信息此前先删文件再统计（永远显示 0），已修正为先取实际页数再删。

### 测试
- 全量 514 条测试通过（新增：分区并发启动合并、分区页保存并发写全局、CBZ 转码失败降级、超过 999 页补零、同名套图目标占位、CBZ 并行缩放页序一致）。


## 2.3.2（2026-12-12）—— 写真 CBZ 直通打包 + 按需压缩：127 页 746MB → 17MB

### 新增
- **CBZ 直通打包**：`app/photos_cbz.py` 新增 `write_cbz_from_files()`，用 `ZIP_STORED` 把下载到的原图流式拷进 zip（`zf.write`），不再逐页解码重编码。实测 127 页 6000×4000 相机原图从「逐页 A4 重排」降到 2.3 秒完成，画质无损。
- **按需压缩**：`write_cbz_from_files(..., shrink=...)` 支持逐页回调 `shrink(path, ext, data) -> (ext, bytes) | None`，返回 `None` 表示原样打包。`app/photos.py` 新增 `_cbz_page_shrink()`：体积不足 400KB 或长边未超阈值的页直接跳过（二次编码只会更大更糊）；超阈值页按长宽比缩到 `photo_cbz_max_side`，JPEG 走 q85 / optimize / progressive / subsampling=0，解码前先用 `image.draft()` 降采样省一半耗时。
- **兜底转码**：webp / avif / heic 这类阅读器（极空间、群晖相册）不认的页单独转 JPEG，JPEG / PNG 不碰。压缩后字节数反而变大、或某页解码失败时，回退原图打包并记 warning，不整本失败。
- 新增设置项 `photo_cbz_raw`（直通 / 重编码，默认直通）、`photo_cbz_transcode`（兜底转码，默认开）、`photo_cbz_shrink`（按需压缩，默认开）、`photo_cbz_max_side`（压缩长边上限，默认 1800，0=不压缩）、`photo_cbz_quality`（默认 85）。

### 调整
- 写真设置页 CBZ 卡片重做：新增「打包方式 / 兜底转码 / 按需压缩 / 压缩长边上限 / 压缩质量」五项，去掉已不再生效的「图片质量 / 取样 DPI」（重编码模式下改由 `photo_pdf_quality` / `photo_pdf_dpi` 控制）。
- `photo_pdf_workers` 默认值 1 → 2，仅重编码模式与兜底转码时生效。

### 实测
- 127 页 6000×4000、5.88MB/页原图：纯直通 746.2MB / 2.31s；按需压缩 1800 + q85 → 17.0MB / 22.8s，单页 1200×1800 约 138KB（旧的 A4/q70 重编码同样 127 页也要 77MB，且更糊）。
- 127 页 2000×3000、883KB/页高码率图：压缩后约 147KB/页，合计约 18MB。
- `image.draft()` 降采样：426ms/页 → 208ms/页（同一本条数下 54s → 26s），体积不变。

### 升级提示
- 老库无需迁移，新设置项缺省即按上表默认值生效；默认行为由「全部重编码」变为「原图直通 + 超阈值页按需压缩」，体积与画质均优于旧方案。
- 若想回到旧的重编码行为：设置页把「打包方式」改为「重编码」。
- 全量 508 条测试通过。

## 2.3.1（2026-12-12）—— 重型算力闸门修复：默认排队等待 / 取消可退出 / 计数防膨胀

### 修复
- **`app/heavy.py` 默认行为错误（本次报错根因）**：`acquire_heavy(timeout=None)` 把 None 转成 `timeout=-1`，而 `threading.Semaphore.acquire(timeout=-1)` 是「不等待、立即失败」，于是默认调用（写真 PDF 渲染）在名额被转码或语音识别占满时立刻抛「等待重型算力闸门超时，未执行本次重计算」，闸门实际退化成「满了就报错」。现在 None 走阻塞 `acquire()`，真正排队等待，超时文案只在使用方显式传 `timeout` 时出现。
- **排队期间可取消**：`acquire_heavy()` 新增 `cancel` 参数，等待时每秒轮询一次；转码与语音识别排队中遇到任务停止 / 换代 / 服务停止会立刻放弃排队，不再「点了停止却卡到前一个重型任务结束」（与转码专有闸门 `_acquire_transcode_gate` 的行为对齐）。
- **调用点漏检返回值**：`downloader` 转码与 `subtitles` 语音识别此前忽略 `acquire_heavy()` 的返回值，一旦没拿到名额仍标记为「已持有」，退出时多还一个名额、把闸门计数顶高（限额永久失效）。现在两处都接返回值，没拿到就不跑；转码路径还会先归还转码专有闸门再抛 `CanceledError`。
- **计数防膨胀**：信号量改为 `BoundedSemaphore`，多还一次抛出的 `ValueError` 由 `release_heavy()` 记 warning 后忽略，不再无限抬升名额上限。
- **排队可观测**：排队超过 10 秒记一条 info 日志（含等待时长），排查「任务卡着不动」时能区分「在等闸门」与「死锁」。

### 测试
- 新增 `tests/test_heavy.py` 7 条用例：默认阻塞等待、超时返回 False、取消即时唤醒、误还名额不膨胀、`heavy_slot` 异常与超时路径正确归还。全量 495 条通过。

## 2.3.0（2026-12-11）—— 性能与安全卫生：并发收敛、读路径放行、敏感设置加密、HLS 密钥持久化

本版是 2.2.1 之上的「高收益低风险」优化：只改配置默认值、读路径与安全开关，
不改变任何接口契约；默认值全部向后兼容，不做显式配置时行为与 2.2.1 一致。

### 性能（A/B/C）
- **新增极轻量探针 `/api/health/live`**：纯内存返回，Docker healthcheck 改打该端点，
  周期 60s、`start_period` 40s，不再每 30 秒触发磁盘探测与聚合查询。
- **默认并发收敛**：下载 / 封面 / 任务等默认并发下调，调用点兜底值同步收敛；
  新增 `cpus: "3.0"`、`mem_limit: 3g` 与 `OMP/MKL/OPENBLAS/NUMEXPR_NUM_THREADS=2`，
  避免容器内数值库线程按核数开满抢核。
- **统计与快照**：`STATS_REFRESH_MIN_SECONDS=30.0` 限制重算频率；统计结果改 JSON
  快照落盘且启动首读，空载不再周期性全表重算；任务快照 5s 且双层内容去重。
- **读路径并发**：`app/db.py` 引入线程局部只读连接（`mode=ro` + `query_only=1`），
  纯读查询不再和写共用一把锁；事务内、PRAGMA/临时表等场景自动回退主连接，语义不变。
  同时修复「关库时后台统计线程仍在查询」在 Windows 上触发的访问违例。
- **重活限流**：新增 `app/heavy.py` 全局信号量（上限 2），转码、ASR、写真 PDF 渲染
  统一排队，避免同时跑三件重活把整机拖死。
- **下载/抓取**：FFmpeg 线程数固定、失败指数退避与熔断、进程组回收；HLS 分片
  Range 切片上限降到 16MB；GZip `compresslevel=4`；调度 tick 放到 60s 并先查开关。
- **长事务拆分**：字幕任务入队改每 50 条小批提交，长事务不再长时间占写锁。

### 安全卫生（D）
- **HLS 签名密钥持久化**：密钥首次生成后写入数据目录 `hls.key`（原子写入、权限
  600），重启不再换密钥，此前下发的播放地址不会集体 403。
- **敏感设置加密（默认关闭）**：设置 `HUANGGUO_SECRET_KEY` 后，Cookie / 各类 API Key /
  代理口令以 AES-256-GCM 落库（`enc:v1:` 前缀）。启动时**先备份数据库**
  （`huangguo.db.bak-secrets-<时间戳>`）再幂等迁移历史明文记录，写入前做解密自校验，
  失败整体回滚并继续以明文运行；未设置密钥时完全不改数据，只提示一次。
  密钥优先级：`HUANGGUO_SECRET_KEY` > `HUANGGUO_SECRET`（旧变量兼容）。
- **可选 API Token**：设置 `HUANGGUO_API_TOKEN` 后，`/api` 的写操作（POST/PUT/PATCH/DELETE）
  要求 `Authorization: Bearer <token>` 或 `X-API-Token`；网页端同源请求放行，
  读接口与 HLS 播放不受影响。默认留空 = 不鉴权，与升级前一致。
- **运行时文件不再入库**：`data/`（含 `data/tmp` 调试脚本、`hls.key`、数据库备份）
  由 `.gitignore` 统一忽略，`.dockerignore` 也不打进镜像。

### 升级注意事项
- 升级前建议备份 `data/huangguo.db`。
- 需要加密敏感设置：设置 `HUANGGUO_SECRET_KEY` 后重启，首次启动会自动备份并迁移；
  **密钥一旦更换，旧密文无法解密**，需到设置页重新填写 Cookie / API Key。
- 需要网关级鉴权：设置 `HUANGGUO_API_TOKEN`，并让外部脚本带上 Bearer Token；
  内置网页端不受影响。

## 2.2.1（2026-12-11）—— 审计 P0/P1 修复：DB 写隔离、队列隔离、进度契约

- **DB 跨线程事务泄漏**：单连接下 `transaction()` 期间其他线程的写入会并进同一事务，
  回滚时静默丢失。新增写者门闩 `_write_lock`，事务整段持锁，读仍可执行；扫描、任务、字幕
  写入不再互相回滚。
- **下载队列隔离**：HLS 分片阶段的取消/暂停/停机现在真正生效；磁盘满只影响当前分区 worker，
  不再拖死共享 worker 池；下载并发调整即时生效。
- **进度契约**：写真标签/扫描、封面补全、补图、标题翻译不再把「已处理」写成 `done`；
  失败与 canceled 单独列出，不再出现「100% 完成但失败」。
- **大文件下载绕过 GZip**：`/api/photos/{id}/pdf`（PDF/CBZ）与 `/api/stream` 直接透传，
  避免 11MB 写真题被 level=9 压缩打满 CPU、Content-Length/Range 失真。
- **测试数据隔离**：`tests/__init__.py` 在导入 `app.*` 前把数据/下载目录指向临时目录，
  测试不再污染真实 `jobs` 表与 `data/logs/app.log`。
- **启动/生命周期**：任务恢复移出 `PhotoManager.__init__`，改由 lifespan 执行；导入、
  OpenAPI 导出、工具脚本不会误把正在运行的任务标成中断。
- **健康检查缓存写探针 2 分钟**，Docker 每 30 秒探活不再反复写磁盘。
- **路由拆分收尾**：补齐 `app/api_routers/` 的 20 个域文件，`api.py` 保留装配与共享辅助；
  OpenAPI 120 路径 / 135 操作无重复，前端 API 调用逐条比对。
- 测试：`python -m unittest discover -s tests -t . -q` → **488 条通过**。
- 升级前请备份 `data/huangguo.db`。

## 2.2.0（2026-12-11）—— 后端分层：路由按域拆分

本轮发布把 2.0.2 之后积压的三段一起发出去：2.0.3（进度止血）、2.1.0（轮询收口 +
任务状态落库）、2.2.0（路由拆分）。从 2.0.2 直接升级会一次拿到全部修复。


- **路由按域拆分（全部完成，20 个域）**：新增 `app/api_routers/`，写真 21 个路由 +
  三个修复任务子系统、字幕 12、任务/下载队列 9 + `/history`、剧集 15、设置/文件浏览 7、
  博主订阅/欧美影视 9、定时任务 6，以及系统聚合、重复项、更新、订阅、标签、扫描、
  封面、NFO、Artwork、本地译名同步、缺图、标题翻译、播放各域，整段搬出 `api.py`
  （2971 → 194 行，-93%）；`ok/fail` 抽到 `app/api_common.py`。
  路径、参数、返回结构、错误文案、线程名全部不变；子路由用运行时访问器取
  `api.photos` / `api.subtitles` / `api.downloads` / `api.scan` 等全局对象，
  测试里的 `mock.patch.object` 继续有效。477 条测试全绿（新增路由清单与 GZip 策略契约），全部 GET 路由做 500 扫描。
- **修复拆分过程中漏掉的 `/api/covers/backfill`**：2.2.0 开发中拆字幕时被连带删除，
  已补回 `api_routers/covers.py` 并加进冒烟清单；未发布版本，无线上影响。
- **大文件下载不再走 gzip**：新增 `SelectiveGZipMiddleware`，`/api/photos/{id}/pdf`
  （PDF/CBZ）与 `/api/stream`（HLS 分片）直接透传。此前 11 MB 的写真 PDF 会被
  level=9 压缩，NAS 上单次下载就能打满一个核，且 `Content-Length`/Range 失真。
- **测试不再污染真实数据**：`tests/__init__.py` 在任何 `app.*` 导入前把
  `HUANGGUO_DATA_DIR` / `HUANGGUO_DOWNLOAD_ROOT` 指到临时目录；测试统一用
  `python -m unittest discover -s tests -t .`。此前跑测试会改真实 `jobs` 表、
  写 `data/logs/app.log`。
- **启动恢复移出构造器**：`PhotoManager.__init__` 不再 `mark_interrupted()` /
  恢复队列，改由 lifespan `start_restored()` 执行。否则任何 import（测试、
  OpenAPI 导出、工具脚本）都会把正在运行的任务标成中断，甚至在第二个进程里
  启动上次的写真队列。
- **任务中心过滤 idle 占位**：`jobs` 表里「还没跑过」的 4 条空任务不再出现在
  「最近任务」，正常退出后不会挤掉真正的历史。
- **健康检查写探测缓存 2 分钟**：Docker 每 30 秒打 `/api/health` 不再反复写
  `.write_probe`，避免 NAS 硬盘无法休眠；失败不缓存，恢复后立即变绿。
- **调小下载并发延迟生效**：有下载进行中时记下目标并发，新增 `dl-concurrency`
  监视线程在队列空闲后自动重启 worker 池，不必等下次保存设置或重启。
- **OpenAPI 校验**：`app.openapi()` 120 条路径 / 135 个操作、无 method+path 重复；
  前端 `api()` 调用逐条比对 openapi，动态段之外无缺失。
- **版本号单源继续生效**：`app/config.py:VERSION = "2.2.0"`，首页 `?v=` 与侧栏
  版本由 `/` 动态注入；两个 compose 标签同步到 2.2.0。
- 升级前备份 `data/huangguo.db`；本版不新增迁移（`jobs` 表在 2.1.0 已建）。
- 镜像只叠应用层：`Dockerfile` 仍 `FROM base-py312-ffmpeg-1`，依赖隔离不变。

## 2.1.0（2026-12-10）—— 轮询收口 + 任务持久化（审计阶段 1 + 阶段 2 前半）

阶段 0 解决的是「条画错了」，本版解决「谁在刷新、刷新多快、重启后还剩什么」。
审计里明确要求分两步走、不要一次改完，所以这一版只做前端轮询收口与后端任务注册表，
后端分层（api/db/photos 拆分）留到 2.2.0，见文末。

- **P1-6 全站只有一套轮询调度器**：`web/app.js` 里新增 `pollSubscribe/pollStop`，
  一个 500ms ticker 统一管理。同名 key 去重、同一订阅在途不重发、全站最多 3 个在途、
  页面隐藏统一 15 秒、切回前台立刻补一帧、连续失败 3 次退避 30 秒并只提示一次。
  写真页原先 activity 2s + photo 1.2s + queue 1.2s 三路请求，现在同一时刻最多一路。
- **P1-4 五个「启动 + 轮询」合成 `runJob()`**：NFO 重建、本地同步、补图、集封面、
  Artwork 刷新不再各写一份 `setInterval` + 清理逻辑；写真修复/PDF 修复/CBZ 转换、
  任务中心、字幕实时、全局活动流全部改成订阅式，字段改名只改一处。
- **P1-3 去掉轮询硬上限**：`watchJob` 原来最多 180 次（≈3.6 分钟）就静默 return，
  NAS 上重采大库必撞；`watchTranslateJob` 的 300 次同理。现在不设上限，连续 3 次
  失败才提示「进度连接已断开」并给「立即重试」按钮（toast 支持操作按钮），后台恢复后
  自动回到正常间隔，UI 不会永久停在「进行中」。
- **P1-1 下载队列整体进度与 ETA**：`DownloadManager.summary()` 在原来那条聚合 SQL 里
  顺带算出 `speed / remaining_bytes / eta_seconds`（下载中按 progress 反推剩余字节，
  排队任务按已完成任务平均体积估），下载页磁贴下面新增一条整体进度：「整体 12/30 集 ·
  剩余 18 集 · 当前 12.4 MB/s · 预计还要 23 分钟」。
- **P1-2 百分比不再制造 100% 假象**：`pct()` 从 `Math.round` 改 `Math.floor`；队列单条
  任务下载中封顶 99%，100% 只属于终态。
- **P1-5 统一单位与「多久没更新」**：写真横幅/任务行补 `更新于 12 秒前`，超过 45 秒
  没动直接写「5 分钟前没更新，上游可能较慢」，不再让用户猜是卡死还是慢。
- **P2 读屏与小屏**：统一进度条输出 `role=progressbar` + `aria-valuenow`（未知总量时
  `aria-busy`）；移动端不再隐藏 `.task-bar`，小屏也能看到任务进度。
- **阶段 2：任务状态落库（`app/job_registry.py` + `jobs` 表）**：写真扫描/采集/合并/标签
  每 2 秒把统一 `Progress` 快照写进 `jobs` 表（按签名去重、running 节流 1 秒、终态必写）；
  封面补全、补图、标题翻译、短剧扫描由 `runtime.publish_task_snapshots()` 统一上报。
  进程重启时 `mark_interrupted()` 把上次没跑完的任务标成 `error` 并写入「进程重启前未完成，
  已中断」，任务中心因此能看到「上次中断：写真扫描 312/840 页」，而不是任务凭空消失。
- **`GET /api/jobs` 升级为统一任务接口**：返回旧 `jobs`（维护任务，兼容前端 `/jobs/{id}`）
  + `tasks`（注册表快照，含 `progress` 契约）；`/api/task-center` 新增 `recent`，任务中心
  顶部多一块「最近任务」，写真 4 个任务与扫描/封面/补图/翻译共用同一份展示。
- **启动/停机更干净**：写真注册表线程懒启动（没有任务就不占线程），停机时
  `photos.shutdown()` / `stop_task_publisher()` 会把最后一次快照写进库再退出。
- 新增 `tests/test_job_registry.py`（6 条：写读、去重、节流、终态必写、重启标中断、
  注册表落库与恢复）与 `tests/test_jobs_api.py`（2 条 API 契约：`/api/jobs.tasks`
  字段集合、`/api/task-center.recent` 与写真状态优先级）。全量 **471 条通过**。
- 升级前备份 `data/huangguo.db`；本版只新增 `jobs` 表与索引，不改旧表结构。
- 镜像需重新构建：`docker compose up -d --build`（两个 compose 标签已改到 2.1.0）。

**本版没做的（审计阶段 2 后半 / 阶段 3，单独迭代）**：`photos.py` 拆 5 个 service、
`api.py` 拆 routers、`db.py` 拆 repositories、前端 7034 行改原生 ES modules。
审计第 7 节明确「不要先拆 db.py」「不要一次重写前端」，所以这里保留单文件，
但进度与轮询已经各只有一套实现，拆分时只需要搬代码，不用再改行为。

## 2.0.3（2026-12-10）—— 进度体系止血版（审计阶段 0）

按 `docs/architecture-audit-2026-12.md` 的 P0 清单逐条修，后端新增统一进度契约
`app/domain/progress.py`，前端只按这一份契约渲染。

- **P0-1 扫描进度两阶段**：`phase=list` 时整体进度是「已翻页 / 已知总页数」，当前分类走
  `page/pages`（子进度）；总页数未知（有分类从没扫过）时 `total=null`，前端画
  indeterminate 条纹并显示「已扫 N 页 · 分类 3/8」，不再长时间停在 0/8。`phase=detail`
  时是「已同步详情 / 本次新增」，不会在 100% 上假死。
- **P0-2 采集 current 实时更新**：每本进队/每张图完成都刷新「套图 #123 标题」与
  `i/n 张`；并行采集时 `sets` 里每本都有自己的 `done/total`。
- **P0-3 标签/采集/合并终态计数**：`done` 只计成功，`failed` 单独计；有失败落 `partial`，
  全失败落 `error`，停止落 `canceled`。终态显示「成功 970 · 失败 30」，条不会停在 97%
  然后消失。
- **P0-4 任务中心状态映射**：`photos.photo_progress_summary()` 按 扫描 > 采集 > 合并 >
  标签 取第一个在跑的任务；写真页与任务中心共用同一份映射，测试覆盖。任务中心补上
  之前漏掉的「合并」行。
- **P0-5 维护任务进度**：`recollect_drama(progress=...)` 按 详情 20 → 45 → 海报 60 →
  分集 70/90 → NFO 95 → 100 上报，任务中心显示阶段文案与进度条。
- **P0-6 字幕 ASR 不再画假进度**：`stage=asr` 时 `total_cues=0`（未知），前端画
  indeterminate 并显示「已识别 N 句 · 音频进度 62%」。
- **P0-7 终态保留**：写真横幅在终态保留 10 分钟（成功绿/部分黄/失败红），可手动收起；
  刷新页面后从 `/api/photos/status` 恢复最近一次终态。
- **P0-8 合并双层进度**：当前这本的页数写 `sub_done/sub_total`，队列级 `done/total`
  不再被覆盖，显示「第 3/10 本 · 当前 12/40 页」。
- **版本号单源**：`/` 返回 index.html 时把 `__VERSION__` 替换为 `config.py:VERSION`，
  静态资源 `?v=` 与侧栏版本不再手工维护（2.0.2 曾因漏改导致浏览器吃旧缓存）。
- 新增 `tests/test_progress_contract.py`（14 条）：契约规则、扫描两阶段、采集 current、
  合并子进度、标签 partial、任务中心映射。
- 升级前照例备份 `data/huangguo.db`；本版只新增只读字段，没有数据库迁移。
- 镜像需重新构建：`docker compose up -d --build`（两个 compose 标签已改到 2.0.3）。

## 2.0.2（2026-12-10）—— 构建修复版，功能与 2.0.1 相同

- **2.0.1 构建失败根因**：`test_download_state_fix` 的 3 条用例（D04 两套、D06 一套）要先用 ffmpeg 合成测试视频，GitHub runner 没有 ffmpeg，直接 `FileNotFoundError: 'ffmpeg'`。2.0.1 的 test 任务因此失败，docker 阶段被跳过，2.0.0/2.0.1 镜像都没发出来。现在 test 任务先 `apt-get install ffmpeg`（45a345a），并把这 3 条用例改成缺 ffmpeg 时 skip，本地没装 ffmpeg 也能跑完其余用例。
- **NFO 路径断言改为跨平台**：两条 G02 用例用 `str(root) + "/"` 判断目录没跑出根目录，Windows 下分隔符是 `\`，本地必失败。改用 `folder == root or root in folder.parents`。
- **前端版本号补升**：`web/index.html` 的静态资源 `?v=` 和侧栏版本一直停在 1.15.31，浏览器缓存不会刷新、界面显示旧版本；本次统一到 2.0.2。
- **compose 标签修正**：两个 compose 文件的镜像标签写的是 `2.0.0`，但 2.0.0 从未发布成功（Docker Hub 404）；改为 `2.0.2`。
- **依赖隔离保留**：`requirements.txt` 与 `Dockerfile.base` 无改动，继续用 `base-py312-ffmpeg-1`，本次只叠 1MB 左右应用层；`Dockerfile` 仍是 `FROM base`。

## 2.0.1（2026-12-10）—— CI 段错误修复版，无功能改动

- 修复 CI 段错误：SubtitleManager.stop() 现在等待 worker 线程退出，Database.close() 加锁，避免测试收尾关闭正在查询的 sqlite3 连接导致退出码 139。docker.yml #89 因此失败，Docker 步骤被跳过。
- 修复 test_hls_fmp4：新版 ffmpeg 下 init/分片文件名改用裸文件名，不再拼错绝对路径（#90 退出码 1 的原因）。
- docker.yml 测试步骤加 PYTHONFAULTHANDLER=1，以后再崩溃日志里能看到 Python 栈。
- 本地验证：全量测试连续 2 遍 449 通过、0 失败。
- 2.0.0 的升级注意事项不变，升级前请备份数据库 data/huangguo.db。

## 2.0.0（2026-12-10）—— P1/P2/P3 逻辑错误逐条修复

基于 1.15.31 的静态审计（57 项：P0 1 项、P1 20 项、P2 29 项、P3 7 项），本次修复 P1、P2、P3
全部 56 项，外加 P0 H01 的最小止血。核心思路：先修状态机与完成判定，再谈模块拆分和 UI。

> **升级前请备份数据库**（`data/huangguo.db`）。所有迁移向后兼容，订阅、下载记录、写真状态、
> 分集状态在迁移测试中均未丢失；但 A01/G01 涉及身份与路径，见下文“不兼容点”。

### 不兼容点（请先读）

- **A01：`dramas.site_id` 全局唯一 → `(source, site_id)` 复合唯一。** 跨来源同 ID 的条目
  不再合并成一条。迁移时精确重复 `(source, site_id)` 的行会被改名保留（`site_id__dup<id>`），
  绝不删行；跨来源同 ID 原样保留。适配器手工前缀（`yeguo_`、`yz_drama_`）原样保留。
- **G01：同名同年条目不再共用落盘路径。** 无冲突时路径与 1.15.31 完全一致，旧文件不移动、
  不删除、不重命名；冲突时后下载的条目自动落到 `标题 (年份) [site_id]` 目录。检测依据是
  NFO 的 `<uniqueid>`：2.0.0 之前落盘的目录若无带 uniqueid 的 NFO，无法确认归属，不会判冲突；
  已发生过覆盖的旧文件无法恢复，只能重新下载缺失的一方。
- **H01（P0 最小止血）：默认只绑本机。** 服务默认监听 `127.0.0.1`，两个 compose 文件的端口
  默认绑 `${HUANGGUO_BIND_HOST:-127.0.0.1}:8765:8765`。局域网使用请显式设置
  `HUANGGUO_BIND_HOST=0.0.0.0` 或 `ALLOW_LAN=1`。`GET /api/settings` 与字幕配置接口不再
  返回 Cookie、各 API Key 等敏感值，只返回是否已配置；前端设置页需用“已配置”标记代替回显原值。
- **H03：`PUT /api/settings` 变严格。** 未知键、非法类型/范围现在返回 400（以前静默丢弃/照收）；
  敏感键空串表示“保持原值”，想清空须显式传 `"__CLEAR__"`。
- **D07：新增任务状态 `waiting_disk`**（磁盘空间不足时暂存，按原序恢复）；**E04：新增字幕状态
  `partial`**（部分句子翻译失败）；**D04：无音轨降级**的完成任务在 `summary()` 里新增
  `degraded` 计数，错误字段保留“无音轨降级”提示。
- **B04：自动入队不再复活暂停/取消/失败的分集**（订阅扫描、批量“下载新集”）。失败只能由用户
  明确重试（`retry_failed` / `resume_task`）或 `force` 强制重下恢复；文件对账（I04）打回的
  “本地文件不存在”任务除外，可重新入队。用户显式点的“下载全部/选集下载”仍保留重下能力。
- **H02：设置不再跨分区“借值”。** 当前分区与全局都为空（或被清空）时就是空；后台任务需显式传
  分区才能读到分区配置。整数/浮点设置传空串表示清空，不再报“应为整数”。
- **A05：同名去重键改为 `(title_key, 年份)`**，同名不同年不再判重复；主版本按已下载 > 已订阅 >
  总集数选，切换主版本时订阅迁移到新主版本（分集/下载记录不迁移，集号跨版本未必对应）。

### 逐条修复清单

**A 数据身份与入库**：A01 site_id 按来源唯一；A02 集数可收缩、幽灵分集只删从未下载过的；
A03 空值不覆盖已有元数据；A04 主模块保持首次入库值、来源不再被改写；A05 同名去重按年份分区、
订阅随主版本迁移；A06 事务内部 commit 不再打穿外层事务，新增整页原子入口 `upsert_cards_page()`。

**B 扫描与订阅**：B01 失败页不标记全量、失败页持久化、下次改全量补扫；B02 最终状态分
done/partial/error，分页失败不丢弃整模块，非 ScrapeError 不中断后续模块；B03 订阅自动下载
解耦为待处理队列，与详情成败、`details` 开关无关；B04 见上；B05 订阅批量下载分页取全部，
单部“立即下载”先补分集；B06 批量下载汇总失败数，批量扫描复用 ScanManager 任务记录/进度/取消；
B07 详情去重只看 `detail_scraped_at`；B08 取消后详情线程不再等整批跑完。

**C 定时任务**：C01 到期任务逐个处理，启动失败推进下次执行并继续后面任务；C02 扫描与写真
按各自资源判断忙闲，互不阻塞；C03 `run_now` 不重算 `next_run_at`、不覆盖正在跟踪的任务；
C04 按运行记录/run_id 跟踪定时完成，手动扫描不回写定时记录；C05 过期执行记“已错过”并补跑，
备份失败记入状态并暴露给任务中心；C06 写真状态汇总包含 merge，失败本数/分类全失败不得判 done。

**D 下载队列**：D01 每次入队分配进程内代次，旧 worker 收尾只写本代；D02 停机中断落回 `queued`
重启自动续下；D03 paused 可取消，暂停与取消集合分离；D04 无音轨兜底成功仍记 done 但保留
“无音轨降级”提示与 degraded 计数；D05 ffprobe 失败记“未校验”，站点时长不再作失败判据；
D06 临时文件/分片缓存按任务+代次隔离；D07 磁盘守卫读不到不放行，空间不足进 `waiting_disk`
按原序恢复；D08 取任务按 priority 排序，置顶运行中生效，等槽位时暂停不注册下载。

**E 字幕**：E01 force 真正重做（不跳过已有 `.zh.srt`）；E02 取消在写文件前/后、标记 done 前
三处检查，取消后不写文件、不翻回 done；E03 不再删除其它语言字幕；E04 内嵌中文字幕直接抽取，
部分失败判 partial/failed 可重试，下载完成自动入队不再先以“大模型未配置”整集跳过；E05
配置类失败只落 skipped 不再暂停整个队列，配好后自动恢复，批量重试不重跑无人声 skipped。

**F 写真**：F01 正在采集的套图不重复入队，工作目录按套图隔离；F02 可用图 <50% 判 failed、
50%–60% 判 partial，done 要求 ≥60%；F03 合并成功后才删旧成品（先写临时 CBZ 校验页数再原子
替换）；F04 停止可中断在跑任务，停止后重新入队不清除 stopping 标志；F05 自动采集只用本次
扫描新增；F06 分类全失败判 error，空图片列表不替换已有记录；F07 采集失败保留进度、只补缺失图片。

**G 文件落盘与 NFO**：G01 见上；G02 模板与 `{site_id}` 路径清洗，落盘必须在下载根内；
G03 新增 `nfo.find_orphans()` 报告孤儿文件（只报告、不删除），译名以外变化的触发入口待
api/scan 侧接线；G04 改名时目标已存在绝不删旧名文件，按 NFO uniqueid 确认归属；G05 NFO
状态区分完结/连载，强制重建尊重 `write_fanart` 开关。

**H API、设置与播放代理**：H01 见上；H02 见上；H03 设置校验、未知键拒绝、原子保存、
调用方默认值优先、环境变量下载根不再静默覆盖；H04 按 ID 清理拒绝删除进行中任务，
states 为空/全非法时拒绝，遵守分区过滤；H05 HLS 代理改写嵌套播放列表、支持适配器画质与
MP4 直链、Range 回 Content-Range、重定向白名单校验；H06 并发/同站上限取全局值（不再取
跨分区最大值），设置保存后动态调整 worker（调大立即补、调小空闲时生效）。

**I 生命周期与任务中心**：I01 字幕队列与写真恢复移到 lifespan 统一启动，停机收尾后台线程；
I02 维护任务持久化到 `maint_jobs` 表，运行中永不淘汰；I03 任务列表/计数/统计默认包含
重复/排除条目的任务（`include_hidden` 参数可恢复旧口径）；I04 文件对账
`reconcile_episode_files()`：库里已下载、磁盘上已没有的分集打回 pending，可重新入队；
I05 概览 TTL 60 秒且过期就地重算，统计 TTL 2 秒，写后失效缓存；I06 分区显式传递
（`group_scope` / `run_with_group` / `require_group`），后台线程不再靠 contextvar 隐式决定。

### 集成修复（合并时补做）

- B05/B06 的 api 接线：`/subscriptions/download` → `scan.download_subscriptions()`；
  批量下载 → `scan.download_batch()`；批量扫描 → `scan.start_batch_detail()`；
  单部订阅“立即下载” → `scan.download_subscription_now()`；任务中心暴露备份状态。
- A01 接线：扫描详情同步时把 `source` 传给 `apply_detail`；`db.need_detail()` 同步为只看
  `detail_scraped_at`；字幕状态计数新增 `partial` 键。
- B04+I04 联动：文件对账打回的任务，`enqueue_new` 予以放行（其它 failed 仍不复活）。
- H06 收尾：`DownloadManager.configured_workers` / `site_limit` 改为取全局值。

### 未完成 / 已知局限

- **D01 代次仍是进程内内存实现**：领取检查与条件 UPDATE 之间仍有微秒级 TOCTOU；根治需
  `tasks` 表加 `generation` 列并用 `WHERE id=? AND state='queued' AND generation=?` 领取，
  本次未做（需另一次数据库迁移）。
- **D04 未引入新终态**：无音轨兜底成功仍记 `done`（记 `failed` 会致重试反复降级），以
  `error` 字段与 `degraded` 计数标识。
- **I01 残留**：`CoverBackfillManager` / `ImageRepairManager` / `TitleTranslateManager`
  无 stop 接口，停机时只能尽力等待，超时后随进程退出（守护线程）。
- **G03 触发入口**：标题/年份/模板变化（非译名触发）时自动调用 `sync_local`，需 api/scan
  侧接线；目前只提供 `find_orphans()` 报告。
- **H06 启动瞬间**：`apply_download_concurrency` 在设置保存后按分区动态调整；启动期仍按
  全局值取值。
- **G01 检测局限**：2.0.0 之前落盘的目录若无带 uniqueid 的 NFO，无法确认归属，不会判冲突。
- **A04**：站点把剧目换模块时主模块不会自动跟进（保守行为），如需支持“站点重新分类”需另定
  证据规则或手动入口。
- **A06 页原子性**：`upsert_cards_page(atomic=True)` 已提供，但 scan 页内逐条吞异常时单条
  失败不会触发整页回滚；想让页内失败回滚该页，需 scan 改用该入口或让页级异常向上传播。

### 测试

- 全量测试：见 PR 描述。基线 1.15.31 为 299 通过、10 失败；2.0.0 新增回归测试 100+ 项。
- 迁移测试：用 1.15.31 旧库副本验证，剧集/分集/任务/订阅行数与状态迁移前后一致。
- 本机无 Docker：镜像构建由 CI（`.github/workflows/docker.yml`）在 push 后验证。

## 1.15.31 Docker 镜像拆分 base，发版只下几 MB

（以下为旧版记录，见 README.md。）
