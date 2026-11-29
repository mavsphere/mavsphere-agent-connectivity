"""Shared helpers for the MavSphere connectivity controller and its OLED display."""
import json
import os
import subprocess

CONFIG_PATH = os.environ.get("MAVSPHERE_CONN_CONFIG", "/etc/mavsphere-connectivity/config.json")
STATE_DIR = os.environ.get("MAVSPHERE_CONN_STATE_DIR", "/run/mavsphere-connectivity")
STATE_FILE = os.path.join(STATE_DIR, "state.json")        # public: safe for other services to read
SECRETS_FILE = os.path.join(STATE_DIR, "hotspot.json")     # private (0600): hotspot password
DATA_DIR = os.environ.get("MAVSPHERE_CONN_DATA_DIR", "/var/lib/mavsphere-connectivity")
MODE_FILE = os.path.join(DATA_DIR, "mode")                 # auto | wifi | lte (survives reboots)
SCREEN_FILE = os.path.join(STATE_DIR, "screen")            # time of the last "next screen" button press
BUTTON_FILE = os.path.join(STATE_DIR, "button")            # what a held button is doing, for the TFT
SPEED_FILE = os.path.join(DATA_DIR, "lte_speed.json")      # last LTE upload measurement + data used
REQUEST_FILE = os.path.join(DATA_DIR, "request")           # one request per line: speedtest | hotspot | shutdown
USAGE_FILE = os.path.join(DATA_DIR, "lte_usage.json")      # today's LTE data use
CAKE_FILE = os.path.join(DATA_DIR, "cake")                 # fixed CAKE rate in kbit/s; absent = automatic
LINKTEST_FILE = os.path.join(DATA_DIR, "linktest.json")    # recent link test results
UI_PASSWORD_FILE = os.environ.get("MAVSPHERE_CONN_UI_PASSWORD", "/etc/mavsphere-connectivity/ui_password")

