"""修复写真标题 / PDF 文件名 / 标签的乱码。

背景：xiuren 适配器曾用 ``response.apparent_encoding`` 猜编码。站点返回的
``Content-Type`` 不带 charset（requests 按 RFC 兜底成 ISO-8859-1），于是
整页编码全靠 chardet 猜；遇到中文占比不高的详情页会猜成 ``mac_cyrillic``
一类的单字节编码，标题就被写成 ``[YouMi]e∞ЅиььиНЯ …`` 这种乱码，合并 PDF
时又把这个标题当成了文件名。

离线还原的原理：UTF-8 字节被单字节编码解码是无损的（每个字节都对应一个
字符），所以把乱码按那个单字节编码编码回字节、再按 UTF-8 解码就能还原。
问题在于「是哪一个单字节编码」——这里遍历常见单字节编码逐个试，并用
「ASCII 骨架必须保持不变」这条硬约束挡掉误判。

完全还原不了（原页面本身丢了字节）时，可以用 ``--fetch`` 回源重抓标题。

用法（容器内，工作目录 /app）：

    python -m app.repair_photo_titles --dry-run
    python -m app.repair_photo_titles --apply

默认跳过 merging（避免和正在合并的 PDF 抢文件）；downloading/queued
只改标题、不改 PDF 文件。先 dry-run 看数量，再 apply。

可选：
    --db PATH            指定数据库（默认 app.config.DB_PATH）
    --limit N            只处理前 N 条候选
    --ids 670,671        只处理指定 id
    --include-active     连 merging 也处理（不建议）
    --include-tags       同时修复 tags_json 里的乱码标签
    --include-categories 同时修复 category_label 里的乱码（不动已有目录）
    --fetch              离线解码失败时回源抓取标题（慢，默认关）
    --show-titles        在输出里打印修复前后的标题（默认只打印 id/长度）
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from .config import DB_PATH

logger = logging.getLogger(__name__)

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
# 单字节乱码常见的「可疑字符」：西里尔、希腊、无穷、段落符号一类。
SUSPECT_RE = re.compile(r"[\u0400-\u04ff\u0370-\u03ff\u221e\u00a7\u00ae\u00a6\u00b6]")
ACTIVE_STATES = {"merging"}
NO_RENAME_STATES = {"downloading", "queued", "merging"}

# 按「最可能命中」排序；mac_cyrillic 是这次实际命中的一种，放最前面。
# 只列单字节编码：它们能把任意字节映射成字符，因此 UTF-8 字节被它们解码
# 之后一定可以逆推回去。
SINGLE_BYTE_ENCODINGS = (
    "mac_cyrillic",
    "cp1251",
    "iso8859_5",
    "koi8_r",
    "cp866",
    "latin1",
    "cp1252",
    "cp1250",
    "cp1253",
    "cp1254",
    "cp1257",
    "cp1258",
    "cp874",
    "iso8859_2",
    "iso8859_7",
    "iso8859_9",
    "iso8859_15",
    "mac_roman",
    "mac_latin2",
    "mac_greek",
    "mac_turkish",
    "cp437",
    "cp850",
    "cp852",
    "cp855",
)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _safe_name(value: str, limit: int = 110, max_bytes: int = 240) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(value or "")).strip(" .")
    text = re.sub(r"\s+", " ", text)[:limit].rstrip(" .")
    # ext4/btrfs 的单个文件名上限通常是 255 字节，中文按 UTF-8 是 3 字节。
    while text and len(text.encode("utf-8")) > max_bytes:
        text = text[:-1].rstrip(" .")
    return text or "未命名"


def _score(text: str) -> tuple[int, int]:
    return len(CJK_RE.findall(text)), len(SUSPECT_RE.findall(text))


# 「三个以上连续的非 ASCII 字符」——日文假名、韩文、中文都不算，这类
# 连串只会在单字节误解码里出现（`жШЯйҐЬз§Њ`、`ä¸æ–‡`）。
RUN_RE = re.compile(
    r"[^\x00-\x7f\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]{3,}"
)


def looks_garbled(value: str) -> bool:
    """这条标题像不像误解码产物：没有汉字，但有成串的非 ASCII 怪字符。"""
    text = str(value or "")
    if len(CJK_RE.findall(text)) >= 2:
        return False
    return bool(RUN_RE.search(text)) or bool(SUSPECT_RE.search(text))


def _ascii_skeleton(text: str) -> str:
    """抽出所有 ASCII 字符。单字节编码不会改动 0x00-0x7F，还原后必须一致。"""
    return "".join(ch for ch in text if ch < "\x80")


def _candidate(text: str, target: str, lossy: bool) -> list[tuple[int, str, str]]:
    """按某一档解码目标，尝试所有单字节编码，返回通过的候选。"""
    skeleton = _ascii_skeleton(text)
    found: list[tuple[int, str, str]] = []
    for encoding in SINGLE_BYTE_ENCODINGS:
        try:
            raw = text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            # 有字符不在这个编码里，说明当初不是用它解的，换下一个。
            continue
        try:
            if lossy:
                # 只容忍末尾被截断那一两个字节，丢了太多说明这一档不成立。
                fixed = raw.decode(target, errors="replace")
                if fixed.count("\ufffd") > 2:
                    continue
                fixed = fixed.replace("\ufffd", "")
            else:
                fixed = raw.decode(target)
        except (UnicodeDecodeError, LookupError):
            continue
        fixed = _clean(fixed)
        cjk, bad = _score(fixed)
        if cjk < 2 or bad:
            continue
        if _ascii_skeleton(fixed) != skeleton:
            continue
        found.append((cjk, fixed, encoding if not lossy else f"{encoding}(lossy)"))
    return found


def repair_text(value: str) -> tuple[str, str] | None:
    """返回 (修复后的文本, 使用的编码)；无法可靠修复时返回 None。

    这里的难点是「猜当初用了哪个单字节编码」。UTF-8 字节被 GBK 解码时几乎
    总能解出一串「看着像中文」的结果（涓濊缇庤…），而且字数比真身还多，
    所以不能按「解出汉字最多」来挑。做法是分档：先找能严格按 UTF-8 解出来
    的那一个（UTF-8 字节序列撞上合法 UTF-8 的概率很高，反过来的假阳性极低），
    这一档没有结果再退到 GB18030 / 容忍截断的宽松档。
    """
    text = str(value or "").strip()
    # 已经有两个以上汉字，认为没坏。
    if not text or len(CJK_RE.findall(text)) >= 2:
        return None
    if len(text) < 4:
        return None

    for target, lossy in (("utf-8", False), ("gb18030", False),
                          ("utf-8", True), ("gb18030", True)):
        found = _candidate(text, target, lossy)
        if found:
            found.sort(key=lambda item: (item[0], -len(item[1])), reverse=True)
            _, fixed, note = found[0]
            return fixed, note
    return None


def _fetch_title(url: str) -> str:
    """回源抓取标题；只在 --fetch 时使用。"""
    import requests
    from bs4 import BeautifulSoup

    response = requests.get(
        url,
        timeout=(10, 25),
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            ),
            "Referer": "https://www.xiurenai.com/",
        },
    )
    response.raise_for_status()
    # 站点返回的 Content-Type 不带 charset，必须显式按 UTF-8 解，
    # 否则又会走一遍 requests 的 ISO-8859-1 兜底。
    response.encoding = "utf-8"
    soup = BeautifulSoup(response.text, "lxml")
    h1 = (
        soup.select_one("article.single-content h1.article-title")
        or soup.select_one("article h1")
        or soup.select_one("h1")
    )
    return _clean(h1.get_text(" ", strip=True) if h1 else "")


def _backup_db(db_path: Path) -> Path:
    target = db_path.with_name(
        db_path.name + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    source = sqlite3.connect(str(db_path))
    dest = sqlite3.connect(str(target))
    try:
        source.backup(dest)
    finally:
        dest.close()
        source.close()
    return target


def _rename_pdf(set_id: int, old_raw: str, new_title: str, dry_run: bool = False) -> tuple[str, bool, str]:
    """返回 (新的 pdf_path, 是否（将要）重命名, 说明)。dry_run 不碰文件。"""
    old_raw = str(old_raw or "").strip()
    if not old_raw:
        return "", False, "no_pdf_path"
    old_path = Path(old_raw)
    if not old_path.is_file():
        return old_raw, False, "pdf_missing"

    # 采集器现在产 .cbz，老库还有 .pdf；改名时保留原后缀。
    suffix = old_path.suffix or ".pdf"
    new_path = old_path.with_name(_safe_name(new_title) + suffix)
    if new_path == old_path:
        return old_raw, False, "same_name"
    if new_path.exists():
        try:
            if new_path.samefile(old_path):
                return old_raw, False, "same_file"
        except OSError:
            pass
        # 兜底名也要查重：POSIX 的 Path.rename 会静默覆盖已存在文件，
        # 若 [id] 名也被占用就继续加序号，绝不覆盖别人的成品。
        stem = _safe_name(new_title, 100)
        new_path = old_path.with_name(f"{stem} [{set_id}]{suffix}")
        counter = 2
        while new_path.exists():
            try:
                if new_path.samefile(old_path):
                    return old_raw, False, "same_file"
            except OSError:
                pass
            new_path = old_path.with_name(f"{stem} [{set_id}-{counter}]{suffix}")
            counter += 1

    if dry_run:
        return str(new_path), True, "would_rename"
    try:
        old_path.rename(new_path)
    except OSError as exc:
        return old_raw, False, f"rename_failed: {exc}"
    return str(new_path), True, "renamed"


def _repair_tags(raw: str) -> tuple[str, int]:
    try:
        tags = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return raw, 0
    if not isinstance(tags, list):
        return raw, 0
    changed = 0
    out: list[str] = []
    for tag in tags:
        text = str(tag)
        fixed = repair_text(text)
        if fixed:
            out.append(fixed[0])
            changed += 1
        else:
            out.append(text)
    if not changed:
        return raw, 0
    return json.dumps(out, ensure_ascii=False), changed


def run(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    limit: int = 0,
    ids: set[int] | None = None,
    include_active: bool = False,
    include_tags: bool = False,
    include_categories: bool = False,
    fetch: bool = False,
    fetch_limit: int = 100,
    check_files: bool = True,
    progress=None,
    sample_limit: int = 8,
) -> dict:
    """扫描（并可选修复）乱码。CLI 与 /api 共用这一份实现。

    ``check_files=False`` 时完全不碰文件系统（不 stat、不改名），只做纯数据库
    + 字符串判断。预览必须走这个模式：库里有几千本写真时，逐本 ``is_file()``
    在 NAS 上要几十秒，前端 45 秒就超时了。
    """
    ids = ids or set()
    limit = max(0, int(limit))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id,title,pdf_path,state,tags_json,category_label,url "
        "FROM photo_sets ORDER BY id"
    ).fetchall()
    if ids:
        # 只扫指定 id：total 也要按筛完的数量算，否则进度条永远到不了 100%。
        rows = [row for row in rows if int(row["id"]) in ids]

    stats = {
        "scanned": 0,
        "total": len(rows),
        "suspect": 0,
        "repaired": 0,
        "unresolved": 0,
        "skipped_active": 0,
        "renamed": 0,
        "missing_pdf": 0,
        "with_pdf": 0,
        "check_files": bool(check_files),
        "tags_fixed": 0,
        "categories_fixed": 0,
        "fetch_used": 0,
        "fetch_skipped": 0,
        "needs_fetch": 0,
        "lossy": 0,
        "errors": 0,
        "applied": bool(apply),
        "samples": [],
    }
    samples: list[dict] = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    started = time.monotonic()
    last_emit = started
    last_log = started
    log_budget = [250]

    def emit(*, force: bool = False, log: bool = True) -> None:
        """上报进度 + 打心跳日志。

        进度回调最多每秒一次（界面轮询 1.2 秒，再快也没意义）；
        日志每 3 秒一行——NAS 上扫几千本时，只有在日志里能看到「跑到哪了」，
        才不至于让人以为卡死。
        """
        nonlocal last_emit, last_log
        now_m = time.monotonic()
        if progress is not None and (force or now_m - last_emit >= 1.0):
            last_emit = now_m
            try:
                progress(dict(stats))
            except Exception:  # 回调出错不能打断修复
                pass
        if log and (force or now_m - last_log >= 3.0):
            last_log = now_m
            pct = (100 * stats["scanned"] // stats["total"]) if stats["total"] else 0
            logger.info(
                "扫描中 %d/%d（%d%%）· 疑似 %d · 已修 %d · 改名 %d · 回源 %d · 用时 %.0fs",
                stats["scanned"], stats["total"], pct, stats["suspect"],
                stats["repaired"], stats["renamed"], stats["fetch_used"],
                now_m - started,
            )

    logger.info(
        "乱码扫描开始：共 %d 本写真 · 模式=%s · 回源=%s · 检查文件=%s · 筛选=%s",
        stats["total"], "修复" if apply else "预览",
        "开" if fetch else "关", "检查" if check_files else "跳过",
        f"ids={len(ids)}" if ids else "全部",
    )
    if progress is not None:
        # 先把总数报出去，界面一上来就能画出 0 / N 的进度条。
        try:
            progress(dict(stats))
        except Exception:
            pass

    for row in rows:
        set_id = int(row["id"])
        stats["scanned"] += 1
        # 每行开头先给一次心跳：单条回源可能就要 8~20 秒，不能等整行处理完再报。
        emit()
        title = _clean(row["title"])
        # 绝大多数标题是正常中文：先做一次极便宜的形态判断，别对每行都跑
        # 25 种编码的逆推（2 万本写真时这一项就要 3 秒以上，NAS 更慢）。
        garbled = looks_garbled(title)
        fixed = repair_text(title) if garbled else None

        # 回源只对「确实像乱码」的行做：正常中文标题、纯西文标题都不该白跑一趟；
        # 另外，离线只解出一半（lossy，尾巴被截断）时也优先回源拿全的。
        lossy = bool(fixed) and "(lossy)" in fixed[1]
        if (fetch and garbled and row["url"]
                and (fixed is None or lossy)):
            if stats["fetch_used"] < max(0, int(fetch_limit)):
                # 回源是整轮里最慢的一步（一条一个详情页），先记一行再动手，
                # 这样日志里能看出「卡在哪一条」，而不是干等。
                logger.info(
                    "回源 id=%d（第 %d/%d 条）：%s",
                    set_id, stats["fetch_used"] + 1, max(0, int(fetch_limit)), title,
                )
                try:
                    fetched = _fetch_title(str(row["url"]))
                    if (fetched and len(CJK_RE.findall(fetched)) >= 2
                            and not SUSPECT_RE.search(fetched)):
                        fixed = (fetched, "fetch")
                        stats["fetch_used"] += 1
                        logger.info("回源 id=%d 成功：%s", set_id, fetched)
                    else:
                        logger.info("回源 id=%d 没拿到干净标题，保留离线结果", set_id)
                except Exception as exc:  # noqa: BLE001 - 单条失败不影响整轮
                    logger.warning("回源 id=%d 失败：%s: %s", set_id, type(exc).__name__, exc)
            else:
                stats["fetch_skipped"] += 1

        if fixed is None and garbled:
            stats["unresolved"] += 1
        if garbled and fixed is not None and "(lossy)" in str(fixed[1]):
            stats["lossy"] += 1
        if garbled and row["url"] and (fixed is None or "(lossy)" in str(fixed[1])):
            stats["needs_fetch"] += 1

        # 标签 / 分类是独立的问题：标题没坏也要能单独修。
        tags_json = row["tags_json"]
        tags_fixed = 0
        if include_tags:
            tags_json, tags_fixed = _repair_tags(tags_json)

        category_label = str(row["category_label"] or "")
        category_fixed = 0
        if include_categories and category_label:
            label_fix = repair_text(category_label)
            if label_fix:
                category_label = label_fix[0]
                category_fixed = 1

        if fixed is None and not tags_fixed and not category_fixed:
            continue
        stats["suspect"] += 1

        state = str(row["state"])
        # 正在合并的套图连标题都不动，避免和任务抢同一行。
        if state in ACTIVE_STATES and not include_active:
            stats["skipped_active"] += 1
            continue
        if limit and stats["repaired"] >= limit:
            continue

        old_pdf = str(row["pdf_path"] or "")
        new_pdf = old_pdf
        renamed = False
        rename_note = "no_pdf"
        if old_pdf:
            stats["with_pdf"] += 1
        if old_pdf and state not in NO_RENAME_STATES and fixed is not None:
            if check_files:
                new_pdf, renamed, rename_note = _rename_pdf(
                    set_id, old_pdf, fixed[0], dry_run=not apply
                )
                if renamed:
                    stats["renamed"] += 1
                elif rename_note == "pdf_missing":
                    stats["missing_pdf"] += 1
            else:
                # 预览模式：不碰文件系统。是否有文件、能不能改名，等真正执行时再说。
                rename_note = "unchecked"
        elif old_pdf:
            # 正在下载/排队/合并的套图只改标题，文件留给任务自己处理，
            # 避免和 _merge_one 的临时文件/重命名抢同一路径。
            rename_note = "active_title_only"

        new_title = fixed[0] if fixed is not None else title
        encoding = fixed[1] if fixed is not None else "tags"
        stats["tags_fixed"] += tags_fixed
        stats["categories_fixed"] += category_fixed

        if len(samples) < max(1, int(sample_limit)):
            samples.append({
                "id": set_id,
                "state": state,
                "encoding": encoding,
                "old": title,
                "new": new_title,
                "rename": rename_note,
                "tags": tags_fixed,
                "category": bool(category_fixed),
            })

        stats["repaired"] += 1
        if apply:
            # 逐条日志只留前 250 条：整库几千条全打会把 docker logs 冲掉，
            # 真正需要的是「每 3 秒一行心跳 + 少量样本 → 汇总」。
            if log_budget[0] > 0:
                log_budget[0] -= 1
                logger.info("修复 id=%d [%s] %s → %s", set_id, encoding, title, new_title)
                if log_budget[0] == 0:
                    logger.info("以上是前 250 条逐条日志，后续只保留心跳与汇总")
            else:
                logger.debug("修复 id=%d [%s]", set_id, encoding)
            try:
                with conn:
                    conn.execute(
                        "UPDATE photo_sets SET title=?, pdf_path=?, tags_json=?, "
                        "category_label=?, updated_at=? WHERE id=?",
                        (new_title, new_pdf, tags_json, category_label, now, set_id),
                    )
            except sqlite3.Error as exc:
                stats["errors"] += 1
                logger.warning("写库失败 id=%d：%s", set_id, exc)
                if renamed and new_pdf != old_pdf:
                    try:
                        Path(new_pdf).rename(Path(old_pdf))
                    except OSError as undo_exc:
                        logger.error(
                            "回滚文件名失败 id=%d：%s；请手工把 %s 改回 %s",
                            set_id, undo_exc, new_pdf, old_pdf,
                        )
        else:
            logger.debug("可修复 id=%d [%s]", set_id, encoding)

    stats["samples"] = samples
    emit(force=True, log=False)
    pct = (100 * stats["scanned"] // stats["total"]) if stats["total"] else 100
    logger.info(
        "乱码扫描结束：扫描 %d/%d（%d%%）· 疑似 %d · 已修 %d · 改名 %d · 回源 %d "
        "· 未识别 %d · 用时 %.1fs",
        stats["scanned"], stats["total"], pct, stats["suspect"], stats["repaired"],
        stats["renamed"], stats["fetch_used"], stats["unresolved"],
        time.monotonic() - started,
    )
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="修复写真标题/PDF 文件名乱码")
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite 数据库路径")
    parser.add_argument("--apply", action="store_true", help="真正写库/改文件名")
    parser.add_argument("--dry-run", action="store_true", help="只扫描，不写（默认）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理 N 条候选")
    parser.add_argument("--ids", default="", help="只处理这些 id，逗号分隔")
    parser.add_argument("--include-active", action="store_true", help="包含 merging（不建议）")
    parser.add_argument("--include-tags", action="store_true", help="同时修复 tags_json")
    parser.add_argument("--include-categories", action="store_true", help="同时修复 category_label")
    parser.add_argument("--fetch", action="store_true", help="离线解码失败时回源抓标题")
    parser.add_argument("--fetch-limit", type=int, default=100,
                        help="每次最多回源抓多少条（默认 100，防止一口气把站点打烦）")
    parser.add_argument("--show-titles", action="store_true", help="打印标题前后内容")
    args = parser.parse_args(argv)
    # 命令行直接跑时也要能看到心跳日志（否则 root logger 默认 WARNING，全部吞掉）。
    from .logsetup import setup_logging

    setup_logging()

    apply = bool(args.apply) and not args.dry_run
    db_path = Path(args.db).expanduser()
    if not db_path.is_file():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 2

    ids = {int(x) for x in re.findall(r"\d+", args.ids)} if args.ids else set()
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")

    backup = _backup_db(db_path) if apply else None
    if backup:
        print(f"数据库备份：{backup}")

    stats = run(
        conn,
        apply=apply,
        limit=args.limit,
        ids=ids,
        include_active=args.include_active,
        include_tags=args.include_tags,
        include_categories=args.include_categories,
        fetch=args.fetch,
        fetch_limit=args.fetch_limit,
    )
    conn.close()

    print(
        "扫描={scanned} 可疑={suspect} 可修复={repaired} 未识别={unresolved} "
        "活动任务跳过={skipped_active} 改名={renamed} PDF缺失={missing_pdf} "
        "标签={tags_fixed} 分类={categories_fixed} 回源={fetch_used} "
        "回源跳过={fetch_skipped} 需回源={needs_fetch} 近似={lossy} 错误={errors}".format(**stats)
    )
    if stats["samples"]:
        print("样本：")
        for item in stats["samples"]:
            if args.show_titles:
                print(
                    f"  id={item['id']} state={item['state']} enc={item['encoding']} "
                    f"{item['old']!r} -> {item['new']!r} ({item['rename']})"
                )
            else:
                print(
                    f"  id={item['id']} state={item['state']} enc={item['encoding']} "
                    f"title_len={len(item['old'])}->{len(item['new'])} ({item['rename']})"
                )
    if not apply:
        print("DRY RUN：没有写数据库、没有改文件名。确认后加 --apply。")
    return 1 if stats["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
