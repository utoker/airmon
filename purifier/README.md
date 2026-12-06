# purifier

ESPHome firmware for the two purifier fan controllers (CLAUDE.md, Phase 6).
Both boards run the same logic. The ESP32 drives the fans (PWM on GPIO26)
and follows the airmon server: every 30 s it fetches a target duty and ramps
toward it, at most 10 points per poll. After 4 failed polls in a row (~2 min)
it ramps toward a fixed 40% fallback instead. It boots at 40% and holds that
until the first good poll. It also reads the head fan's tach (GPIO33,
internal pull-up) and reports fan RPM.

| File | Holds |
| --- | --- |
| `common.yaml` | Everything both purifiers share: pins, poll, ramp, fallback, tach |
| `purifier-a.yaml` | Purifier A's name, target URL, fallback hotspot name and API key |
| `purifier-b.yaml` | The same four for purifier B |

Each purifier's file pulls in `common.yaml` as an ESPHome package. Change
shared behavior there, never in one purifier's file, so A and B can't drift
apart; then install on both.

Home Assistant is optional: `common.yaml` sets the API's `reboot_timeout` to
`0s`, so a board that nothing connects to doesn't reboot every 15 min.

All commands run from this directory.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp secrets.example.yaml secrets.yaml   # then fill it in
```

Both purifiers share the Wi-Fi, OTA and fallback-hotspot secrets. Each has its
own API key: `api_encryption_key` is B's, `api_encryption_key_a` is A's.

## Compile

```bash
.venv/bin/esphome compile purifier-a.yaml
.venv/bin/esphome compile purifier-b.yaml
```

The first compile downloads the ESP-IDF toolchain and takes several minutes.
Output lands in `.esphome/build/purifier-a/build/` (or `purifier-b`):
- `firmware.ota.bin`: what an over-the-air install sends.
- `firmware.factory.bin`: full image for a USB flash through
  [web.esphome.io](https://web.esphome.io) -> Install. Needed for A's first
  install, or if Wi-Fi updates stop working.

## First install over USB (purifier A)

A's ESP32 has never run ESPHome, so its first install goes over USB from the
Windows PC. After that, updates go over Wi-Fi.

On its board, A's ESP32 gets 5 V from the EY9, which runs off the fans' 12 V
adapter. So it comes off the board before it touches a PC (CLAUDE.md 6.2).

1. Compile `purifier-a.yaml`, then copy the image to Windows:
   ```bash
   cp .esphome/build/purifier-a/build/firmware.factory.bin /mnt/c/Users/<you>/Downloads/purifier-a.factory.bin
   ```
2. Unplug A's 12 V adapter. Take a photo of the ESP32 so you know which way
   round it sits, then lift it out of its header sockets.
3. Connect the bare ESP32 to the PC with a micro-USB cable. Some cables only
   charge; if no port shows up in step 4, try another.
4. In Chrome, open [web.esphome.io](https://web.esphome.io), click
   **Connect**, and pick the CP210x port. If only COM1 is listed, the CP210x
   driver is missing (CLAUDE.md 6.5).
5. Click **Install** (not "Prepare for first use"), choose
   `purifier-a.factory.bin`, and wait for it to finish.
6. Unplug the USB cable. Put the ESP32 back on its board the same way round
   as in the photo: turned around, the EY9's 5 V lands on a 3.3 V pin and can
   kill the ESP32. Then plug in A's 12 V adapter.

It should join Wi-Fi as `purifier-a` within a minute. Find its IP as below
and open `http://<ip>/`.

If Wi-Fi updates ever stop working on B, the same steps apply with
`purifier-b`'s image; unplug B's USB charger and 12 V adapter first.

## Install over Wi-Fi

```bash
.venv/bin/esphome run purifier-a.yaml --device <ip>   # or purifier-b.yaml
```

Use the IP, not `purifier-a.local`: mDNS often doesn't resolve from WSL. To
find the IP, ask the Pi:

```bash
ssh airmon getent hosts purifier-a.local   # or purifier-b.local
```

## Test the fans

Open `http://<ip>/` in a browser on the home network. The **Fans** row has an
on/off toggle and a speed slider (1-100%). The fans stop below 5%.

The page also shows **Control** (`server` while polls succeed, `fallback`
before the first good poll and after 4 failures in a row) and **Target %**
(the duty the fans are ramping toward), and **Fan RPM** (the head fan's
speed, updated every 10 s; roughly 400-2500 RPM, 0 when the fans are stopped).

**Manual changes don't stick.** The next poll, within 30 s, ramps the fans
from wherever you left them back toward the target, and that includes turning
them off. To hold a speed by hand, add `interval: !remove` to that purifier's
file and install it: that drops the poll and keeps everything else.

## Logs

```bash
.venv/bin/esphome logs purifier-a.yaml --device <ip>   # or purifier-b.yaml
```

## Recovery

If the board can't join Wi-Fi for 90 s, it opens a hotspot named
`Purifier-A Fallback` or `Purifier-B Fallback` (password:
`fallback_ap_password` in `secrets.yaml`). Join it from a phone; the captive
portal at 192.168.4.1 lets you enter new Wi-Fi credentials or upload a
firmware `.bin`.
