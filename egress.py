"""Restart the agent's container when the link carrying traffic changes (WiFi <-> LTE).

Connections opened over the old link are dead after a switch (their source address is gone),
and waiting for them to time out can take minutes. A restart reconnects straight away.
No restart happens when the link drops and the same one returns. Restarts for link changes that happen
on their own are spaced out: a switch to WiFi waits until min_interval_seconds after the last restart, a
switch to LTE only min_interval_lte_seconds, because full-size video on mobile data is the worse mistake.
A change that arrives sooner is delayed, not dropped. A change made by hand (mode button or web page) does
not wait.

Before restarting, the agent is told which link is in use ("lte" or "wifi") so that it can pick the
matching video settings. Its settings themselves are never changed here. At startup the agent is
restarted only if it had the wrong link. A report that fails (for example because the agent is still
starting) is retried until it succeeds.
"""
import json
import threading
import time
import urllib.request

from conn_common import run_rc


RETRY_SECONDS = 15              # between attempts when the agent's API did not answer


MANUAL_SECONDS = 45             # a link change this soon after a mode change was asked for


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
        self.reported = None        # link the agent last confirmed: "lte" or "wifi"
        self.pending = None         # link label the agent still has to be told about
        self.last_try = 0.0
        self.deferred = None        # link change already logged as delayed
        self.mode = None            # auto | wifi | lte, as last seen
        self.manual_until = 0.0

    # ---- which link, for the agent's video settings -----------------
    def link_name(self, label):
        """What to tell the agent, or None to leave it alone."""
        if not self.c.get("report_link", True) or not label:
            return None
        return "lte" if label == "LTE" else "wifi"

    def report_link(self, label):
        """Store the link in the agent's config.
        Returns True if it changed, False if nothing needed doing, None if it failed."""
        want = self.link_name(label)
        if want is None:
            return False
        url = self.c["api"].rstrip("/") + "/api/config"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                conf = json.load(r)
            if conf.get("networkLink") == want:
                self.reported = want
                return False
            conf.pop("_revision", None)
            conf["networkLink"] = want
            req = urllib.request.Request(
                url, data=json.dumps(conf).encode(), method="PUT",
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception as e:
            log(f"[agent] could not tell the agent it is on {label}: {e}")
            return None
        self.reported = want
        log(f"[agent] told the agent the link is {want}")
        return True

    def step(self, now, iface, label=None, mode=None):
        """Call every loop with the current egress interface (or None). Returns True if it restarted."""
        if not self.c["restart_on_egress_change"]:
            return False
        busy = self.thread is not None and self.thread.is_alive()
        if mode is not None and mode != self.mode:
            if self.mode is not None:       # not the first look after starting
                self.manual_until = now + MANUAL_SECONDS
            self.mode = mode
        if iface is None or iface == self.stable:
            self.candidate = self.deferred = None
            if (iface is not None and self.pending == label and not busy
                    and now - self.last_try >= RETRY_SECONDS):
                self._start(now, label, True)       # restarts only if the link was wrong
                return True
            return False
        if iface != self.candidate:
            self.candidate, self.candidate_since = iface, now
            return False
        if now - self.candidate_since < self.c["settle_seconds"] or busy:
            return False
        previous = self.stable
        by_hand = now < self.manual_until
        gap = 0 if by_hand else self.c["min_interval_lte_seconds" if label == "LTE" else "min_interval_seconds"]
        if previous is not None and now - self.last_restart < gap:
            if self.deferred != iface:
                self.deferred = iface
                log(f"[agent] link changed {previous} -> {iface}, restart delayed (too soon after the last one)")
            return False                            # keep the candidate and try again later
        self.stable, self.candidate, self.deferred, self.pending = iface, None, None, None
        if previous is None:        # first link seen since the controller started:
            if self.link_name(label):                   # restart only if the agent had it wrong
                self.last_reason = f"video settings for {label}"
                self._start(now, label, True)
                return True
            return False
        self.last_restart, self.manual_until = now, 0.0
        self.last_reason = f"link changed {previous} -> {iface}" + (" (mode changed by hand)" if by_hand else "")
        log(f"[agent] {self.last_reason}: restarting {self.c['container']}")
        self._start(now, label, False)
        return True

    def _start(self, now, label, only_if_changed):
        self.last_try = now
        self.thread = threading.Thread(target=self._restart, args=(label, only_if_changed), daemon=True)
        self.thread.start()

    def _restart(self, label=None, only_if_changed=False):
        changed = self.report_link(label)
        self.pending = label if changed is None else None
        if only_if_changed and not changed:
            return
        rc, out = self.run("docker", "restart", self.c["container"], timeout=90)
        if rc != 0:
            log(f"[agent] docker restart failed: {out.strip()[:200]}")

    def info(self):
        return {"last_restart": self.last_restart or None, "reason": self.last_reason, "link": self.reported}
