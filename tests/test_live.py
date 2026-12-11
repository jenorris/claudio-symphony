import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import http.client
import json
import threading
import time
import unittest
from unittest import mock

import live
import music
import webui


class BusTests(unittest.TestCase):
    def test_publish_and_since(self):
        bus = live.Bus(ring=4)
        first = bus.publish("note", midi=69)
        bus.publish("bar", bar=0)
        evs = bus.since(first["seq"] - 1, timeout=0)
        self.assertEqual([e["kind"] for e in evs], ["note", "bar"])
        self.assertEqual(bus.latest["bar"]["bar"], 0)
        self.assertEqual(bus.since(bus.last, timeout=0), [])

    def test_ring_drops_the_oldest(self):
        bus = live.Bus(ring=3)
        for i in range(5):
            bus.publish("note", i=i)
        self.assertEqual([e["i"] for e in bus.since(0, timeout=0)], [2, 3, 4])

    def test_since_wakes_on_publish(self):
        bus = live.Bus()
        got = []
        t = threading.Thread(target=lambda: got.extend(bus.since(0, timeout=2)))
        t.start()
        time.sleep(0.05)
        bus.publish("wait", waiting=[])
        t.join(1)
        self.assertEqual([e["kind"] for e in got], ["wait"])

    def test_context_tags_and_restores(self):
        self.assertEqual(live.current(), {})
        with live.context(session="brass-alto", event="PostToolUse", tool=None):
            live.tag(role="lead")
            self.assertEqual(live.current(), {"session": "brass-alto", "event": "PostToolUse", "role": "lead"})
            with live.context(event="echo"):
                self.assertEqual(live.current()["event"], "echo")
            self.assertEqual(live.current()["event"], "PostToolUse")
        self.assertEqual(live.current(), {})
        live.tag(role="ignored outside a context")
        self.assertEqual(live.current(), {})


class NamingTests(unittest.TestCase):
    def test_key_signatures(self):
        self.assertEqual(music.key_signature(9), 3)          # A major
        self.assertEqual(music.key_signature(9, True), 0)    # A minor
        self.assertEqual(music.key_signature(5), -1)         # F major
        self.assertEqual(music.key_signature(4), 4)          # E major

    def test_note_midi_from_sample_names(self):
        import bed
        self.assertEqual(bed.note_midi("/x/whittle/lead/03_m69.wav"), 69)
        self.assertEqual(bed.note_midi("/x/whittle/lead/03_m69.wav", 2 ** (2 / 12)), 71.0)
        self.assertIsNone(bed.note_midi("/x/whittle/wood/02.wav"))


class SongSnapshotTests(unittest.TestCase):
    def test_snapshot_is_off_without_a_player(self):
        import bed
        b = bed.Bed(lambda: {}, load_config=lambda: {}, player=lambda: None)
        self.assertEqual(b.song_snapshot(), {"playing": False})


class StreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = webui._Server(("127.0.0.1", 0), webui.Handler)
        cls.port = cls.server.server_port
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("GET", path, headers=headers or {})
        return conn, conn.getresponse()

    def bearer(self):
        return {"Authorization": f"Bearer {webui.AUTH_TOKEN}"}

    def test_bearer_token_authorizes_the_versioned_api(self):
        conn, r = self.get("/api/v1/status", self.bearer())
        self.assertEqual(r.status, 200)
        self.assertIn("live", json.loads(r.read()))
        conn.close()
        conn, r = self.get("/api/v1/status", {"Authorization": "Bearer wrong"})
        self.assertEqual(r.status, 403)
        conn.close()

    def test_stream_is_unavailable_outside_the_receiver(self):
        with mock.patch.object(webui, "IN_RECEIVER", False):
            conn, r = self.get("/api/v1/stream", self.bearer())
            self.assertEqual(r.status, 503)
            conn.close()

    def test_stream_says_hello_then_relays_events(self):
        with mock.patch.object(webui, "IN_RECEIVER", True), mock.patch.object(webui, "STREAM_PING_S", 0.2):
            conn, r = self.get("/api/v1/stream", self.bearer())
            self.assertEqual(r.status, 200)
            self.assertTrue(r.getheader("Content-Type").startswith("text/event-stream"))
            self.assertEqual(r.readline(), b"event: hello\n")
            hello = json.loads(r.readline()[len(b"data: "):])
            self.assertIn("now", hello)
            self.assertIn("song", hello)
            r.readline()
            live.publish("note", at=1.0, midi=69, session="brass-alto")
            lines = [r.readline() for _ in range(3)]
            self.assertTrue(lines[0].startswith(b"id: "))
            self.assertEqual(lines[1], b"event: note\n")
            note = json.loads(lines[2][len(b"data: "):])
            self.assertEqual((note["midi"], note["session"]), (69, "brass-alto"))
            conn.close()


if __name__ == "__main__":
    unittest.main()
