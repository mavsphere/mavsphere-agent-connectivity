"""Restart the agent's container when the link carrying traffic changes (WiFi <-> LTE).

Connections opened over the old link are dead after a switch (their source address is gone),
and waiting for them to time out can take minutes. A restart reconnects straight away.
No restart happens when the link drops and the same one returns, and restarts for link changes are
at least min_interval_seconds apart: a change that arrives sooner is delayed, not dropped. At startup
the agent is restarted only if its video bitrate is wrong. A bitrate update that fails (for example
because the agent is still starting) is retried until it succeeds.
"""
import json
import threading
import time
import urllib.request

from conn_common import run_rc


RETRY_SECONDS = 15              # between attempts when the agent's API did not answer


def log(msg):
    print(msg, flush=True)


class EgressWatcher:
    def __init__(self, cfg, runner=run_rc):
        self.c = cfg["agent"]
        self.run = runner
        self.stable = None          # last settled egress iface
        self.candidate = None
        self.candidate_since = 0.0
        self.last_restart = 0.0
        self.last_reason = ""
        self.thread = None
        self.bitrate_bps = None     # what we last wrote into the agent's config
        self.pending = None         # link label whose bitrate still has to be written
        self.last_try = 0.0
        self.deferred = None        # link change already logged as delayed

    # ---- per-link video bitrate -------------------------------------
    def wanted_bps(self, label):
        b = self.c.get("bitrate", {})
        if not b.get("enabled") or label not in ("WiFi", "LTE"):
            return None
        v = int(b["lte_bps"] if label == "LTE" else b["wifi_bps"])
        return max(100_000, v)          # the agent rejects anything below 100 kbit/s

    def wanted_output(self, label):
        """The agent's videoOutput for this link. {} means full size."""
        v = self.c.get("lte_video", {})
        if label != "LTE" or not v.get("enabled"):
            return {}
        out = {"width": int(v["width"]), "height": int(v["height"]), "fps": int(v["fps"]),
               "bitrateBps": self.wanted_bps(label), "keyframeMs": int(v["keyframe_ms"])}
        if v.get("mute_audio"):
            out["muteAudio"] = True
        return out

    def apply_bitrate(self, label):
        """Write the bitrate for this link into the agent's config.
        Returns True if it changed, False if nothing needed doing, None if it failed."""
        want = self.wanted_bps(label)
        if want is None:
            return False
        url = self.c["bitrate"]["api"].rstrip("/") + "/api/config"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                conf = json.load(r)
            output = self.wanted_output(label)
            # The agent rejects start or min above max, so they have to move with it.
            start, low = min(800_000, want), min(150_000, want)
            if (conf.get("h264BitrateBps") == want and conf.get("webrtcMaxBitrateBps") == want
                    and (conf.get("videoOutput") or {}) == output
                    and (conf.get("webrtcStartBitrateBps") or 0) <= want
                    and (conf.get("webrtcMinBitrateBps") or 0) <= want):
                self.bitrate_bps = want
                return False
            conf.pop("_revision", None)
            conf["h264BitrateBps"] = want
            conf["webrtcMaxBitrateBps"] = want
            conf["webrtcStartBitrateBps"] = start
            conf["webrtcMinBitrateBps"] = low
            conf["videoOutput"] = output
            req = urllib.request.Request(
                url, data=json.dumps(conf).encode(), method="PUT",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception as e:
            log(f"[agent] could not set video bitrate for {label}: {e}")
            return None
        self.bitrate_bps = want
        log(f"[agent] video bitrate set to {want} bit/s for {label}")
        return True

    def step(self, now, iface, label=None):
        """Call every loop with the current egress interface (or None). Returns True if it restarted."""
        if not self.c["restart_on_egress_change"]:
            return False
        busy = self.thread is not None and self.thread.is_alive()
        if iface is None or iface == self.stable:
            self.candidate = self.deferred = None
            if (iface is not None and self.pending == label and not busy
                    and now - self.last_try >= RETRY_SECONDS):
                self._start(now, label, True)       # restarts only if the bitrate changes
                return True
            return False
        if iface != self.candidate:
            self.candidate, self.candidate_since = iface, now
            return False
        if now - self.candidate_since < self.c["settle_seconds"] or busy:
            return False
        previous = self.stable
        if previous is not None and now - self.last_restart < self.c["min_interval_seconds"]:
            if self.deferred != iface:
                self.deferred = iface
                log(f"[agent] link changed {previous} -> {iface}, restart delayed (too soon after the last one)")
            return False                            # keep the candidate and try again later
        self.stable, self.candidate, self.deferred, self.pending = iface, None, None, None
        if previous is None:        # first link seen since the controller started:
            if self.wanted_bps(label) is not None:      # restart only if the bitrate is wrong
                self.last_reason = f"video bitrate for {label}"
                self._start(now, label, True)
                return True
            return False
        self.last_restart = now
        self.last_reason = f"link changed {previous} -> {iface}"
        log(f"[agent] {self.last_reason}: restarting {self.c['container']}")
        self._start(now, label, False)
        return True

    def _start(self, now, label, only_if_changed):
        self.last_try = now
        self.thread = threading.Thread(target=self._restart, args=(label, only_if_changed), daemon=True)
        self.thread.start()

    def _restart(self, label=None, only_if_changed=False):
        changed = self.apply_bitrate(label)
        self.pending = label if changed is None else None
        if only_if_changed and not changed:
            return
        rc, out = self.run("docker", "restart", self.c["container"], timeout=90)
        if rc != 0:
            log(f"[agent] docker restart failed: {out.strip()[:200]}")

    def info(self):
        return {"last_restart": self.last_restart or None, "reason": self.last_reason}
