"""进程内单例运行时。"""
from __future__ import annotations

from .covers import CoverBackfillManager, ImageRepairManager
from .creators import CreatorManager
from .db import Database
from .downloader import DownloadManager
from .hlsproxy import HlsProxy
from .jobs import JobManager
from .photos import PhotoManager
from .providers import build_providers
from .scan import ScanManager
from .scheduler import Scheduler
from .settings import Settings
from .subtitles import SubtitleManager
from .translate import TitleTranslateManager, Translator

db = Database()
settings = Settings(db)
scrapers = build_providers(db, settings)
scraper = scrapers["huangguo"]
translator = Translator(db, settings)
subtitles = SubtitleManager(db, settings)
downloads = DownloadManager(db, settings, scrapers, subtitles=subtitles)
photos = PhotoManager(db, settings)
scan = ScanManager(db, settings, scrapers, downloads, translator)
scheduler = Scheduler(db, settings, scan, photos)
covers = CoverBackfillManager(db, settings)
images = ImageRepairManager(db, settings, scrapers)
title_translate = TitleTranslateManager(db, settings, translator)
hls = HlsProxy(db, settings, scrapers)
creators = CreatorManager(db, settings, scrapers)
jobs = JobManager(db, settings, scrapers)
