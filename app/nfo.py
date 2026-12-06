"""Emby / Jellyfin / Kodi 电视剧刮削所需的目录、NFO 与海报。"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image, ImageFilter

from .config import (
    COVERS_DIR,
    EPISODE_COVERS_DIR,
    MODULE_GROUPS,
    MODULES,
    SOURCES,
    module_group,
    module_media_type,
)
from .settings import Settings

logger = logging.getLogger(__name__)

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(name: str, max_len: int = 90) -> str:
    text = _INVALID.sub(" ", name or "")
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = "未命名"
    if text.upper() in _RESERVED:
        text = "_" + text
    return text[:max_len].strip(" .") or "未命名"


def drama_year(drama: dict) -> int | None:
    year = drama.get("year")
    if year:
        try:
            return int(year)
        except (TypeError, ValueError):
            pass
    premiered = str(drama.get("premiered") or "")
    match = re.match(r"(\d{4})", premiered)
    return int(match.group(1)) if match else None


def display_title(drama: dict) -> str:
    """优先使用译名，回退站点原文。"""
    return str(drama.get("title_zh") or "").strip() or str(drama.get("title") or "").strip()


def media_title(drama: dict) -> str:
    title = safe_name(display_title(drama) or "未命名")
    if drama.get("keep_separate"):
        suffix = safe_name(str(drama.get("site_id") or drama.get("source") or "独立版本"))
        title = f"{title} [{suffix}]"
    return title


def folder_actor(drama: dict) -> str:
    """目录用的演员名：优先 actors[].name（兼容原始行的 actors_json 字符串）。"""
    actors = drama.get("actors")
    if not actors:
        try:
            actors = json.loads(str(drama.get("actors_json") or "[]"))
        except Exception:
            actors = []
    for actor in actors or []:
        if isinstance(actor, dict):
            name = str(actor.get("name") or "").strip()
            if name:
                return safe_name(name)
    author = str(drama.get("author") or "").strip()
    return safe_name(author) if author else ""


def show_folder(settings: Settings, drama: dict) -> Path:
    module_label = MODULES.get(drama.get("module", ""), {}).get("label", drama.get("module", ""))
    group = module_group(str(drama.get("module") or ""))
    title = media_title(drama)
    year = drama_year(drama)
    default_tpl = "{module}/{title} ({year})"
    template = settings.get("folder_template", group=group) or default_tpl
    actor = folder_actor(drama)
    # 电影模块（欧美影视）按演员分目录：模板未显式包含 {actor} 时自动
    # 插入到 {module} 之后（设置页保存过模板也依然生效）
    if is_movie(drama) and "{actor}" not in template:
        if "{module}/" in template:
            template = template.replace("{module}/", "{module}/{actor}/", 1)
        else:
            template = "{module}/{actor}/" + template
    if "{actor}" in template and not actor:
        # 无演员信息时去掉该段，避免空目录
        template = template.replace("{actor}/", "").replace("/{actor}", "")
    try:
        rel = template.format(
            module=module_label,
            title=title,
            year=year or "",
            site_id=drama.get("site_id", ""),
            actor=actor,
        )
    except (KeyError, ValueError):
        rel = f"{module_label}/{title} ({year})" if year else f"{module_label}/{title}"
    rel = re.sub(r"\(\s*\)", "", rel)
    rel = re.sub(r"[\\/]+", "/", rel)
    return settings.root_for(group) / rel.strip("/ ")


def is_movie(drama: dict) -> bool:
    """模块配置 media_type=movie 时按电影结构刮削。"""
    return module_media_type(str(drama.get("module") or "")) == "movie"


def movie_basename(drama: dict) -> str:
    """Emby 电影惯例：目录与文件同名，标题带年份。"""
    title = media_title(drama)
    year = drama_year(drama)
    return f"{title} ({year})" if year else title


def season_folder(settings: Settings, drama: dict) -> Path:
    return show_folder(settings, drama) / "Season 01"


def episode_basename(drama: dict, ep: int, width: int = 2) -> str:
    if is_movie(drama):
        return movie_basename(drama)
    title = media_title(drama)
    return f"{title} - S01E{int(ep):0{width}d}"


def episode_path(settings: Settings, drama: dict, ep: int) -> Path:
    if is_movie(drama):
        return show_folder(settings, drama) / (movie_basename(drama) + ".mp4")
    return season_folder(settings, drama) / (episode_basename(drama, ep) + ".mp4")


def episode_nfo_path(settings: Settings, drama: dict, ep: int) -> Path:
    if is_movie(drama):
        # 电影模式：NFO 与视频同名（Emby 电影惯例），不再用 movie.nfo
        return show_folder(settings, drama) / (movie_basename(drama) + ".nfo")
    return season_folder(settings, drama) / (episode_basename(drama, ep) + ".nfo")


def episode_thumb_path(settings: Settings, drama: dict, ep: int) -> Path:
    if is_movie(drama):
        return show_folder(settings, drama) / (movie_basename(drama) + "-thumb.jpg")
    return season_folder(settings, drama) / (episode_basename(drama, ep) + "-thumb.jpg")


def _poster_source(settings: Settings, drama: dict) -> Path | None:
    """海报图来源：优先目录里已有的 poster.jpg，其次站点封面。"""
    folder = show_folder(settings, drama)
    poster = folder / "poster.jpg"
    if poster.exists():
        return poster
    cover = Path(str(drama.get("cover_path") or ""))
    if not cover.exists() and drama.get("site_id"):
        candidate = COVERS_DIR / f"{drama['site_id']}.jpg"
        if candidate.exists():
            cover = candidate
    return cover if cover.exists() else None


def generate_episode_thumb(settings: Settings, drama: dict, episode: dict,
                           video_path: str | None = None) -> str:
    """集封面统一改用剧集海报（与 poster.jpg 同一张图），不再抽帧、不再做模糊底。"""
    site_id = str(drama.get("site_id") or "")
    number = int(episode.get("ep") or 0)
    if not site_id or not number:
        return ""
    poster = _poster_source(settings, drama)
    if not poster:
        return ""
    if not poster.name == "poster.jpg":
        # 海报还没生成：先按规则生成 poster.jpg，缩略图才能和海报保持一致
        write_art(settings, drama)
        poster = _poster_source(settings, drama)
        if not poster:
            return ""
    art = EPISODE_COVERS_DIR / f"{site_id}_{number}.jpg"
    thumb = episode_thumb_path(settings, drama, number)
    for path in (art, thumb):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(poster, path)
        except OSError:
            return ""
    return str(art)


def _tags(drama: dict) -> list[str]:
    tags: list[str] = []
    for item in drama.get("tags_site") or []:
        text = str(item).strip()
        if text and text not in tags:
            tags.append(text)
    category = str(drama.get("category_text") or "")
    for part in re.split(r"[·/,，、]", category):
        text = part.strip()
        if text and len(text) <= 12 and text not in tags and not text.startswith("AI"):
            tags.append(text)
    group = module_group(str(drama.get("module") or ""))
    group_label = MODULE_GROUPS.get(group, {}).get("label", group)
    source_label = SOURCES.get(str(drama.get("source") or "huangguo"), {}).get("label", "")
    extras = ["AI短剧", f"{source_label}短剧"] if group == "duanju" else [group_label]
    for text in extras:
        text = text.strip()
        if text and text not in tags:
            tags.append(text)
    return tags


def _actor_filename(name: str) -> str:
    """Emby 用「文件名 == NFO 里的演员名」来对上号，所以只去掉文件系统非法字符。"""
    text = re.sub(r'[\\/:*?"<>|]', "", name).strip().strip(".")
    return text or "actor"


def _prepare_actors(folder: Path, drama: dict) -> list[dict]:
    """把演员头像复制到剧集目录的 .actors/ 下（Emby 4.8+ 只读支持该目录）。

    文件名必须和 NFO 的 <actor><name> 完全一致，否则 Emby 对不上人；
    同时再写一份「空格换下划线」的副本，兼容 Kodi 的 First_Last 约定。
    """
    entries: list[dict] = []
    for actor in drama.get("actors") or []:
        if not isinstance(actor, dict):
            continue
        name = str(actor.get("name") or "").strip()
        if not name:
            continue
        role = str(actor.get("role") or "").strip()
        relative = ""
        thumb = str(actor.get("thumb") or "").strip()
        if thumb:
            source = Path(thumb)
            if source.is_file():
                suffix = source.suffix.lower() or ".jpg"
                actors_dir = folder / ".actors"
                filename = _actor_filename(name)
                for variant in {filename, filename.replace(" ", "_")}:
                    target = actors_dir / (variant + suffix)
                    try:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if not target.exists():
                            shutil.copyfile(source, target)
                        if variant == filename:
                            relative = f".actors/{target.name}"
                    except OSError:
                        relative = ""
        entries.append({"name": name, "role": role, "thumb": relative})
    return entries


def _write_movie_nfo(settings: Settings, drama: dict, folder: Path) -> Path:
    """电影模式：NFO 与视频同名（Emby 电影惯例），不再是 movie.nfo。"""
    tags = _tags(drama)
    year = drama_year(drama)
    group = module_group(str(drama.get("module") or ""))
    group_label = MODULE_GROUPS.get(group, {}).get("label", group)
    plot_text = str(drama.get("description") or "").strip() or display_title(drama)
    rating = float(drama.get("score") or 0)
    unique = escape(str(drama.get("site_id") or ""))
    actors = _prepare_actors(folder, drama)
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        "<movie>",
        f"  <title>{escape(media_title(drama))}</title>",
        f"  <originaltitle>{escape(str(drama.get('title_original') or drama.get('title') or ''))}</originaltitle>",
        f"  <sorttitle>{escape(media_title(drama))}</sorttitle>",
        f"  <plot>{escape(plot_text)}</plot>",
        f"  <outline>{escape(plot_text[:220])}</outline>",
        f"  <tagline>{escape(group_label)}</tagline>",
        f"  <rating>{rating:.1f}</rating>",
        f"  <year>{year or ''}</year>",
        f"  <premiered>{escape(str(drama.get('premiered') or ''))}</premiered>",
        f"  <studio>{escape(group_label)}</studio>",
        f"  <uniqueid type=\"huangguo\" default=\"true\">{unique}</uniqueid>",
    ]
    for tag in tags:
        lines.append(f"  <tag>{escape(tag)}</tag>")
    for tag in tags[:5]:
        lines.append(f"  <genre>{escape(tag)}</genre>")
    for actor in actors:
        lines.append("  <actor>")
        lines.append(f"    <name>{escape(actor['name'])}</name>")
        if actor["role"]:
            lines.append(f"    <role>{escape(actor['role'])}</role>")
        if actor["thumb"]:
            lines.append(f"    <thumb>{escape(actor['thumb'])}</thumb>")
        lines.append("  </actor>")
    lines += [
        "  <art>",
        "    <poster>poster.jpg</poster>",
        "    <fanart>fanart.jpg</fanart>",
        "  </art>",
        "</movie>",
    ]
    path = folder / (movie_basename(drama) + ".nfo")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # 旧版本用 movie.nfo 命名：写新文件时顺手清理，避免 Emby 双重识别
    legacy = folder / "movie.nfo"
    if legacy.exists() and legacy != path:
        try:
            legacy.unlink()
        except OSError:
            pass
    return path


def write_show_nfo(settings: Settings, drama: dict, episodes: list[dict]) -> Path | None:
    group = module_group(str(drama.get("module") or ""))
    if not settings.get_bool("write_nfo", True, group=group):
        return None
    folder = show_folder(settings, drama)
    folder.mkdir(parents=True, exist_ok=True)
    if is_movie(drama):
        return _write_movie_nfo(settings, drama, folder)
    tags = _tags(drama)
    year = drama_year(drama)
    total = len(episodes)
    group_label = MODULE_GROUPS.get(group, {}).get("label", group)
    module_label = MODULES.get(drama.get("module", ""), {}).get("label", "")
    source_label = SOURCES.get(str(drama.get("source") or "huangguo"), {}).get("label", "")
    studio = f"{source_label}短剧" if group == "duanju" and source_label else group_label
    # 没有简介时用标题兜底（影视类站点常见）。
    plot_text = str(drama.get("description") or "").strip() or display_title(drama)
    plot = escape(plot_text)
    status = "Continuing" if "更新" in str(drama.get("status_text") or "") or total else "Ended"
    rating = float(drama.get("score") or 0)
    unique = escape(str(drama.get("site_id") or ""))
    actors = _prepare_actors(folder, drama)
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        "<tvshow>",
        f"  <title>{escape(media_title(drama))}</title>",
        f"  <originaltitle>{escape(str(drama.get('title_original') or drama.get('title') or ''))}</originaltitle>",
        f"  <sorttitle>{escape(media_title(drama))}</sorttitle>",
        f"  <plot>{plot}</plot>",
        f"  <outline>{escape(plot_text[:220])}</outline>",
        f"  <tagline>{escape(' · '.join(part for part in (module_label, group_label) if part))}</tagline>",
        f"  <rating>{rating:.1f}</rating>",
        f"  <year>{year or ''}</year>",
        f"  <premiered>{escape(str(drama.get('premiered') or ''))}</premiered>",
        f"  <status>{status}</status>",
        f"  <studio>{escape(studio)}</studio>",
        f"  <uniqueid type=\"huangguo\" default=\"true\">{unique}</uniqueid>",
        f"  <episode>{total}</episode>",
    ]
    for tag in tags:
        lines.append(f"  <tag>{escape(tag)}</tag>")
    for tag in tags[:5]:
        lines.append(f"  <genre>{escape(tag)}</genre>")
    for actor in actors:
        lines.append("  <actor>")
        lines.append(f"    <name>{escape(actor['name'])}</name>")
        if actor["role"]:
            lines.append(f"    <role>{escape(actor['role'])}</role>")
        if actor["thumb"]:
            lines.append(f"    <thumb>{escape(actor['thumb'])}</thumb>")
        lines.append("  </actor>")
    lines += [
        "  <art>",
        "    <poster>poster.jpg</poster>",
        "    <fanart>fanart.jpg</fanart>",
        "  </art>",
        "</tvshow>",
    ]
    path = folder / "tvshow.nfo"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_episode_nfo(settings: Settings, drama: dict, ep: dict) -> Path | None:
    group = module_group(str(drama.get("module") or ""))
    if not settings.get_bool("write_nfo", True, group=group):
        return None
    if is_movie(drama):
        # 电影模式只有 movie.nfo，不再写分集 NFO。
        return None
    folder = season_folder(settings, drama)
    folder.mkdir(parents=True, exist_ok=True)
    number = int(ep.get("ep") or 0)
    plot = escape(str(ep.get("synopsis") or drama.get("description") or "").strip())
    premiered = escape(str(drama.get("premiered") or ""))
    rating = float(drama.get("score") or 0)
    unique = escape(f"{drama.get('site_id') or ''}-{number}")
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        "<episodedetails>",
        f"  <title>{escape(str(ep.get('title') or f'第{number}集'))}</title>",
        f"  <showtitle>{escape(media_title(drama))}</showtitle>",
        f"  <plot>{plot}</plot>",
    ]
    if episode_thumb_path(settings, drama, number).exists():
        lines.append(f"  <thumb>{escape(episode_basename(drama, number) + '-thumb.jpg')}</thumb>")
    lines += [
        f"  <rating>{rating:.1f}</rating>",
        "  <season>1</season>",
        f"  <episode>{number}</episode>",
        f"  <aired>{premiered}</aired>",
        f"  <uniqueid type=\"huangguo\" default=\"true\">{unique}</uniqueid>",
        "</episodedetails>",
    ]
    path = episode_nfo_path(settings, drama, number)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _landscape_poster(cover: Path, target: Path) -> bool:
    """横版封面（欧美影视 16:9）生成 2:3 海报：模糊背景 + 原图居中。"""
    try:
        image = Image.open(cover).convert("RGB")
        ratio = max(600 / image.width, 900 / image.height)
        resized = image.resize(
            (int(image.width * ratio) + 1, int(image.height * ratio) + 1), Image.LANCZOS
        )
        left = (resized.width - 600) // 2
        top = (resized.height - 900) // 2
        canvas = resized.crop((left, top, left + 600, top + 900))
        canvas = canvas.filter(ImageFilter.GaussianBlur(24))
        canvas = canvas.point(lambda value: int(value * 0.55))
        fit = image.copy()
        fit.thumbnail((600, 900), Image.LANCZOS)
        canvas.paste(fit, ((600 - fit.width) // 2, (900 - fit.height) // 2))
        canvas.save(target, "JPEG", quality=86, optimize=True)
        return True
    except Exception:
        return False


def write_art(settings: Settings, drama: dict, force: bool = False) -> None:
    """生成 poster.jpg / fanart.jpg。

    - 电影模块（欧美影视）：poster 保留站点原始横版封面（16:9），
      Emby 电影库支持横版海报。
    - 剧集模块：竖版直接复制；横版转 2:3（电视剧库海报惯例）。
    - fanart 与 poster 同一张图（直接复制），不再做模糊背景。
    - ``force=True`` 时无视已有文件强制重建（一键重建历史条目用）。
    """
    folder = show_folder(settings, drama)
    folder.mkdir(parents=True, exist_ok=True)
    cover = Path(str(drama.get("cover_path") or ""))
    if not cover.exists() and drama.get("site_id"):
        candidate = COVERS_DIR / f"{drama['site_id']}.jpg"
        if candidate.exists():
            cover = candidate
    if not cover.exists():
        return
    poster = folder / "poster.jpg"
    if force or not poster.exists():
        done = False
        if is_movie(drama):
            # 电影：poster 就是横版封面本身
            try:
                shutil.copyfile(cover, poster)
                done = True
            except OSError:
                done = False
        else:
            try:
                with Image.open(cover) as image:
                    landscape = image.width > image.height
                if landscape:
                    # 横版封面（影视站常见）：转成 2:3 海报
                    done = _landscape_poster(cover, poster)
            except Exception:
                done = False
        if not done:
            try:
                shutil.copyfile(cover, poster)
            except OSError:
                pass
    if not force and not settings.get_bool("write_fanart", True, group=module_group(str(drama.get("module") or ""))):
        return
    fanart = folder / "fanart.jpg"
    if fanart.exists() and not force:
        return
    # fanart 直接用 poster 同一张图（电影横版封面 / 剧集 2:3 海报都照抄）
    try:
        source = poster if poster.exists() else cover
        shutil.copyfile(source, fanart)
    except OSError:
        pass


def prepare_show(settings: Settings, drama: dict, episodes: list[dict]) -> Path:
    folder = show_folder(settings, drama)
    folder.mkdir(parents=True, exist_ok=True)
    if not is_movie(drama):
        season_folder(settings, drama).mkdir(parents=True, exist_ok=True)
    write_art(settings, drama)
    write_show_nfo(settings, drama, episodes)
    return folder


def refresh_fanart_thumb(settings: Settings, drama: dict, episodes: list[dict]) -> int:
    """只重刷 fanart.jpg 与每集 thumb，统一用 poster.jpg 同一张图。

    NFO、poster 等其它文件一概不动；返回写入的图片数量。
    """
    folder = show_folder(settings, drama)
    poster = folder / "poster.jpg"
    if not poster.exists():
        return 0
    written = 0
    group = module_group(str(drama.get("module") or ""))
    if settings.get_bool("write_fanart", True, group=group):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(poster, folder / "fanart.jpg")
            written += 1
        except OSError:
            pass
    site_id = str(drama.get("site_id") or "")
    for episode in episodes:
        if episode.get("state") != "done":
            continue
        number = int(episode.get("ep") or 0)
        if not number:
            continue
        targets = [episode_thumb_path(settings, drama, number)]
        if site_id:
            targets.append(EPISODE_COVERS_DIR / f"{site_id}_{number}.jpg")
        for path in targets:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(poster, path)
                written += 1
            except OSError:
                continue
    return written



# ------------------------------------------------------------------ 本地改名同步
def _norm(path: Path) -> str:
    """词法规范化：不做 resolve（Windows 上每次 resolve 都是一次 _getfinalpathname，
    NAS 上更是逐个路径分量的网络往返）。这些路径都是本程序自己拼出来的，
    不需要靠解析符号链接来判断同一个位置。"""
    return os.path.normcase(os.path.normpath(str(path)))


def _same_path(left: Path, right: Path) -> bool:
    """同一个位置？纯词法比较。

    以前这里调 Path.resolve()：它在 Windows 上是一次 _getfinalpathname，在 NAS
    挂载上还要逐个路径分量往返。扫描「哪些条目还没改名」时，每集都要比一次，
    几千集就是上万次系统调用——这才是同步预览按钮卡住的真正原因。
    """
    try:
        return _norm(left) == _norm(right)
    except (OSError, ValueError):
        return False


def _same_real(left: Path, right: Path) -> bool:
    """真实路径比较（会解析符号链接/大小写）。只用在真正要动文件的地方。"""
    if _same_path(left, right):
        return True
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _inside(child: Path, parent: Path) -> bool:
    """child 是否在 parent 目录内部（含相等）。"""
    left, right = _norm(child), _norm(parent)
    if left == right:
        return True
    try:
        rel = os.path.relpath(left, right)
    except ValueError:
        return True
    return not (rel.startswith("..") or rel == ".")


def _move_dir(old: Path, new: Path) -> None:
    """把旧目录整体搬进新目录；目标已存在时按文件合并（同名文件保留新目录的）。"""
    if not old.exists() or _same_real(old, new):
        return
    try:
        if not new.exists():
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(new))
            return
        for item in list(old.iterdir()):
            target = new / item.name
            if item.is_dir():
                _move_dir(item, target)
                continue
            if target.exists():
                logger.warning("同步改名：目标已存在，跳过 %s", target)
                continue
            shutil.move(str(item), str(target))
        old.rmdir()
    except OSError as exc:
        logger.warning("同步改名失败 %s → %s：%s", old, new, exc)


def relayout_title(settings: Settings, drama: dict, episodes: list[dict]) -> list[dict]:
    """按当前标题（含译名）把已下载的目录与文件改名到位。

    覆盖三件事：剧集/电影目录改名（含演员目录结构）、视频文件按新基名改名、
    旧基名的 NFO 清理、缩略图跟随改名。刮削文件由调用方重建。

    返回 ``[{"ep": 集号, "path": 新视频绝对路径, "size": 字节}]``，
    调用方需回写数据库的 ``episodes.file_path``。
    """
    done = [
        ep for ep in episodes
        if ep.get("state") == "done" and str(ep.get("file_path") or "")
    ]
    if not done:
        return []
    target_folder = show_folder(settings, drama)
    sources = {int(ep.get("ep") or 0): Path(str(ep["file_path"])) for ep in done}
    first = next(iter(sources.values()))
    old_folder = first.parent if is_movie(drama) else first.parent.parent
    root = settings.root_for(module_group(str(drama.get("module") or "")))
    if not _inside(old_folder, root) or _same_path(old_folder, root):
        logger.warning(
            "同步改名：旧目录不在下载根内，跳过 id=%s（%s）", drama.get("id"), old_folder
        )
        return []
    if not _same_path(target_folder, old_folder) and _inside(target_folder, old_folder):
        logger.warning("同步改名：新目录位于旧目录内部，跳过 id=%s", drama.get("id"))
        return []
    _move_dir(old_folder, target_folder)
    target_folder.mkdir(parents=True, exist_ok=True)
    updates: list[dict] = []
    for ep, old in sources.items():
        try:
            target = episode_path(settings, drama, ep)
            target.parent.mkdir(parents=True, exist_ok=True)
            candidate = target.parent / old.name
            if candidate.exists() and not _same_path(candidate, target):
                if target.exists():
                    candidate.unlink(missing_ok=True)
                else:
                    candidate.rename(target)
            old_stem = Path(old.name).stem
            # 缩略图跟着新基名走，避免丢图；NFO 直接删掉由调用方按新名重写
            thumb_old = target.parent / f"{old_stem}-thumb.jpg"
            thumb_new = target.parent / f"{target.stem}-thumb.jpg"
            if thumb_old.exists() and not _same_path(thumb_old, thumb_new) and not thumb_new.exists():
                thumb_old.rename(thumb_new)
            (target.parent / f"{old_stem}.nfo").unlink(missing_ok=True)
            if target.exists():
                updates.append({
                    "ep": ep,
                    "path": str(target),
                    "size": target.stat().st_size,
                })
        except OSError as exc:
            # 视频被播放器占用 / 权限不足时只跳过这一集，不影响其他集
            logger.warning("同步改名失败 id=%s ep=%s：%s", drama.get("id"), ep, exc)
    return updates


def local_name_state(settings: Settings, drama: dict, episodes: list[dict]) -> dict | None:
    """检查本地目录/文件是否已经跟随当前（译）标题。

    返回 ``None`` 表示已同步或无需同步；否则返回差异描述，供「只同步未改名的条目」使用。
    """
    done = [
        ep for ep in episodes
        if ep.get("state") == "done" and str(ep.get("file_path") or "")
    ]
    if not done:
        return None
    target_folder = show_folder(settings, drama)
    root = settings.root_for(module_group(str(drama.get("module") or "")))
    first = Path(str(done[0]["file_path"]))
    old_folder = first.parent if is_movie(drama) else first.parent.parent
    if not _inside(old_folder, root) or _same_path(old_folder, root):
        return None
    if not _same_path(old_folder, target_folder):
        return {
            "id": drama.get("id"),
            "title": media_title(drama),
            "kind": "folder",
            "actual": str(old_folder),
            "expected": str(target_folder),
        }
    for episode in done:
        number = int(episode.get("ep") or 0)
        actual = Path(str(episode["file_path"]))
        expected = episode_path(settings, drama, number)
        if not _same_path(actual, expected) and actual.name != expected.name:
            return {
                "id": drama.get("id"),
                "title": media_title(drama),
                "kind": "file",
                "ep": number,
                "actual": str(actual),
                "expected": str(expected),
            }
    return None


def sync_local(settings: Settings, drama: dict, episodes: list[dict]) -> list[dict]:
    """译名变化后同步本地：目录/文件改名 + 重建海报与 NFO。

    返回同 :func:`relayout_title`，供调用方回写分集路径；没有可迁移内容时返回 ``[]``。
    """
    updates = relayout_title(settings, drama, episodes)
    if not updates:
        return []
    write_art(settings, drama, force=True)
    write_show_nfo(settings, drama, episodes)
    for episode in episodes:
        if episode.get("state") == "done":
            write_episode_nfo(settings, drama, episode)
    return updates

