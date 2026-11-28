#!/usr/bin/env python3
"""Physical button, between the GPIO pin and GND (internal pull-up).

Short press: next TFT screen. Hold 3 s and release: cycle the link mode (auto -> lte -> wifi).
Hold 8 s and release: setup hotspot on/off. Hold 15 s: shut the Pi down after a 5 s countdown;
press again during the countdown to cancel."""
import json
import time

import conn_common as cc
from conn_common import add_request, load_config
from shaper import read_mode

CYCLE = ("auto", "lte", "wifi")

POLL = 0.02
DEBOUNCE = 0.05


class ButtonLogic:
    """Turns raw pin levels (0 = pressed) into events.

    On release: 'short', 'mode' or 'hotspot', by how long it was held. While held for shutdown_seconds:
    'countdown'. Then 'shutdown' when the countdown ends, or 'cancel' if the button is pressed first."""

    def __init__(self, mode_seconds=3.0, hotspot_seconds=8.0, shutdown_seconds=15.0, countdown_seconds=5.0):
        self.mode = mode_seconds
        self.hotspot = hotspot_seconds
        self.shutdown = shutdown_seconds
        self.countdown = countdown_seconds
        self.down_since = None          # a press that has not done anything yet
        self.shutdown_at = None         # end of the countdown, while one is running
        self.last_change = 0.0
        self.level = 1

    def update(self, level, now):
        if level != self.level and now - self.last_change >= DEBOUNCE:
            self.level, self.last_change = level, now
            if level == 0:
                if self.shutdown_at is not None:
                    self.shutdown_at = None
                    return "cancel"
                self.down_since = now
                return None
            started, self.down_since = self.down_since, None
            if started is None:
                return None
            held = now - started
            return "hotspot" if held >= self.hotspot else "mode" if held >= self.mode else "short"
        if self.down_since is not None and self.level == 0 and now - self.down_since >= self.shutdown:
            self.down_since = None
            self.shutdown_at = now + self.countdown
            return "countdown"
        if self.shutdown_at is not None and now >= self.shutdown_at:
            self.shutdown_at = None
            return "shutdown"
        return None


def next_mode(current):
    return CYCLE[(CYCLE.index(current) + 1) % len(CYCLE)] if current in CYCLE else "auto"


def show(**status):
    """Tell the TFT what the button is doing (an empty status clears it)."""
    cc.write_atomic(cc.BUTTON_FILE, json.dumps(status) + "\n")


def handle(event):
    if event == "short":
        cc.write_atomic(cc.SCREEN_FILE, f"{time.time()}\n")
        print("[button] short press: next screen", flush=True)
    elif event == "mode":
        new = next_mode(read_mode())
        cc.write_atomic(cc.MODE_FILE, new + "\n")
        print(f"[button] held: mode -> {new}", flush=True)
    elif event == "hotspot":
        add_request("hotspot")
        print("[button] held: hotspot toggle requested", flush=True)
    elif event == "countdown":
        print("[button] held: shutdown countdown started", flush=True)
    elif event == "cancel":
        print("[button] shutdown cancelled", flush=True)
    elif event == "shutdown":
        add_request("shutdown")
        print("[button] shutdown requested", flush=True)


def main():
    cfg = load_config()["button"]
    if not cfg["enabled"]:
        return
    import lgpio
    h = None
    for chip in (0, 4):
        try:
            h = lgpio.gpiochip_open(chip)
            break
        except Exception:
            continue
    if h is None:
        raise SystemExit("cannot open a gpiochip")
    lgpio.gpio_claim_input(h, cfg["pin"], lgpio.SET_PULL_UP)
    logic = ButtonLogic(cfg["long_seconds"], cfg["hotspot_seconds"], cfg["shutdown_seconds"],
                        cfg["shutdown_countdown_seconds"])
    print(f"[button] watching GPIO{cfg['pin']}", flush=True)
    show()
    shown = None
    while True:
        now = time.monotonic()
        event = logic.update(lgpio.gpio_read(h, cfg["pin"]), now)
        if event:
            handle(event)
        current = (logic.down_since, logic.shutdown_at)
        if event == "shutdown":
            show(shutting_down=time.time())
            shown = current
        elif current != shown:
            wall = time.time() - now        # the screen runs in another process, so give it clock times
            if logic.shutdown_at is not None:
                show(shutdown_at=logic.shutdown_at + wall)
            elif logic.down_since is not None:
                show(held_since=logic.down_since + wall)
            else:
                show()
            shown = current
        time.sleep(POLL)


if __name__ == "__main__":
    main()
