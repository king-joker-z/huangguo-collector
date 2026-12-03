"""前端路由守卫：侧边栏每个 data-nav 都必须在 parseHash() 白名单里。

历史 bug：新增「字幕翻译」页后忘了把它加进 parseHash 的白名单，
点侧边栏会掉回首页（#/hub）。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "web" / "index.html"
APP_JS = ROOT / "web" / "app.js"


def _nav_keys() -> list[str]:
    html = INDEX.read_text(encoding="utf-8")
    return sorted(set(re.findall(r'data-nav="([a-z0-9_-]+)"', html)))


def _parse_hash_body() -> str:
    js = APP_JS.read_text(encoding="utf-8")
    start = js.index("function parseHash()")
    end = js.index("function navigate(", start)
    return js[start:end]


class FrontendRoutesTest(unittest.TestCase):
    def test_nav_keys_all_routable(self):
        body = _parse_hash_body()
        missing = [k for k in _nav_keys() if f"'{k}'" not in body]
        self.assertEqual(missing, [], f"侧边栏这些入口没有路由，会跳回首页: {missing}")

    def test_subtitles_route_registered(self):
        body = _parse_hash_body()
        self.assertIn("'subtitles'", body)
        js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("r.name === 'subtitles'", js)


if __name__ == "__main__":
    unittest.main()
