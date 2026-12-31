# PxlState

![PxlState — Live Android watts, port tests, wireless QR pairing & battery health](./banner.png)

A hardware-inspired live Android charging, USB power, and battery health dashboard — modeled after a physical bench multimeter with graph-paper strip recorders, a live power-flow diagram, port comparison tests, wireless ADB pairing (with QR code), and a plain-English battery health check.

**Live Demo:** https://tejascommits.github.io/PxlState/

## Features

- **Live Charging Speed (Watts & mA)** — real-time watts into battery, milliamps, segmented bargraph, battery voltage, temperature, and live `[W]` / `[mA]` graphs
- **Power Flow Diagram** — animated diagram from Laptop / Wall Charger to your phone (reverses in orange when draining)
- **Saved Port Tests** — capture and compare USB-A, Type-C, and wall chargers side by side
- **Battery Health & Replacement Check** — State of Health %, Charge Cycles, Original & Current Full Battery Size, and a zoomed 60%–100% replacement meter (reads official non-root Android sources where exposed)
- **Wireless Debugging + QR Connect** — scan a QR code, use a 6-digit pairing code, or switch a connected USB phone to Wi-Fi so you can measure wall chargers live
- **Plain-English Details View** — readable table explaining every battery value, plus toggleable original Android text and one-click copy
- **Works Across Android Brands** — universal fallbacks and honest `N/A` / `Locked by phone` labels whenever a device hides a sensor without root

## Run Locally with Your Own Phone

A browser page hosted on the internet cannot access your phone's USB cable directly. To read **live data from your own Android phone**, run the tiny local Python companion server:

### Requirements
- **Python 3.10+**
- **Android Platform Tools (`adb`)** on `PATH` (or installed via Android Studio)
- Optional (for QR code pairing): `pip install qrcode`

### Steps
1. Enable **Developer options → USB debugging** on your Android phone and plug it in (allow the prompt on your phone).
2. Download `server.py` and `index.html` into the same folder.
3. Run:
   ```bash
   python server.py
   ```
4. Open **http://127.0.0.1:8765** in your browser.

> **Security note:** `server.py` binds strictly to `127.0.0.1` (your computer only) so no one else on the internet can access your phone.

## License

MIT
