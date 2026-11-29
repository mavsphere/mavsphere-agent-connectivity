import os
import sys
import tempfile
import unittest

_dir = tempfile.mkdtemp()
os.environ["MAVSPHERE_CONN_DATA_DIR"] = _dir
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import conn_common as cc  # noqa: E402
import linktest  # noqa: E402
from shaper import Shaper  # noqa: E402

REPLY = ('AT+QENG="servingcell"\r\r\n+QENG: "servingcell","NOCONN","LTE","FDD",234,15,82D440A,156,6300,'
         '20,3,3,A06F,-114,-12,-84,1,-\r\n\r\nOK\r\n')
STATE = {"link_mode": "lte", "lte": {"present": True, "iface": "enx1", "tx_kbps": 0}}


class SimLink(linktest.LinkTester):
    """A link that carries `capacity` kbit/s; above that, ping climbs."""

    def __init__(self, capacity, idle=60, state=STATE, deep_buffer=True):
        cfg = cc.load_config("/nonexistent")
        super().__init__(cfg, Shaper(cfg), lambda: state)
        self.history = []
        self.capacity, self.idle, self.deep = capacity, idle, deep_buffer
        self.t_now, self.rate, self.bytes, self.uploading = 0.0, 0, 0.0, False

    def now(self):
        return self.t_now

    def sleep(self, s):
        if self.cancel.is_set():
            raise linktest.Stop("Cancelled.")
        self.t_now += s
        if self.uploading:
            self.bytes += min(self.rate, self.capacity) * 125 * s

    def read_radio(self):
        return linktest.parse_servingcell(REPLY)

    def ping(self, iface):
        over = self.uploading and self.rate > self.capacity and self.deep
        return self.idle + (4000 if over else 0)

    def tx_bytes(self, iface):
        return int(self.bytes)

    def set_cake(self, iface, kbit):
        self.rate = kbit

    def start_upload(self, iface, size, seconds):
        self.uploading = True
        sim = self

        class U:
            def poll(self):
                return None

            def stop(self):
                sim.uploading = False
        return U()


def run(sim, kind="full"):
    linktest.run_rc = lambda *a, **k: (0, "")
    assert sim.start(kind, "bench") is None
    sim.thread.join(20)
    return sim.history[0]


class LinkTestTest(unittest.TestCase):
    def tearDown(self):
        cc.write_cake_setting(None)

    def test_parses_the_reading_from_the_pi(self):
        self.assertEqual(linktest.parse_servingcell(REPLY), {"band": 20, "rsrp": -114, "rsrq": -12, "rssi": -84})
        self.assertEqual(linktest.rate_signal(-114), "very weak")
        self.assertIsNone(linktest.parse_servingcell("ERROR"))
        self.assertEqual(linktest.parse_ping("64 bytes from 1.1.1.1: icmp_seq=1 ttl=54 time=86.1 ms"), 86.1)

    def test_stops_at_the_first_rate_that_queues(self):
        r = run(SimLink(capacity=320))
        self.assertEqual([s["rate_kbit"] for s in r["steps"]], [100, 150, 200, 300, 450])
        self.assertEqual(r["steps"][-1]["result"], "queueing")
        self.assertEqual(r["recommend"]["cake_kbit"], 270)
        self.assertEqual(r["recommend"]["video_kbps"], 160)
        self.assertEqual(r["radio"]["rsrp"], -114)
        self.assertIsNone(r["error"])

    def test_notices_a_rate_the_link_cannot_reach(self):
        r = run(SimLink(capacity=500, deep_buffer=False))
        self.assertEqual(r["steps"][-1]["result"], "link limit")
        self.assertTrue(400 <= r["recommend"]["cake_kbit"] <= 460, r["recommend"])

    def test_too_weak_for_video(self):
        r = run(SimLink(capacity=120))
        self.assertEqual(r["recommend"]["cake_kbit"], 90)
        self.assertIsNone(r["recommend"]["video_kbps"])
        self.assertIsNone(run(SimLink(capacity=50))["recommend"]["cake_kbit"])

    def test_backed_up_link_is_not_loaded_further(self):
        r = run(SimLink(capacity=1000, idle=15000))
        self.assertEqual(r["steps"], [])
        self.assertIn("nothing being tested", r["error"])

    def test_quick_check_uploads_nothing_and_releases_cake(self):
        sim = SimLink(capacity=1000)
        r = run(sim, "quick")
        self.assertEqual((r["steps"], r["idle"]["ms"], r["data_mb"]), ([], 60, 0.0))
        self.assertFalse(sim.shaper.hold)

    def test_refuses_when_it_should_not_run(self):
        for state, words in (({"link_mode": "wifi", "lte": STATE["lte"]}, "WIFI mode"),
                             ({"link_mode": "lte", "lte": dict(STATE["lte"], tx_kbps=150)}, "Stop the video"),
                             ({"link_mode": "lte", "lte": {}}, "No LTE")):
            self.assertIn(words, SimLink(500, state=state).start("full"))

    def test_fixed_cake_rate_overrides_automatic(self):
        cfg = cc.load_config("/nonexistent")
        shaper = Shaper(cfg)
        auto = shaper.kbit()
        cc.write_cake_setting(180)
        self.assertEqual(shaper.kbit(), 180)
        cc.write_cake_setting(None)
        self.assertEqual(shaper.kbit(), auto)


if __name__ == "__main__":
    unittest.main()
