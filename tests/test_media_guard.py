import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import conn_common as cc  # noqa: E402
from shaper import MediaGuard  # noqa: E402

LINKS = [{"iface": "wlan0", "label": "WiFi"}, {"iface": "enx1", "label": "LTE"}]


def blocked(mode, egress, links=LINKS):
    rules = []

    def runner(*a, **k):
        if "-A" in a:
            rules.append(a)
        return (1 if "-C" in a or "-D" in a else 0), ""

    MediaGuard(cc.DEFAULTS, runner).step(links, egress, mode)
    return {r[r.index("-o") + 1] for r in rules}


class MediaGuardTest(unittest.TestCase):
    def test_lte_mode_blocks_wifi_whatever_the_route(self):
        for egress in ("LTE", "WiFi", None):
            self.assertEqual(blocked("lte", egress), {"wlan0"})

    def test_lte_mode_without_modem_still_blocks_wifi(self):
        self.assertEqual(blocked("lte", "WiFi", LINKS[:1]), {"wlan0"})

    def test_wifi_active_blocks_lte(self):
        for mode in ("auto", "wifi"):
            self.assertEqual(blocked(mode, "WiFi"), {"enx1"})

    def test_auto_fallback_blocks_nothing(self):
        self.assertEqual(blocked("auto", "LTE"), set())


if __name__ == "__main__":
    unittest.main()
