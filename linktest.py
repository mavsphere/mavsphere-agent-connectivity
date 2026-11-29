"""LTE link test: signal readings, idle ping, then upload at rising rates while pinging.

quick: signal and idle ping only (about 15 s, almost no data). Use it to compare antenna positions.
full:  also uploads at rising CAKE rates and stops at the first one that makes ping climb. That is
       the point where packets start queueing in the modem or mobile network, which is what delays
       video. From it, a CAKE rate and a video bitrate are suggested.

Nothing is changed by a test: CAKE is put back afterwards, and the suggestions are only applied
when asked for.
"""
import os
import re
import tempfile
import threading
import time
import json
import subprocess

import conn_common as cc
from modem import at_command
from conn_common import run_rc

HISTORY = 12


class Stop(Exception):
    """The test cannot continue; the message is shown to the user."""


def log(msg):
    print(msg, flush=True)


def median(values):
    v = sorted(values)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def parse_servingcell(text):
    """AT+QENG="servingcell" reply on LTE -> {band, rsrp, rsrq, rssi}, else None."""
    for line in text.splitlines():
        if not line.strip().startswith("+QENG:"):
            continue
        p = [x.strip().strip('"') for x in line.split(":", 1)[1].split(",")]
        if len(p) < 16 or p[0] != "servingcell" or p[2] != "LTE":
            continue
        try:
            return {"band": int(p[9]), "rsrp": int(p[13]), "rsrq": int(p[14]), "rssi": int(p[15])}
        except ValueError:
            return None
    return None


def rate_signal(rsrp):
    if rsrp is None:
        return "unknown"
    return "good" if rsrp >= -90 else "fair" if rsrp >= -100 else "weak" if rsrp >= -110 else "very weak"


def parse_ping(text):
    m = re.search(r"time=([\d.]+) ms", text)
    return float(m.group(1)) if m else None


