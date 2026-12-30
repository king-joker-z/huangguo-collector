"""全局路径与默认配置。"""
from __future__ import annotations

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
WEB_DIR = ROOT_DIR / "web"
VERSION = "2.3.23"
DATA_DIR = Path(os.environ.get("HUANGGUO_DATA_DIR") or (ROOT_DIR / "data")).expanduser()
COVERS_DIR = DATA_DIR / "covers"
EPISODE_COVERS_DIR = COVERS_DIR / "episodes"
AVATARS_DIR = DATA_DIR / "avatars"
TMP_DIR = DATA_DIR / "tmp"
LOG_DIR = DATA_DIR / "logs"

for _d in (DATA_DIR, COVERS_DIR, EPISODE_COVERS_DIR, AVATARS_DIR, TMP_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "huangguo.db"

SITE_BASE = "https://huangguoai.com"
YEGUO_BASE = "https://yeguodj.com"
YOUZI_BASE = "https://youzidj.com"
# 欧美影视分区使用可配置的博主页站点（Pornhub 风格：#getAvatar 头像 +
# ul/li 视频卡 + viewkey 详情页 + mediaDefinitions 下载链接）。
# 真实地址在设置页填写（film/ph_base），默认为空表示「未配置」。
PH_DEFAULT_BASE = ""
XH_DEFAULT_BASE = "https://xhamster.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SOURCES = {
    "huangguo": {"label": "黄果", "base": SITE_BASE},
    "yeguo": {"label": "野果", "base": YEGUO_BASE},
    "youzi": {"label": "柚子", "base": YOUZI_BASE},
    "ph": {"label": "欧美站", "base": PH_DEFAULT_BASE},
    "xh": {"label": "xHamster", "base": XH_DEFAULT_BASE},
    "xiuren": {"label": "秀人网", "base": "https://www.xiurenai.com"},
}

# 写真采集的站点：写真分区不走进剧集的 provider 表，适配器与标签单独登记。
PHOTO_SOURCES = {
    "xiuren": {"label": "秀人网", "base": "https://www.xiurenai.com"},
    "danryoku": {"label": "Danryoku", "base": "https://danryoku.com"},
    # 绅士漫画的 Cosplay 分区：列表/详情/阅读器沿用 wnacg 适配器，但落盘走写真模块。
    "wnacg_cos": {"label": "绅士漫画", "base": "https://www.wnacg.com"},
}

# 一级模块分区：导航首页按 group 分成不同入口，互不影响。
# 新增站点时只需要给 MODULES 加一项并指定 group，前端导航会自动出现。
MODULE_GROUPS = {
    "duanju": {
        "label": "短剧",
        "icon": "▶",
        "desc": "AI 短剧 / 漫剧 / 原创",
    },
    "film": {
        "label": "欧美影视",
        "icon": "▷",
        "desc": "博主 / 创作者影片，按演员订阅采集",
    },
    "photo": {
        "label": "写真采集",
        "icon": "◫",
        "desc": "写真套图采集，合并为 PDF 后清理原图",
    },
    "comic": {
        "label": "漫画采集",
        "icon": "▤",
        "desc": "绅士漫画三个汉化入口，按列表增量扫描，合并为 CBZ",
    },
}

GROUP_ORDER = ("duanju", "film", "photo", "comic")

# 同名去重（跨站点合并）只作用于这个分区：短剧各模块同名剧保留集数最多的版本。
# 欧美影视（film）等其它分区不参与去重，同名影片各自独立展示。
DEDUP_GROUP = "duanju"

