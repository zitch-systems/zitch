"""The console shell: the Zitch coil loader and the narrow-window sidebar."""
from pathlib import Path

from django.test import Client, TestCase

REPO = Path(__file__).resolve().parent.parent.parent
CONSOLE_COPY = Path(__file__).resolve().parent / "static" / "portal" / "vendor" / "zitch-loader.v1.js"
WEBSITE_SOURCE = REPO / "landing" / "assets" / "zitch-loader.v1.js"


class CoilLoaderTests(TestCase):
    def test_the_console_copy_is_the_website_loader(self):
        # One animation everywhere: change landing/assets/zitch-loader.v1.js,
        # then copy it here (a new look gets a new versioned file name).
        self.assertEqual(CONSOLE_COPY.read_bytes(), WEBSITE_SOURCE.read_bytes())

    def test_the_console_page_loads_it_and_shows_the_coil_while_starting(self):
        body = Client().get("/portal/").content.decode()
        self.assertIn("portal/vendor/zitch-loader.v1", body)
        self.assertIn("Loading the console", body)
        self.assertLess(body.index("zitch-loader.v1"), body.index("portal/build/admin"))

    def test_views_wait_on_the_coil(self):
        built = (Path(__file__).resolve().parent / "static" / "portal" / "build"
                 / "admin.js").read_text()
        self.assertIn("ZitchLoader.mount", built)
        self.assertIn("ViewLoader", built)


class NarrowSidebarTests(TestCase):
    def test_the_icon_rail_opens_on_hover_and_the_drawer_from_the_left_edge(self):
        body = Client().get("/portal/").content.decode()
        self.assertIn("@media (min-width:721px) and (max-width:1080px)", body)
        self.assertIn(".side:hover", body)
        self.assertIn(".side-edge", body)
        built = (Path(__file__).resolve().parent / "static" / "portal" / "build"
                 / "admin.js").read_text()
        self.assertIn("side-edge", built)
        self.assertIn("onMouseLeave", built)


class HeadRequestTests(TestCase):
    def test_uptime_monitors_can_check_the_console_with_head(self):
        # Monitors send HEAD; the page used to answer 405 to it.
        for path in ("/portal/",):
            res = Client().head(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertIn("Content-Security-Policy", res)
            self.assertEqual(res.content, b"")
