"""字幕翻译路由（拆分第二步）。

同样只搬运：`/api/subtitles*` 12 个端点与 `_subtitle_job_with_progress`
原样搬出，管理器与库通过运行时访问器取得，测试的 mock.patch 继续生效。
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Body, Query

from ..api_common import fail, ok
from ..config import LOG_DIR
from ..domain.progress import attach_progress
from ..subtitles import LOCAL_MODEL_CHOICES, LOCAL_MODEL_HINT

router = APIRouter(tags=["subtitles"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _subtitles():
    return _api().subtitles


def _db():
    return _api().db


def _settings():
    return _api().settings


def _subtitle_job_with_progress(row: dict) -> dict:
    """给字幕任务补统一进度（P0-6）。

    ASR 阶段没有总条数，``total_cues=0`` → 契约里的 ``total=None``，前端画
    indeterminate 并显示「已识别 N 句」，不再画一条 3% 的假进度条。
    """
    job = dict(row)
    job.update(
        done=int(row.get("done_cues") or 0),
        total=int(row.get("total_cues") or 0),
        phase=str(row.get("stage") or ""),
        unit="句",
        sub_done=None,
        sub_total=None,
        finished_at=str(row.get("finished_at") or ""),
    )
    return attach_progress(job)


@router.get("/subtitles")
def subtitle_status(group: str = Query(""), state: str = Query(""), q: str = Query(""),
                    limit: int = Query(50), offset: int = Query(0)):
    subtitles = _subtitles()
    db = _db()
    status = subtitles.status()
    return ok(
        subtitles=status,
        jobs=[_subtitle_job_with_progress(row) for row in
              db.subtitle_jobs_page(state=state, q=q, limit=limit, offset=offset)],
        total=db.subtitle_jobs_count(state=state, q=q),
        # 计数走纯 SQL。以前这里取 len(pending_episodes())，每次都把全部已下载集
        # 查出来再逐集做两次文件系统检查，几千集时这个 2 秒轮询会直接超时。
        pending=db.subtitle_pending_count(group=group),
        group=group,
    )


@router.post("/subtitles/clear")
def subtitle_clear(payload: dict | None = Body(None)):
    payload = payload or {}
    states = [str(s) for s in (payload.get("states") or ["done", "canceled", "skipped"])]
    count = _db().clear_subtitle_jobs(states)
    return ok(count=count, message=f"已清掉 {count} 条记录", subtitles=_subtitles().status())


@router.get("/subtitles/pending")
def subtitle_pending(group: str = Query(""), drama_id: int = Query(0)):
    rows = _subtitles().pending_episodes(drama_ids=[drama_id] if drama_id else None, group=group)
    return ok(count=len(rows), items=rows[:300])


@router.post("/subtitles/queue")
def subtitle_queue(payload: dict | None = Body(None)):
    payload = payload or {}
    group = str(payload.get("group") or "")
    drama_id = int(payload.get("drama_id") or 0)
    ids = [int(i) for i in (payload.get("ids") or [])]
    if drama_id:
        ids = [drama_id]
    queued, message = _subtitles().enqueue(
        drama_ids=ids or None, group=group,
        force=bool(payload.get("force")), limit=int(payload.get("limit") or 0),
    )
    if not queued:
        fail(message, 409)
    return ok(queued=queued, message=message, subtitles=_subtitles().status())


@router.post("/subtitles/{job_id}/cancel")
def subtitle_cancel(job_id: int):
    if not _subtitles().cancel(job_id):
        fail("任务不存在或已结束", 409)
    return ok(message="已取消", subtitles=_subtitles().status())


@router.post("/subtitles/retry")
def subtitle_retry(payload: dict | None = Body(None)):
    payload = payload or {}
    job_id = int(payload.get("job_id") or 0)
    subtitles = _subtitles()
    count = subtitles.retry(job_id or None)
    subtitles.resume()
    return ok(count=count, message=f"重新排队 {count} 条", subtitles=subtitles.status())


@router.post("/subtitles/pause")
def subtitle_pause():
    reason = _subtitles().pause("手动暂停")
    return ok(message=reason, subtitles=_subtitles().status())


@router.post("/subtitles/resume")
def subtitle_resume():
    _subtitles().resume()
    return ok(message="已继续", subtitles=_subtitles().status())


@router.post("/subtitles/stop")
def subtitle_stop():
    """停止字幕队列并持久化：重启后不再自动启动，直到手动“启动队列”。"""
    message = _subtitles().stop_queue()
    return ok(message=message, subtitles=_subtitles().status())


@router.post("/subtitles/start")
def subtitle_start():
    message = _subtitles().start_queue()
    return ok(message=message, subtitles=_subtitles().status())


@router.get("/subtitles/config")
def subtitle_config():
    """字幕模块自己的配置（跨分区生效，独立的字幕页用）。"""
    translator = _subtitles().translator
    settings = _settings()
    conf = translator.config()
    asr = translator.asr_config()
    kind = translator.engine_kind(asr)
    return ok(
        llm_base=conf["base"], llm_model=conf["model"], llm_key="",
        llm_key_configured=bool(conf["key"]),
        llm_ready=translator.ready(),
        asr_engine=asr["engine"], asr_kind=kind,
        asr_base=asr["base"], asr_model=asr["model"], asr_key="",
        asr_key_configured=bool(asr["key"]),
        asr_lang=asr["lang"], asr_ready=translator.asr_ready(),
        asr_local_model=asr["local_model"], asr_hf_mirror=asr["hf_mirror"],
        asr_threads=asr["local_threads"], asr_workers=asr["local_workers"],
        local_installed=translator.local_installed(),
        local_model_present=translator.local_model_present(asr["local_model"]),
        local_models=list(LOCAL_MODEL_CHOICES), local_model_hint=LOCAL_MODEL_HINT,
        batch_lines=str(settings.get_effective("sub_batch_lines")),
        batch_chars=str(settings.get_effective("sub_batch_chars")),
        workers=str(settings.get_effective("sub_workers")),
        trans_engine=translator.trans_conf()["engine"],
        trans_review=translator.trans_conf()["review"],
        trans_workers=str(translator.trans_conf()["workers"]),
        google_available=translator.google_available(),
        glossary=str(settings.get_effective("sub_glossary") or ""),
        auto=str(settings.get_effective("sub_auto") or "1"),
    )


@router.post("/subtitles/test-asr")
def subtitle_test_asr(payload: dict | None = Body(None)):
    """实测语音识别：拿库里已下载视频的一小段真跑一遍，返回引擎/耗时/识别文本。"""
    payload = payload or {}
    subtitles = _subtitles()
    translator = subtitles.translator
    kind = translator.engine_kind()
    info = {"engine": kind, "ok": False}
    if not translator.asr_ready():
        info["error"] = ("本地引擎未安装（缺 faster-whisper）" if kind == "local"
                         else "未配置语音识别地址/Key")
        return ok(**info)
    video = ""
    if str(payload.get("video") or "").strip():
        video = str(payload["video"])
    else:
        group = str(payload.get("group") or "")
        rows = subtitles.pending_episodes(group=group)
        for row in rows:
            path = Path(str(row["file_path"]))
            if path.is_file():
                video = str(path)
                break
        if not video:
            rows = subtitles.db.query(
                "SELECT e.file_path FROM episodes e WHERE e.state='done' AND e.file_path<>'' "
                "ORDER BY e.id DESC LIMIT 20")
            for row in rows:
                path = Path(str(row["file_path"]))
                if path.is_file():
                    video = str(path)
                    break
    if not video:
        info["error"] = "库里还没有已下载的视频可用来试识别"
        return ok(**info)
    try:
        result = translator.probe_asr(Path(video), seconds=20.0, start=15.0)
    except Exception as exc:
        info.update(error=str(exc)[:400], video=video)
        return ok(**info)
    info.update(result, video=video)
    return ok(**info)


@router.post("/subtitles/test")
def subtitle_test():
    """实测大模型：把地址/模型/HTTP 状态都摊开，失败时能直接看出卡在哪一步。"""
    translator = _subtitles().translator
    conf = translator.config()
    info = {
        "base": conf["base"], "model": conf["model"],
        "key_set": bool(conf["key"]), "asr": translator.asr_ready(),
    }
    if not conf["base"] or not conf["key"]:
        info.update(ok=False, error="未配置大模型地址或 API Key")
        return ok(**info)
    url = conf["base"] if conf["base"].endswith("/chat/completions") else f"{conf['base']}/chat/completions"
    info["url"] = url
    try:
        text, finish = translator._chat([
            {"role": "system", "content": "把用户这句话翻译成简体中文，只输出译文。"},
            {"role": "user", "content": "Good morning, detective."},
        ], 120)
    except Exception as exc:
        info.update(ok=False, error=str(exc)[:400], finish="")
        return ok(**info)
    info.update(ok=bool(text), sample=text[:200], finish=finish)
    return ok(**info)


@router.get("/subtitles/logs")
def subtitle_logs(lines: int = Query(80)):
    path = LOG_DIR / "app.log"
    if not path.exists():
        return ok(lines=[])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        fail(f"读取日志失败: {exc}", 500)
    keep = max(1, min(int(lines or 80), 500))
    rows = [row for row in text.splitlines() if "app.subtitles" in row][-keep:]
    return ok(lines=rows)