MODULES = {
    "original": {
        "label": "原创",
        "icon": "◆",
        "base": "/original/",
        "desc": "黄果原创",
        "source": "huangguo",
        "group": "duanju",
        "media_type": "tv",  # tv | movie
    },
    "duanju": {
        "label": "短剧",
        "icon": "▶",
        "base": "/ai-duanju/",
        "desc": "AI 短剧",
        "source": "huangguo",
        "group": "duanju",
        "media_type": "tv",  # tv | movie
    },
    "manju": {
        "label": "漫剧",
        "icon": "✦",
        "base": "/ai-manju/",
        "desc": "AI 漫剧",
        "source": "huangguo",
        "group": "duanju",
        "media_type": "tv",  # tv | movie
    },
    "yeguo": {
        "label": "野果短剧",
        "icon": "🍑",
        "base": "/explore/drama/",
        "desc": "野果短剧",
        "source": "yeguo",
        "group": "duanju",
        "media_type": "tv",  # tv | movie
    },
    "yz_drama": {
        "label": "柚子短剧",
        "icon": "🍊",
        "base": "/dramas/",
        "desc": "柚子 AI 短剧（按季合并集号）",
        "source": "youzi",
        "group": "duanju",
        "media_type": "tv",
    },
    "yz_swap": {
        "label": "柚子换脸",
        "icon": "🎭",
        "base": "/ai-face-swap/",
        "desc": "柚子 AI 换脸单集",
        "source": "youzi",
        "group": "duanju",
        "media_type": "tv",
    },
    "yz_adult": {
        "label": "柚子成人",
        "icon": "🔞",
        "base": "/ai-adult/",
        "desc": "柚子 AI 成人视频单集",
        "source": "youzi",
        "group": "duanju",
        "media_type": "tv",
    },
    "ph_creator": {
        "label": "博主影片",
        "icon": "▷",
        "base": "/",
        "desc": "按演员订阅采集博主的所有影片",
        "source": "ph",
        "group": "film",
        "media_type": "movie",  # 每部影片独立成电影目录
    },
    "xh_creator": {
        "label": "xHamster 博主",
        "icon": "◈",
        "base": "/",
        "desc": "xHamster 创作者主页影片（演员订阅）",
        "source": "xh",
        "group": "film",
        "media_type": "movie",
    },
    "xr": {
        "label": "写真套图",
        "icon": "◫",
        "base": "/",
        "desc": "秀人网写真套图：分类筛选、批量采集、PDF 合并",
        "source": "xiuren",
        "group": "photo",
        "media_type": "photo",
    },
    "wnacg": {
        "label": "绅士漫画",
        "icon": "▤",
        "base": "/",
        "desc": "绅士漫画三个汉化入口：列表扫描、详情标签、CBZ 合并",
        "source": "wnacg",
        "group": "comic",
        "media_type": "comic",
    },
}


def module_group(module: str) -> str:
    return str(MODULES.get(module, {}).get("group") or "duanju")


def modules_in_group(group: str) -> list[str]:
    if not group:
        return list(MODULES.keys())
    return [key for key, meta in MODULES.items() if meta.get("group") == group]


def module_media_type(module: str) -> str:
    """模块的媒体类型：tv（剧集）/ movie（电影）/ comic（漫画）。"""
    value = str(MODULES.get(module, {}).get("media_type") or "tv").strip().lower()
    if value == "comic":
        return "comic"
    return "movie" if value == "movie" else "tv"


# 欧美影视的「演员订阅」来源 → 对应扫描模块
CREATOR_SOURCES = ("ph", "xh")
CREATOR_MODULE_BY_SOURCE = {"ph": "ph_creator", "xh": "xh_creator"}


def creator_module_for_source(source: str) -> str:
    return CREATOR_MODULE_BY_SOURCE.get(str(source or "ph").strip().lower(), "ph_creator")


DEFAULT_DOWNLOAD_ROOT = os.environ.get("HUANGGUO_DOWNLOAD_ROOT") or str(
    ROOT_DIR / "huangguo-downloads"
)

