"""前端滚动快捷按钮守卫：长列表页要有「到顶 / 到底」一键跳转。"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "web" / "index.html"
APP_JS = ROOT / "web" / "app.js"
STYLE = ROOT / "web" / "style.css"


class FrontendScrollDockTest(unittest.TestCase):
    def test_dock_markup_has_both_buttons(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertIn('id="scroll-dock"', html)
        self.assertIn('data-action="scroll-top"', html)
        self.assertIn('data-action="scroll-bottom"', html)

    def test_js_wires_actions_and_updates_visibility(self):
        js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("case 'scroll-top':", js)
        self.assertIn("case 'scroll-bottom':", js)
        self.assertIn("function scrollPageTo(", js)
        self.assertIn("function updateScrollDock(", js)
        self.assertIn("addEventListener('scroll', scheduleScrollDock", js)

    def test_css_positions_dock(self):
        css = STYLE.read_text(encoding="utf-8")
        self.assertIn(".scroll-dock", css)
        self.assertIn(".scroll-dock-btn:disabled", css)


if __name__ == "__main__":
    unittest.main()