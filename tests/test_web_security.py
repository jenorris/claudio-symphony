import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import http.client
import json
import threading
import unittest
from pathlib import Path

import webui

HERE = Path(__file__).resolve().parent.parent


class SafePathTests(unittest.TestCase):
    def test_safe_child_rejects_parent_traversal(self):
        self.assertIsNone(webui.safe_child(HERE / "web", "../event.py"))
        self.assertIsNone(webui.safe_child(HERE / "web", "%2e%2e/event.py"))

    def test_preset_names_cannot_traverse(self):
        self.assertIsNone(webui.preset_path("../../tmp"))
        self.assertIsNone(webui.load_preset("../../tmp"))

    def test_page_script_never_writes_html(self):
        source = (HERE / "web" / "status.js").read_text()
        self.assertNotIn("innerHTML", source)
        self.assertNotIn("insertAdjacentHTML", source)


class ChordNameTests(unittest.TestCase):
    def test_triads_are_named_by_quality(self):
        self.assertEqual(webui.chord_name([9, [9, 1, 4]]), "A")
        self.assertEqual(webui.chord_name([6, [1, 6, 9]]), "F♯m")
        self.assertEqual(webui.chord_name([11, [11, 2, 5]]), "B°")

    def test_flat_keys_spell_with_flats(self):
        self.assertEqual(webui.chord_name([10, [10, 2, 5]], key_pc=5), "B♭")
        self.assertEqual(webui.chord_name([10, [10, 2, 5]], key_pc=9), "A♯")

    def test_missing_chord_is_none(self):
        self.assertIsNone(webui.chord_name(None))
        self.assertIsNone(webui.chord_name([]))


class WebHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = webui.ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        result = response.status, dict(response.getheaders()), data
        conn.close()
        return result

    def auth_cookie(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        return headers["Set-Cookie"].split(";", 1)[0]

    def json_headers(self, cookie):
        return {"Cookie": cookie, "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}"}

    def post(self, path, body, cookie):
        return self.request("POST", path, json.dumps(body), self.json_headers(cookie))

    def test_root_sets_strict_cookie_and_security_headers(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn(b"Now playing", body)

    def test_page_loads_no_external_assets(self):
        _, headers, body = self.request("GET", "/")
        self.assertNotIn(b"https://", body)
        self.assertNotIn(b"<script>", body)
        self.assertNotIn("https:", headers["Content-Security-Policy"])

    def test_only_known_static_files_are_served(self):
        self.assertEqual(self.request("GET", "/static/status.js")[0], 200)
        self.assertEqual(self.request("GET", "/static/status.html")[0], 404)
        self.assertEqual(self.request("GET", "/static/../webui.py")[0], 404)
        self.assertEqual(self.request("GET", "/static/%2e%2e/webui.py")[0], 404)

    def test_api_requires_authentication(self):
        self.assertEqual(self.request("GET", "/api/status")[0], 403)
        self.assertEqual(self.request("POST", "/api/sound", "{}", {"Content-Type": "application/json"})[0], 403)

    def test_host_header_must_be_loopback(self):
        status, _, _ = self.request("GET", "/", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 421)

    def test_plain_text_post_is_rejected(self):
        cookie = self.auth_cookie()
        headers = self.json_headers(cookie) | {"Content-Type": "text/plain"}
        self.assertEqual(self.request("POST", "/api/sound", '{"on": false}', headers)[0], 415)

    def test_cross_origin_post_is_rejected(self):
        cookie = self.auth_cookie()
        headers = self.json_headers(cookie) | {"Origin": "http://evil.example"}
        self.assertEqual(self.request("POST", "/api/sound", '{"on": false}', headers)[0], 403)

    def test_oversized_json_body_is_rejected_before_reading(self):
        cookie = self.auth_cookie()
        headers = self.json_headers(cookie) | {"Content-Length": str(webui.MAX_JSON_BODY + 1)}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.putrequest("POST", "/api/sound")
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_status_document_has_the_documented_shape(self):
        cookie = self.auth_cookie()
        status, _, body = self.request("GET", "/api/status", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        doc = json.loads(body)
        for key in ("sound", "receiver", "key", "progression", "bed", "weather", "sessions", "waiting"):
            self.assertIn(key, doc)
        self.assertIn("auto", doc["bed"]["styles"])

    def test_controls_write_config(self):
        cookie = self.auth_cookie()
        self.assertEqual(self.post("/api/sound", {"on": False}, cookie)[0], 200)
        self.assertTrue(json.loads(webui.CONFIG.read_text())["muted"])
        self.assertEqual(self.post("/api/sound", {"on": True}, cookie)[0], 200)
        self.assertEqual(self.post("/api/volume", {"volume": 7}, cookie)[0], 200)
        self.assertEqual(json.loads(webui.CONFIG.read_text())["master_gain"], 1.0)
        self.assertEqual(self.post("/api/bed", {"style": "lofi", "enabled": True}, cookie)[0], 200)
        bed = json.loads(webui.CONFIG.read_text())["bed"]
        self.assertEqual((bed["style"], bed["enabled"]), ("lofi", True))
        self.assertEqual(self.post("/api/weather", {"enabled": False}, cookie)[0], 200)

    def test_bad_values_are_400_not_500(self):
        cookie = self.auth_cookie()
        self.assertEqual(self.post("/api/bed", {"style": "polka"}, cookie)[0], 400)
        self.assertEqual(self.post("/api/bed", {}, cookie)[0], 400)
        self.assertEqual(self.post("/api/volume", {"volume": "loud"}, cookie)[0], 400)
        self.assertEqual(self.post("/api/volume", {}, cookie)[0], 400)
        self.assertEqual(self.post("/api/nope", {}, cookie)[0], 404)


if __name__ == "__main__":
    unittest.main()
