"""Console look for /app and /history (2026-11-25, UI_PLATFORM_STYLE.md): the new stylesheet, shell script and the
bundled icon font are served locally (no internet), and no page links outside. / opens the Reader (landing page archived)."""
import re
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import lpr_web


class ConsoleAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.headers.get("Content-Type", ""), r.read()

    def test_assets_served(self):
        for path, ctype in (("/assets/console.css", "text/css"), ("/assets/console.js", "text/javascript"),
                            ("/assets/icons/bootstrap-icons.min.css", "text/css"),
                            ("/assets/icons/fonts/bootstrap-icons.woff2?e34853135f9e39acf64315236852cd5a", "font/woff2")):
            got, body = self.get(path)
            self.assertTrue(got.startswith(ctype), path)
            self.assertGreater(len(body), 100, path)

    def test_icon_css_points_at_the_bundled_font(self):
        _, css = self.get("/assets/icons/bootstrap-icons.min.css")
        self.assertEqual(re.findall(rb'url\("([^"?]+)', css), [b"fonts/bootstrap-icons.woff2"])
        self.assertTrue((lpr_web.WEB / "icons" / "LICENSE.txt").is_file(), "MIT licence kept with the icons")

    def test_no_traversal_through_icons(self):
        for path in ("/assets/icons/../lpr_config.json", "/assets/icons/fonts/../../app.html", "/assets/icons/LICENSE.txt"):
            with self.assertRaises(urllib.error.HTTPError, msg=path):
                self.get(path)

    def test_pages(self):
        for path in ("/app", "/history"):
            _, html = self.get(path)
            self.assertIn(b'href="/assets/console.css"', html, path)
            self.assertIn(b'src="/assets/console.js"', html, path)
            self.assertNotIn(b"Powered by", html, path)
            self.assertFalse(re.search(rb'(src|href)="(https?:)?//', html), f"{path} links outside this computer")
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            self.assertTrue(r.url.endswith("/app"), "/ goes straight to the Reader")
            self.assertIn(b'data-page="reader"', r.read())


if __name__ == "__main__":
    unittest.main()
