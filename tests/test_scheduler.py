import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.db import Database
from app.scheduler import Scheduler, next_run_at, parse_hhmm
from app.settings import Settings


class FakePhotos:
    def __init__(self):
        self.kwargs = None

    def start_scan(self, **kwargs):
        self.kwargs = kwargs
        return True, "started"


class SchedulerTests(unittest.TestCase):
    def test_parse_hhmm(self):
        self.assertEqual(parse_hhmm("03:30"), (3, 30))
        self.assertEqual(parse_hhmm("3:5"), (3, 5))
        self.assertIsNone(parse_hhmm("24:00"))
        self.assertIsNone(parse_hhmm("bad"))

    def test_next_run_same_week(self):
        after = datetime(2026, 11, 24, 21, 0, 0)  # Tuesday
        result = next_run_at("03:30", [0, 1, 2, 3, 4, 5, 6], after)
        self.assertEqual(result, datetime(2026, 11, 25, 3, 30, 0))

    def test_next_run_selected_weekday(self):
        after = datetime(2026, 11, 24, 21, 0, 0)  # Tuesday
        result = next_run_at("03:30", [0], after)  # next Monday
        self.assertEqual(result, datetime(2026, 11, 30, 3, 30, 0))

    def test_empty_weekdays_means_every_day(self):
        after = datetime(2026, 11, 24, 21, 0, 0)
        result = next_run_at("03:30", [], after)
        self.assertEqual(result, datetime(2026, 11, 25, 3, 30, 0))

    def test_invalid_time(self):
        self.assertIsNone(next_run_at("99:99", [0]))

    def test_run_now_passes_photo_exclude(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "app.db")
            settings = Settings(db)
            schedule_id = db.create_schedule(
                "写真任务", "03:00", [0, 1, 2, 3, 4, 5, 6], ["xr"],
                True, True, "", photo_exclude=["jigou", "girls"],
            )
            fake = FakePhotos()
            scheduler = Scheduler(db, settings, scan=None, photos=fake)
            started, _ = scheduler.run_now(schedule_id)
            self.assertTrue(started)
            self.assertEqual(fake.kwargs.get("exclude"), ["jigou", "girls"])
            db.conn.close()


if __name__ == "__main__":
    unittest.main()
