# Mobile data (LTE) tests

Run these where the LTE signal is better. Allow about 30 minutes.

## Safety and data use
- Put the vehicle on blocks, wheels or tracks off the ground, for every test that changes link.
- Link changes interrupt control, so expect the flight controller to go to HOLD. Leave the failsafes enabled.
- Each speed test uploads about 3 MB. Video at 150 kbit/s uses at least 1.1 MB a minute, plus overheads.

## Before you start
- Take a phone or laptop with its own internet connection, to watch the video on mavsphere.com.
- Without home WiFi you cannot SSH in or open the Pi's pages. Use the screens, and read the logs later.
- After 150 s without WiFi the Pi starts its setup hotspot. This is expected. LTE carries on, and joining the
  hotspot gives you the agent page (`http://10.42.0.1:8090`).
- Note the time you start each test, so you can find it in the logs.

## Results

| # | Time | Place | Signal (dBm) | Upload (kbit/s) | Result / notes |
|---|------|-------|--------------|-----------------|----------------|
| 1 |      |       |              |                 |                |
| 2 |      |       |              |                 |                |
| 3 |      |       |              |                 |                |

## 1. Signal
Wait one minute after arriving. Record dBm and bars from the OLED or the TFT Network page.
As a rough guide: above -75 is good, -75 to -90 is usable, below -90 is weak.

## 2. Upload speed
With no video running, run it three times, a minute apart, from the web page (port 8091) or:

    sudo mavsphere-conn speedtest

Record all three. Large differences mean the link itself is unstable. If you have no access to the Pi there,
use the figure on the TFT Network page.

## 3. Video over LTE
Away from home WiFi (or with the router off), start video and watch for 3 minutes.
- Time from pressing start to the first picture.
- Number of freezes, and whether it recovered by itself.
- Delay: point the camera at a running stopwatch and compare it with the browser.
- The OLED upload graph: is it steady, and how close is it to the CAKE limit?

## 4. Stop and start
Stop and start the video three times, 20 s apart. Record how many attempts worked.

## 5. Control
With video running, test steering and throttle (vehicle off the ground). Note the delay and any HOLD.

## 6. WiFi to LTE and back
At home, with video running, turn the router's WiFi off. Record how long until video works again (restarting
it if needed). Turn WiFi back on and record the same. The agent restarts are at least 90 s apart.

## 7. Check video really uses the right link (needs SSH, so run at home)
While video is playing:

    snap() { for i in /sys/class/net/*; do echo "${i##*/} $(cat $i/statistics/tx_bytes)"; done | sort; }
    snap > /tmp/a; sleep 10; snap > /tmp/b
    join /tmp/a /tmp/b | awk '{print $1, int(($3-$2)*8/10000), "kbit/s"}'

In AUTO with WiFi up, nearly all of it should be on `wlan0`. In LTE mode with WiFi still up, video may still
use WiFi, so only trust LTE results taken with WiFi off or out of range.

## Afterwards: collect the logs
Back on WiFi (adjust the start time):

    sudo journalctl -u mavsphere-connectivity --since "14:00" > ~/lte-conn.log
    sudo docker logs --since 2h mavsphere-agent 2>&1 | sed -E 's#(turns?://)[^@" ]*@#\1REDACTED@#g' > ~/lte-agent.log

A link change or reboot does not clear the first log. The agent log is lost if the agent container is
recreated, so collect it before restarting the agent service. Check both files for passwords or tokens before
sharing them.
