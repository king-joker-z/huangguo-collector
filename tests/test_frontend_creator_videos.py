"""演员订阅页点博主头像进入其影片列表：路由、筛选与卡片入口守卫。"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"
STYLE = ROOT / "web" / "style.css"


class FrontendCreatorVideosTest(unittest.TestCase):
    def setUp(self):
        self.js = APP_JS.read_text(encoding="utf-8")
        self.css = STYLE.read_text(encoding="utf-8")

    def test_creator_route_registered_for_film_group(self):
        self.assertIn(
            "if (parts[0] === 'creator' && parts[1]) return { name: 'creator', id: Number(parts[1]) };",
            self.js,
        )
        self.assertIn("'creators', 'creator'", self.js)
        self.assertIn("r.name === 'creator'", self.js)
        self.assertIn("await renderCreatorVideosView(r.id);", self.js)

    def test_creator_page_filters_by_creator_and_status(self):
        # 按 creator:KEY 精确筛选，并复用媒体库的 status 状态筛选（未下载/下载中/已完成…）
        self.assertIn("state.actor = `creator:${key}`;", self.js)
        self.assertIn("['library', 'module', 'creator'].includes(state.route.name)", self.js)

    def test_avatar_and_name_open_creator_videos(self):
        self.assertIn('class="creator-avatar-btn" data-action="creator-videos"', self.js)
        self.assertIn('class="creator-name-link" data-action="creator-videos"', self.js)
        self.assertIn("case 'creator-videos': if (id) navigate(`/creator/${id}`); break;", self.js)

    def test_creator_header_and_styles(self):
        self.assertIn("function creatorVideosHeaderHTML(", self.js)
        self.assertIn('id="creator-videos-head"', self.js)
        self.assertIn(".creator-avatar-btn", self.css)
        self.assertIn(".creator-videos-head", self.css)

    def test_creator_site_filter(self):
        # 演员订阅面板可按站点过滤（全部 / Pornhub / xHamster）
        self.assertIn("creator-site-filter", self.js)
        self.assertIn("state.creatorSite", self.js)
        self.assertIn("['all', '全部站点', state.creators.length]", self.js)

    def test_detail_remembers_creator_origin(self):
        self.assertIn("function openDrama(id)", self.js)
        self.assertIn("← 返回博主影片", self.js)


if __name__ == "__main__":
    unittest.main()