DEFAULTS = {
    "agent_ui_port": 8090,
    "wifi_iface": "wlan0",
    # Interface-name prefixes treated as LTE. Edit if your modem shows up differently.
    "lte_prefixes": ["ww", "usb", "ppp", "rmnet", "enx"],
    "ignore_prefixes": ["lo", "docker", "veth", "br-", "virbr", "tailscale"],
    # Which link carries traffic. auto = WiFi preferred, LTE as fallback.
    "link": {
        "wifi_metric": 600,
        "lte_metric": 700,
        "forced_lte_metric": 50,   # used in "lte" mode so LTE beats WiFi
        "block_media_on_lte": True,  # keep video off LTE while WiFi/Ethernet is active
    },
    # LTE upload measurement + CAKE traffic shaping on the LTE interface.
    "lte": {
        "shaping": {
            "enabled": True,
            "when": "active",      # "active" = only while LTE carries traffic, "up" = whenever LTE is up
            "share": 0.85,         # shape to this fraction of the measured upload speed
            "min_kbit": 300,
            "max_kbit": 20000,
            "fallback_kbit": 2000, # used until the first measurement succeeds
            "options": "besteffort",
        },
        "speedtest": {
            "enabled": True,
            "auto_on_lte": False,  # True: also test by itself while LTE is the active link
            "url": "https://speed.cloudflare.com/__up",
            "bytes": 3000000,      # data used per test (upload)
            "max_seconds": 25,
            "retest_minutes": 30,  # while LTE is the active link
            "daily_mb_cap": 60,    # stop automatic tests after this much test upload per day
            "busy_kbit": 60,       # skip automatic tests while the link is already sending this much (a stream)
        },
        "video_share": 0.25,       # recommended_video_kbps = measured upload x this
        "modem_at_port": "/dev/ttyUSB2",   # EC25 AT port, for signal strength ("" to disable)
        "signal_poll_seconds": 20,
    },
    # Link test run from the agent page: ping while uploading at rising rates.
    "linktest": {
        "ping_host": "1.1.1.1",
        "rates_kbit": [100, 150, 200, 300, 450, 700, 1000, 1500, 2500, 4000],
        "step_seconds": 12,
        "warmup_seconds": 3,
        "radio_samples": 5,
        "idle_pings": 10,
        "max_idle_ms": 1500,       # do not start uploading if ping is already this high
        "extra_ms": 300,           # a rate passes if ping stays within this of the idle ping
        "max_loss_pct": 20,
        "drain_seconds": 60,
        "busy_kbit": 60,           # refuse to test while LTE is sending this much
        "headroom": 0.9,           # suggested CAKE = best passing rate x this
        "video_share": 0.6,        # suggested video bitrate = suggested CAKE x this
    },
    "hotspot": {
        "enabled": True,
        "grace_seconds": 150,    # no wifi for this long -> start the setup hotspot (slow boots need time)
        "retry_seconds": 300,    # hotspot idle (no clients) this long -> stop and retry home wifi
        "ssid": "",              # empty = "<hostname>-setup"
        "password": "mav12345",  # fixed WPA2 key (8-63 chars); empty = a new random one each time
        "profile": "mav-hotspot",
    },
    # 0.96" I2C OLED: LTE signal + data use, alternating with a live upload graph.
    "oled": {
        "enabled": True,
        "i2c_bus": 1,
        "i2c_address": 60,       # 0x3C
        "rotate_180": False,
        "controller": "ssd1306",  # or "ssd1309" for 2.42" modules
        "page_seconds": 5,
    },
    # Web page for choosing the link, running a speed test, WiFi setup (needs the password
    # from `sudo mavsphere-conn ui-password`).
    "ui": {
        "enabled": True,
        "port": 8091,
        "bind": "0.0.0.0",
    },
    # Momentary push button to ground. Short press: next TFT screen. Hold long_seconds and release: cycle
    # auto -> lte -> wifi. Hold hotspot_seconds and release: setup hotspot. Hold shutdown_seconds: shut
    # down after a countdown that another press cancels.
    "button": {
        "enabled": True,
        "pin": 17,               # GPIO17 (pin 11); wire the other side to GND (pin 9)
        "long_seconds": 3.0,
        "hotspot_seconds": 8.0,
        "shutdown_seconds": 15.0,
        "shutdown_countdown_seconds": 5.0,
    },
    # After the active link changes (WiFi <-> LTE) the agent's old connections are dead.
    # Restarting its container makes it reconnect straight away instead of waiting for timeouts.
    "agent": {
        "restart_on_egress_change": True,
        "container": "mavsphere-agent",
        "settle_seconds": 8,
        "min_interval_seconds": 90,         # on its own, to WiFi; a mode change by hand never waits
        "min_interval_lte_seconds": 20,     # on its own, to LTE
        # Tell the agent which link carries traffic ("lte" or "wifi"), through its own API. The agent
        # picks the matching video settings, which are set on its settings page. Nothing else is changed.
        "report_link": True,
        "api": "http://127.0.0.1:8090",
    },
    # 1.8" ST7735S SPI colour TFT: connectivity + flight-controller status on one screen.
    "tft": {
        "enabled": True,
        "spi_bus": 0,
        "spi_device": 0,         # CE0 = GPIO8 (pin 24)
        "speed_hz": 16000000,
        "dc_pin": 25,            # GPIO25 (pin 22), BCM numbering
        "rst_pin": 24,           # GPIO24 (pin 18)
        "blk_pin": None,         # backlight GPIO, or null if BLK is wired to 3.3V
        "width": 128,
        "height": 160,
        "rotation": 90,          # 0/90/180/270. 90 = landscape (160x128)
        "col_offset": 0,         # shift if you see a stripe/noise on one edge (try 2 / 1, or 26 / 1)
        "row_offset": 0,
        "bgr": False,            # flip if red and blue are swapped
        "invert": False,         # flip if colours look like a negative
        "page_seconds": 10,          # time on each screen while rotating
        "manual_hold_seconds": 30,   # time a screen chosen with the button stays up
        "setup_seconds": 6,
        "udp_listen": "127.0.0.1:14601",
        "alert_hold_seconds": 60,
        "link_timeout_seconds": 5,
    },
    # Optional second OLED showing flight-controller status. Needs MAVProxy's
    # spare output (--out=udp:127.0.0.1:14601). Off by default.
    "fc_display": {
        "enabled": False,
        "i2c_bus": 1,
        "i2c_address": 61,       # 0x3D, so it can sit next to the 0x3C display
        "rotate_180": False,
        "controller": "ssd1306",  # or "ssd1309" for 2.42" modules
        "udp_listen": "127.0.0.1:14601",
        "alert_hold_seconds": 60,
        "link_timeout_seconds": 5,
    },
}


def _merge(base, user):
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v


def load_config(path=CONFIG_PATH):
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(path) as f:
            user = json.load(f)
    except (OSError, ValueError):
        return cfg
    _merge(cfg, user)
    return cfg


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_atomic(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def add_request(name):
    """Ask the controller to do something (speedtest | hotspot | shutdown). Safe to call from any process."""
    os.makedirs(DATA_DIR, exist_ok=True)
    fd = os.open(REQUEST_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    with os.fdopen(fd, "a") as f:
        f.write(name + "\n")


def pop_requests():
    """Return the set of pending request names and clear them."""
    work = REQUEST_FILE + ".work"
    try:
        os.replace(REQUEST_FILE, work)
        with open(work) as f:
            names = {line.strip() for line in f if line.strip()}
        os.unlink(work)
        return names
    except OSError:
        return set()


def read_cake_setting():
    """The fixed CAKE rate chosen by hand, in kbit/s, or None for automatic."""
    try:
        with open(CAKE_FILE) as f:
            v = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return v if 80 <= v <= 100000 else None


def write_cake_setting(kbit):
    if kbit is None:
        try:
            os.unlink(CAKE_FILE)
        except FileNotFoundError:
            pass
    else:
        write_atomic(CAKE_FILE, f"{int(kbit)}\n")


def run_rc(*args, timeout=20):
    """Run a command; return (returncode, combined output). Never raises."""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # missing binary, timeout, ...
        return 127, str(e)


def run(*args, timeout=20):
    rc, out = run_rc(*args, timeout=timeout)
    return out if rc == 0 else ""


def label_for(cfg, iface):
    if iface.startswith("wl"):
        return "WiFi"
    if iface.startswith(tuple(cfg["lte_prefixes"])):
        return "LTE"
    if iface.startswith(("eth", "en")):
        return "Eth"
    return iface
