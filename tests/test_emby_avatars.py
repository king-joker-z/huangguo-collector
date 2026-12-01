"""Emby 演员头像：API 查找条目 / 上传人物图 / 跳过已有图。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import Database
from app.emby import EmbyAvatarManager, EmbyClient, EmbyError, norm_person, norm_title
from app.settings import Settings


class FakeResponse:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, get_handler=None, post_handler=None):
        self.get_handler = get_handler or (lambda url, **kw: FakeResponse(404))
        self.post_handler = post_handler or (lambda url, **kw: FakeResponse(200))
        self.gets = []
        self.posts = []

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        return self.get_handler(url, **kwargs)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return self.post_handler(url, **kwargs)


class ClientTests(unittest.TestCase):
    def test_norm_title_ignores_punctuation_and_year(self):
        self.assertEqual(norm_title("Big Tits (2023) Vol. 1"), norm_title("big tits vol1"))
        self.assertEqual(norm_person("John  Doe!"), norm_person("john doe"))

    def test_find_item_by_title(self):
        session = FakeSession(get_handler=lambda url, **kw: FakeResponse(200, {"Items": [
            {"Id": "a1", "Name": "Something Else"},
            {"Id": "a2", "Name": "Big Tits Vol 1"},
        ]}))
        client = EmbyClient("http://emby.local:8096", "k")
        client.session = session
        item = client.find_item("Big Tits Vol.1")
        self.assertEqual(item["Id"], "a2")

    def test_upload_falls_back_to_base64(self):
        calls = {"n": 0}

        def post_handler(url, **kwargs):
            calls["n"] += 1
            return FakeResponse(500) if calls["n"] == 1 else FakeResponse(200)

        session = FakeSession(post_handler=post_handler)
        client = EmbyClient("http://emby.local:8096", "k")
        client.session = session
        self.assertTrue(client.upload_person_image("p1", b"jpeg-bytes", "image/jpeg"))
        self.assertEqual(calls["n"], 2)
        self.assertTrue(str(session.posts[0][0]).endswith("/emby/Items/p1/Images/Primary"))

    def test_ping_reads_server_info(self):
        session = FakeSession(get_handler=lambda url, **kw: FakeResponse(
            200, {"ServerName": "NAS", "Version": "4.8.0"}
        ))
        client = EmbyClient("http://emby.local:8096", "k")
        client.session = session
        self.assertEqual(client.ping()["ServerName"], "NAS")

    def test_ping_reports_bad_key(self):
        session = FakeSession(get_handler=lambda url, **kw: FakeResponse(401))
        client = EmbyClient("http://emby.local:8096", "bad")
        client.session = session
        with self.assertRaises(EmbyError) as ctx:
            client.ping()
        self.assertIn("API Key", str(ctx.exception))


class FakeClient:
    def __init__(self, people, existing=()):
        self.ready = True
        self.people = people
        self.existing = set(existing)
        self.uploads = []

    def ping(self):
        return {"ServerName": "NAS"}

    def find_item(self, title, folder_name="", year=""):
        return {"Id": "item1", "Name": title, "People": self.people}

    def people_of(self, item):
        return list(item.get("People") or [])

    def has_primary_image(self, item_id):
        return item_id in self.existing

    def upload_person_image(self, person_id, content, mime):
        self.uploads.append(person_id)
        return True


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({
            "download_root": str(self.root / "lib"),
            "emby_url": "http://emby.local:8096",
            "emby_key": "k",
        })
        self.settings.reload()
        self.avatar = self.root / "avatar.jpg"
        self.avatar.write_bytes(b"x" * 1024)
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_e1", "module": "ph_creator", "title": "Emby Movie One",
            "url": "https://x.example.com/view_video.php?viewkey=e1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'done')", (self.drama_id,)
        )
        self.db.execute(
            "UPDATE dramas SET actors_json=? WHERE id=?",
            (json.dumps([{"name": "Actor Alice", "role": "演员", "thumb": str(self.avatar)}]),
             self.drama_id),
        )
        self.manager = EmbyAvatarManager(self.db, self.settings)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_collect_only_returns_items_with_local_avatar(self):
        rows = self.manager.collect(group="film")
        self.assertEqual([row["id"] for row in rows], [self.drama_id])
        self.assertEqual(rows[0]["actors"][0]["name"], "Actor Alice")

    def test_collect_skips_missing_avatar_file(self):
        self.avatar.unlink()
        self.assertEqual(self.manager.collect(group="film"), [])

    def test_start_requires_config(self):
        self.settings.update({"emby_url": "", "emby_key": ""})
        self.settings.reload()
        started, message = self.manager.start(group="film")
        self.assertFalse(started)
        self.assertIn("Emby", message)

    def test_sync_uploads_and_skips_existing(self):
        fake = FakeClient(
            people=[{"Id": "p1", "Name": "Actor Alice"}, {"Id": "p2", "Name": "Someone"}],
        )
        with mock.patch.object(self.manager, "client", return_value=fake):
            started, message = self.manager.start(group="film")
            self.assertTrue(started, message)
            self.manager.thread.join(timeout=30)
        job = self.manager.status()
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["uploaded"], 1)
        self.assertEqual(fake.uploads, ["p1"])
        self.assertIn("上传 1", job["message"])

    def test_sync_skips_person_with_existing_image(self):
        fake = FakeClient(
            people=[{"Id": "p1", "Name": "Actor Alice"}], existing={"p1"},
        )
        with mock.patch.object(self.manager, "client", return_value=fake):
            self.manager.start(group="film")
            self.manager.thread.join(timeout=30)
        self.assertEqual(fake.uploads, [])
        self.assertEqual(self.manager.status()["skipped"], 1)

    def test_sync_skips_person_absent_in_emby(self):
        fake = FakeClient(people=[{"Id": "p9", "Name": "Nobody"}])
        with mock.patch.object(self.manager, "client", return_value=fake):
            self.manager.start(group="film")
            self.manager.thread.join(timeout=30)
        self.assertEqual(fake.uploads, [])
        self.assertEqual(self.manager.status()["skipped"], 1)
        self.assertIn("没有演员", "；".join(self.manager.status()["errors"]))


    def test_collect_rescan_refills_missing_actors(self):
        self.db.execute("UPDATE dramas SET actors_json='[]' WHERE id=?", (self.drama_id,))

        class FakeScraper:
            def fetch_detail(self, site_id, url=""):
                return {
                    "title": "Emby Movie One", "cover_url": "", "cover_path": "",
                    "total_ep": 1, "duration": 120,
                    "actors": [{"name": "Actor Alice", "role": "演员",
                                "thumb_url": self.thumb_url}],
                    "episodes": [{"ep": 1, "url": "https://x.example.com/e1",
                                  "duration": 120}],
                }

        scraper = FakeScraper()
        scraper.thumb_url = "https://cdn.example.com/a.jpg"
        self.manager.scrapers = {"ph": scraper}
        with mock.patch("app.emby.download_avatar", return_value=str(self.avatar)):
            rows = self.manager.collect(group="film", rescan=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.manager.rescanned, 1)
        self.assertEqual(rows[0]["actors"][0]["name"], "Actor Alice")


if __name__ == "__main__":
    unittest.main()