def recommend(best_kbit, cfg):
    """From the highest rate that kept ping low: what to set."""
    if not best_kbit:
        return {"cake_kbit": None, "video_kbps": None, "video": None}
    cake = int(best_kbit * cfg["headroom"] // 10 * 10)
    video = int(cake * cfg["video_share"] // 10 * 10)
    if video < 100:                      # the agent's lowest LTE bitrate
        return {"cake_kbit": cake, "video_kbps": None, "video": None}
    video = min(video, 2000)
    w, h, fps = (320, 240, 10) if video < 200 else (320, 240, 15) if video < 600 else (640, 480, 15)
    return {"cake_kbit": cake, "video_kbps": video, "video": {"width": w, "height": h, "fps": fps}}


class LinkTester:
    def __init__(self, cfg, shaper, get_state):
        self.cfg = cfg
        self.t = cfg["linktest"]
        self.shaper = shaper
        self.get_state = get_state
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.thread = None
        self.current = None                      # the test running now
        saved = cc.read_json(cc.LINKTEST_FILE) or {}
        self.history = saved.get("history", [])

    # ---- things that touch the system (replaced in tests) -------------
    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        if self.cancel.wait(seconds):
            raise Stop("Cancelled.")

    def read_radio(self):
        port = self.cfg["lte"].get("modem_at_port", "")
        return parse_servingcell(at_command(port, 'AT+QENG="servingcell"')) if port else None

    def ping(self, iface):
        rc, out = run_rc("ping", "-n", "-c", "1", "-W", "3", "-I", iface, self.t["ping_host"], timeout=6)
        return parse_ping(out) if rc == 0 else None

    def tx_bytes(self, iface):
        try:
            with open(f"/sys/class/net/{iface}/statistics/tx_bytes") as f:
                return int(f.read())
        except (OSError, ValueError):
            raise Stop("The LTE interface disappeared.")

    def set_cake(self, iface, kbit):
        rc, out = run_rc("tc", "qdisc", "replace", "dev", iface, "root", "cake", "bandwidth",
                         f"{kbit}kbit", *self.cfg["lte"]["shaping"]["options"].split())
        if rc != 0:
            raise Stop(f"Could not set CAKE (is sch_cake installed?): {out.strip()[:120]}")

    def start_upload(self, iface, size, seconds):
        """Returns an object with poll() and stop()."""
        fd, path = tempfile.mkstemp(prefix="linktest-")
        with os.fdopen(fd, "wb") as f:
            f.write(os.urandom(size))
        proc = subprocess.Popen(
            ["curl", "-s", "-o", "/dev/null", "--interface", iface, "--max-time", str(seconds),
             "-X", "POST", "-H", "Content-Type: application/octet-stream",
             "--data-binary", "@" + path, self.cfg["lte"]["speedtest"]["url"]],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        class Upload:
            def poll(self):
                return proc.poll()

            def stop(self):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if os.path.exists(path):
                    os.unlink(path)
        return Upload()

    # ---- control ------------------------------------------------------
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def _lte(self):
        s = self.get_state() or {}
        return s, (s.get("lte") or {})

    def start(self, kind, label=""):
        """Returns None if started, else why not."""
        if kind not in ("quick", "full"):
            return "Unknown test."
        with self.lock:
            if self.running():
                return "A test is already running."
            state, lte = self._lte()
            if not lte.get("present") or not lte.get("iface"):
                return "No LTE link found."
            if state.get("link_mode") == "wifi":
                return "LTE is switched off in WIFI mode. Choose AUTO or LTE first."
            if lte.get("test") == "testing":
                return "A speed test is running. Wait for it to finish."
            if lte.get("tx_kbps", 0) > self.t["busy_kbit"]:
                return "LTE is busy sending. Stop the video first."
            self.cancel.clear()
            self.current = {"kind": kind, "label": str(label)[:40], "started": time.time(), "phase": "starting",
                            "radio": None, "idle": None, "steps": [], "data_mb": 0.0, "error": None,
                            "recommend": None}
            self.shaper.hold = True              # the controller leaves CAKE alone meanwhile
            self.thread = threading.Thread(target=self._run, args=(lte["iface"],), daemon=True)
            self.thread.start()
        return None

    def stop(self):
        self.cancel.set()

    def info(self):
        with self.lock:
            return {"running": self.running(),
                    "current": json.loads(json.dumps(self.current)),
                    "history": list(self.history),
                    "cake": {"setting": cc.read_cake_setting(), "applied": self.shaper.applied[1]
                             if self.shaper.applied else None, "auto": self.shaper.auto_kbit()}}

    def latest_full(self):
        return next((r for r in self.history if r["kind"] == "full" and not r["error"]), None)

    def _set(self, **kw):
        with self.lock:
            self.current.update(kw)

    # ---- the test -----------------------------------------------------
    def _run(self, iface):
        try:
            self._radio()
            idle = self._idle(iface)
            if self.current["kind"] == "full":
                self._steps(iface, idle)
        except Stop as e:
            self._set(error=str(e))
        except Exception as e:
            self._set(error=f"Test failed: {e!r}"[:200])
        finally:
            if self.current["kind"] == "full":
                run_rc("tc", "qdisc", "del", "dev", iface, "root")
                self.shaper.applied = None       # the controller installs its own rate again
            self.shaper.hold = False
            with self.lock:
                self.current["phase"] = "done"
                self.history = ([dict(self.current)] + self.history)[:HISTORY]
                try:
                    cc.write_atomic(cc.LINKTEST_FILE, json.dumps({"history": self.history}))
                except OSError as e:
                    log(f"[linktest] cannot save: {e}")
            c = self.current
            log(f"[linktest] {c['kind']} done: {c['error'] or c['recommend'] or c['idle']}")

    def _radio(self):
        self._set(phase="reading signal")
        got = []
        for _ in range(self.t["radio_samples"]):
            r = self.read_radio()
            if r:
                got.append(r)
            self.sleep(1)
        if not got:
            return                               # not a Quectel modem, or not on 4G: carry on
        rsrp = [r["rsrp"] for r in got]
        self._set(radio={"band": got[-1]["band"], "rsrp": int(median(rsrp)), "rsrp_min": min(rsrp),
                         "rsrp_max": max(rsrp), "rsrq": int(median([r["rsrq"] for r in got])),
                         "rating": rate_signal(median(rsrp))})

    def _idle(self, iface):
        self._set(phase="idle ping")
        got, n = [], self.t["idle_pings"]
        for _ in range(n):
            ms = self.ping(iface)
            if ms is not None:
                got.append(ms)
            self.sleep(0.5)
        loss = round(100 * (n - len(got)) / n)
        med = median(got)
        self._set(idle={"ms": round(med) if got else None, "max_ms": round(max(got)) if got else None,
                        "loss_pct": loss})
        if self.current["kind"] == "full":
            if not got:
                raise Stop("No ping replies over LTE.")
            if med > self.t["max_idle_ms"]:
                raise Stop(f"Ping is {med / 1000:.1f} s with nothing being tested. Something is still "
                           "sending, or the link is stalled. Stop the video, wait, and try again.")
        return med

    def _steps(self, iface, idle):
        limit = idle + self.t["extra_ms"]
        seconds = self.t["step_seconds"]
        best = None
        for rate in self.t["rates_kbit"]:
            self._set(phase=f"upload at {rate} kbit/s")
            self.set_cake(iface, rate)
            step = self._one_step(iface, rate, seconds, limit)
            with self.lock:
                self.current["steps"].append(step)
                self.current["data_mb"] = round(self.current["data_mb"] + step["data_mb"], 2)
            if step["result"] == "ok":
                # Count only what really went out if that fell well short of the rate asked for.
                got = rate if step["sent_kbit"] >= rate * 0.85 else step["sent_kbit"]
                best = max(best or 0, got)
                continue
            if step["result"] == "link limit":   # latency stayed low but the rate was not reached
                best = max(best or 0, step["sent_kbit"])
            break
        self._set(recommend=recommend(best, self.t))
        self._drain(iface, limit)

    def _one_step(self, iface, rate, seconds, limit):
        up = self.start_upload(iface, int(rate * 125 * seconds), seconds)
        pings, lost, bad_run = [], 0, 0
        began = self.now()
        mark = None                              # (time, bytes) once TCP has got going
        try:
            while self.now() - began < seconds:
                if mark is None and self.now() - began >= self.t["warmup_seconds"]:
                    mark = (self.now(), self.tx_bytes(iface))
                ms = self.ping(iface)
                if ms is None:
                    lost += 1
                else:
                    pings.append(ms)
                bad_run = bad_run + 1 if ms is None or ms > max(2000, 3 * limit) else 0
                if bad_run >= 3:
                    break                        # do not keep filling a queue that is already deep
                if up.poll() is not None:
                    break
                self.sleep(0.5)
            end, sent = self.now(), self.tx_bytes(iface)
            code = up.poll()
        finally:
            up.stop()
        if code not in (None, 0, 28) and end - began < self.t["warmup_seconds"]:
            raise Stop("Could not upload to the test server over LTE.")
        kbit = int((sent - mark[1]) * 8 / 1000 / (end - mark[0])) if mark and end > mark[0] + 1 else 0
        total = len(pings) + lost
        med = median(pings)
        loss = round(100 * lost / total) if total else 100
        if bad_run >= 3 or med is None or med > limit or loss > self.t["max_loss_pct"]:
            result = "queueing"
        elif kbit < rate * 0.7:
            result = "link limit"
        else:
            result = "ok"
        return {"rate_kbit": rate, "sent_kbit": kbit, "ping_ms": round(med) if med is not None else None,
                "loss_pct": loss, "result": result, "data_mb": round(rate * 125 * (end - began) / 1e6, 2)}

    def _drain(self, iface, limit):
        """Wait for any queue we made to empty, so the vehicle is not left with a delayed link."""
        self._set(phase="waiting for the link to settle")
        began, good = self.now(), 0
        while self.now() - began < self.t["drain_seconds"]:
            ms = self.ping(iface)
            good = good + 1 if ms is not None and ms <= limit else 0
            if good >= 3:
                return
            self.sleep(1)
        raise Stop("The link was still slow after the test. Wait a while before driving.")