DEFAULT_SETTINGS = {
    "download_root": DEFAULT_DOWNLOAD_ROOT,
    "quality": "hevc",            # hevc | h264 | 720p
    # ---- 默认并发统一收敛（批次 A4）----
    # 弱算力 NAS 上「下载 2 × 单站不限 × 转码线程自动」很容易把 4 核打满，
    # 表现为 load 远超核数、单任务反而变慢。默认值统一下调，需要更快时
    # 用户可在设置页自行调高（校验上限保持不变）。
    "concurrency": "1",           # 同时下载集数
    "min_free_gb": "3",           # 下载盘剩余低于该值时停止入队
    "site_concurrency": "0",      # 同站额外上限；0=不额外限制，实际由总并发控制
    "site_concurrency_migrated": "0",  # 旧版默认同站=1 的一次性迁移标记
    "max_speed_mbps": "0",        # 单任务限速（Mbps），0 表示不限
    "scan_workers": "2",          # 扫描详情并发
    "incremental_pages": "1",     # 定时任务增量扫描的页数（已全量过的模块）
    "request_delay": "0.15",      # 每次请求间隔(秒)
    "proxy": "",                  # http://127.0.0.1:7890 可选
    "cookie": "",                 # 可选，浏览器 Cookie
    "write_nfo": "1",
    "write_fanart": "1",
    "auto_tag_done": "1",
    "folder_template": "{module}/{title} ({year})",
    "hls_proxy": "1",
    "translate_titles": "0",      # 英文标题自动翻译开关
    "translate_sync_local": "1",  # 译名变化后同步本地目录/文件名与 NFO
    "translate_target": "zh-CN",  # 目标语言
    # Google 被墙/被封时的备用翻译源（任配其一即可）
    "translate_libre_url": "",    # LibreTranslate 地址，如 http://192.168.1.2:5000
    "translate_libre_key": "",    # LibreTranslate API Key（可选）
    "translate_llm_base": "",     # OpenAI 兼容接口地址，如 https://api.deepseek.com/v1
    "translate_llm_key": "",      # OpenAI 兼容接口 Key
    "translate_llm_model": "",    # 模型名，如 deepseek-chat
    "translate_mymemory": "1",    # 无需 key 的 MyMemory 兜底（配额很小）
    "ph_base": "",                # 欧美影视站点根地址，如 https://www.pornhub.com
    "xh_base": XH_DEFAULT_BASE,  # xHamster 站点根地址（默认 https://xhamster.com）
    "ph_max_pages": "0",          # 每个博主单次采集的翻页上限，0 = 全部
    "ph_min_duration": "1",       # 欧美影视自动下载最短时长（分钟），0 = 不过滤
    # ---- 漫画：独立下载根（分区级 download_root）+ 独立子目录与并发 ----
    # comic_root 是「最终目录」：设了就直接 /分类/标题.cbz，不再拼 comic_subdir。
    # 留空时，容器里若存在 /漫画 挂载会自动使用 /漫画；否则沿用下面的根目录+子目录。
    "comic_root": "",
    "comic_subdir": "漫画",
    "comic_scan_workers": "3",    # 列表页并发；默认 3，配合扫描间隔避免 Cloudflare 限流
    "comic_scan_interval": "1.5",   # 实测 0.65 第 56 页、1.05 第 143 页触发 429；1.45 连续 450+ 页稳定，默认取 1.5
    "comic_block_cooldown": "60",   # 403/429 后同一 host 的全局冷却（秒）
    "comic_chapter_workers": "3", # 详情页章节图片清单并发
    "comic_page_workers": "4",    # 单本漫画图片下载并发
    "comic_missing_page_tolerance": "1",  # 源站单页坏图时允许缺页打包的绝对页数下限；0=严格
    "comic_missing_page_ratio": "1",      # 另按总页数放宽的百分比（1=1%）；仅 tolerance>0 时生效
    "comic_book_concurrency": "2",# 同时采集的漫画本数
    "comic_pdf_workers": "2",     # CBZ 内页转码/缩放并发
    "comic_batch_limit": "30",
    "comic_auto_collect_limit": "30",
    "comic_keep_images": "0",
    "comic_cbz_transcode": "1",
    "comic_cbz_shrink": "0",
    "comic_cbz_max_side": "1800",
    "comic_cbz_quality": "88",
    # ---- 字幕：抽内嵌字幕 / 语音识别 → 大模型译成中文，只留 <视频>.zh.srt ----
    "sub_auto": "1",              # 新下载完成自动加入字幕队列
    "sub_queue_enabled": "1",     # 0=字幕队列已停止，重启后也不自动启动
    "sub_workers": "1",           # 同时翻译的批次数
    "sub_trans_engine": "google",  # google=谷歌免费接口优先（大模型兜底）/ llm=只用大模型
    "sub_trans_review": "suspect",  # off=不审校 / suspect=可疑行交大模型审 / all=全部审
    "sub_trans_workers": "2",     # 谷歌接口并发（每行一个请求）
    "sub_batch_lines": "30",      # 每次请求最多几句
    "sub_batch_chars": "1800",    # 每次请求的最大字符数
    "sub_llm_base": "",           # 留空则复用 translate_llm_*
    "sub_llm_key": "",
    "sub_llm_model": "",
    "sub_glossary": "",           # 术语表，一行一个：原名=译名
    "sub_asr_base": "",           # 没有内嵌字幕时的语音识别接口（OpenAI 兼容）
    "sub_asr_key": "",
    "sub_asr_model": "whisper-1",
    "sub_asr_lang": "",           # 留空自动识别，可填 zh / en
    "sub_asr_engine": "auto",     # auto（装了本地就本地）/ local / openai / deepseek
    "sub_asr_local_model": "small",   # 本地 faster-whisper 模型：tiny/base/small/medium/large-v3
    "sub_asr_threads": "0",       # 每个识别实例的 CPU 线程数，0=自动
    "sub_asr_workers": "1",       # 同时跑几路子幕任务（本地识别很吃 CPU，默认 1）
    "sub_asr_hf_mirror": "https://hf-mirror.com",  # 本地模型下载源
    # ---- 写真采集：套图下载后合并 PDF，成功后删除工作目录里的原图 ----
    "photo_subdir": "写真",
    "photo_workers": "4",          # 每本套图同时下载几张图
    "photo_set_concurrency": "2",  # 同时采集几本套图（总并发=本值×photo_workers）
    "photo_scan_workers": "6",     # 写真列表扫描并发：同时翻几页（分类内页级并发）
    # 绅士漫画 Cosplay 只有一条分类入口，但站点按请求频率限流：所有页请求
    # 共享 1.5 秒间隔后，6 个页级 worker 也只是排队，不会把发送速率打高。
    "photo_wnacg_scan_interval": "1.5",   # Wnacg Cosplay 列表/详情最小发送间隔（秒）
    "photo_wnacg_block_cooldown": "60",   # Wnacg 403/429 全站冷却（秒）
    "photo_detail_workers": "8",   # 写真详情/标签同步并发：同时打开几本详情页
    "photo_merge_concurrency": "1",  # 同时合并几本套图；合并吃 CPU，默认 1
    "photo_max_pages": "0",        # 每个分类单次扫描页数上限，0=全部
    "photo_keep_images": "0",      # 1=打包 CBZ 后保留原图（排障用）
    "photo_pdf_workers": "4",      # 单本 CBZ 内并行缩放/转码页数，1-8；越高越快但更吃 CPU
    "photo_cbz_transcode": "1",    # 1=webp/avif/heic 这类阅读器不认的页兜底转 JPEG
    "photo_cbz_shrink": "1",       # 1=直通时长边超阈值的页压缩；0=永远原图
    "photo_cbz_max_side": "1800",  # 压缩阈值：长边超过它才重编码
    "photo_cbz_quality": "85",     # 上述压缩用的 JPEG 质量
    "photo_cover_width": "600",    # 列表封面最大宽度
    "photo_batch_limit": "30",     # 未勾选具体套图时，单次批量采集上限
    "photo_auto_collect_limit": "50",  # 扫描后自动入队的上限，避免一次排几千本
    "photo_tag_resync_days": "7",   # 标签同步跳过最近 N 天已同步的套图；0=每次全量刷新
    "photo_scan_exclude": "",       # 定时/全量扫描排除的分类 key，逗号分隔
    "photo_hide_categories": "",     # 写真分类树/列表不展示的分类 key，逗号分隔；不影响文件
}


def ensure_dirs() -> None:
    for d in (DATA_DIR, COVERS_DIR, EPISODE_COVERS_DIR, AVATARS_DIR, TMP_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}







