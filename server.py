#!/usr/bin/env python3
"""Local live charging & USB telemetry dashboard server for Android phones via ADB."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import qrcode
    import qrcode.image.svg
    HAS_QRCODE = True
except ImportError:
    qrcode = None  # type: ignore[assignment]
    HAS_QRCODE = False

HOST = "127.0.0.1"
PORT = int(os.environ.get("CHARGING_MONITOR_PORT", "8765"))
SAMPLE_INTERVAL_SEC = 1.5
MAX_HISTORY = 240
MAX_EVENTS = 150
BASE_DIR = Path(__file__).resolve().parent
INDEX_PATH = BASE_DIR / "index.html"


def find_adb() -> str | None:
    adb = shutil.which("adb")
    if adb:
        return adb
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidate = Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _extract_int(pattern: str, text: str) -> int | None:
    m = re.search(pattern, text, re.MULTILINE)
    return int(m.group(1)) if m else None


def _extract_str(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.MULTILINE)
    return m.group(1).strip() if m else None


def _extract_bool(pattern: str, text: str) -> bool | None:
    val = _extract_str(pattern, text)
    if val is None:
        return None
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


def _is_wifi_serial(serial: str) -> bool:
    return (":" in serial) or ("_adb-tls-connect" in serial) or ("_adb-tls-pairing" in serial)


def _valid_host_port(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,120}:\d{1,5}", value.strip()))


def parse_devices(output: str) -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        devices.append(
            {
                "serial": serial,
                "state": state,
                "connection": "wifi" if _is_wifi_serial(serial) else "usb",
                "model": meta.get("model"),
                "product": meta.get("product"),
                "device": meta.get("device"),
                "transport_id": meta.get("transport_id"),
            }
        )
    return devices


def plug_type_label(plug_type: int | None, ac: bool | None, usb: bool | None, wireless: bool | None, dock: bool | None) -> str:
    if ac:
        return "AC"
    if wireless:
        return "Wireless"
    if dock:
        return "Dock"
    if usb:
        return "USB"
    mapping = {0: "None", 1: "AC", 2: "USB", 4: "Wireless", 8: "Dock"}
    return mapping.get(plug_type or 0, f"Type {plug_type}")


def battery_status_label(code: int | None) -> str:
    return {
        1: "Unknown",
        2: "Charging",
        3: "Discharging",
        4: "Not charging",
        5: "Full",
    }.get(code or 0, "Unknown")


def battery_health_label(code: int | None) -> str:
    return {
        1: "Unknown",
        2: "Good",
        3: "Overheat",
        4: "Dead",
        5: "Over voltage",
        6: "Unspecified failure",
        7: "Cold",
    }.get(code or 0, "Unknown")


def parse_dumpsys_battery(raw: str) -> dict[str, Any]:
    charger_mv = _extract_int(r"^\s*Charger voltage\s*:\s*(-?\d+)", raw)
    batt_current_ma = _extract_int(r"^\s*Battery current\s*:\s*(-?\d+)", raw)
    charger_tech = _extract_int(r"^\s*ChargerTechnology\s*:\s*(-?\d+)", raw)
    fast_charger = _extract_bool(r"^\s*ChargeFastCharger\s*:\s*(\w+)", raw)
    plug_type = _extract_int(r"^\s*PlugType\s*:\s*(-?\d+)", raw)
    phone_temp_deci = _extract_int(r"^\s*PhoneTemp\s*:\s*(-?\d+)", raw)
    usb_hw_status = _extract_int(r"^\s*UsbHwStatus\s*:\s*(-?\d+)", raw)
    m_usb_status = _extract_int(r"^\s*mUsbStatus\s*:\s*(-?\d+)", raw)

    ac_powered = _extract_bool(r"^\s*AC powered\s*:\s*(\w+)", raw)
    usb_powered = _extract_bool(r"^\s*USB powered\s*:\s*(\w+)", raw)
    wireless_powered = _extract_bool(r"^\s*Wireless powered\s*:\s*(\w+)", raw)
    dock_powered = _extract_bool(r"^\s*Dock powered\s*:\s*(\w+)", raw)

    max_curr_ua = _extract_int(r"^\s*Max charging current\s*:\s*(-?\d+)", raw)
    max_volt_uv = _extract_int(r"^\s*Max charging voltage\s*:\s*(-?\d+)", raw)
    max_curr_ts = _extract_str(
        r"Max charging current was sent via battery changed broadcast:\s*(.+)", raw
    )
    charge_counter_uah = _extract_int(r"^\s*Charge counter\s*:\s*(-?\d+)", raw)
    status_code = _extract_int(r"^\s*status\s*:\s*(-?\d+)", raw)
    health_code = _extract_int(r"^\s*health\s*:\s*(-?\d+)", raw)
    level = _extract_int(r"^\s*level\s*:\s*(-?\d+)", raw)
    scale = _extract_int(r"^\s*scale\s*:\s*(-?\d+)", raw) or 100
    voltage_mv = _extract_int(r"^\s*voltage\s*:\s*(-?\d+)", raw)
    temp_deci = _extract_int(r"^\s*temperature\s*:\s*(-?\d+)", raw)
    technology = _extract_str(r"^\s*technology\s*:\s*(.+)", raw)

    max_curr_ma = round(max_curr_ua / 1000) if max_curr_ua is not None else None
    max_volt_v = round(max_volt_uv / 1_000_000, 3) if max_volt_uv is not None else None
    max_power_w = (
        round((max_curr_ua / 1_000_000) * (max_volt_uv / 1_000_000), 2)
        if max_curr_ua is not None and max_volt_uv is not None
        else None
    )
    # Normalize battery voltage unit (some phones report whole Volts like `4` or uV instead of mV)
    voltage_needs_precise = False
    if voltage_mv is not None:
        if voltage_mv > 100_000:
            voltage_mv = round(voltage_mv / 1000)
        elif 1 <= voltage_mv <= 20:
            voltage_needs_precise = True
            voltage_mv = voltage_mv * 1000
    charger_v = round(charger_mv / 1000, 3) if charger_mv is not None else None
    batt_v = round(voltage_mv / 1000, 3) if voltage_mv is not None else None
    batt_temp_c = round(temp_deci / 10, 1) if temp_deci is not None else None
    phone_temp_c = round(phone_temp_deci / 10, 1) if phone_temp_deci is not None else None
    charge_counter_mah = round(charge_counter_uah / 1000) if charge_counter_uah is not None else None
    # Detect phones whose charge_counter is scaled down (~10x smaller than real battery)
    counter_unreliable = bool(
        charge_counter_mah is not None
        and level is not None
        and level >= 20
        and (charge_counter_mah / (level / 100.0)) < 1500
    )

    is_oplus = "Current OPLUS Battery Service state:" in raw
    is_miui = "MiuiBatteryService" in raw
    adapter_power_w = _extract_int(r"^\s*adapter power\s*:\s*(-?\d+)", raw)
    vivo_engine = _extract_int(r"^\s*engine\s*:\s*(-?\d+)", raw)
    is_vivo = adapter_power_w is not None or vivo_engine is not None
    neg_means_charging = is_oplus or is_miui
    current_source = "oplus_dumpsys" if batt_current_ma is not None else None
    if (max_power_w is None or max_power_w == 0) and adapter_power_w and adapter_power_w > 0:
        max_power_w = float(adapter_power_w)
    if is_vivo and vivo_engine and vivo_engine > 0 and fast_charger is None:
        fast_charger = True
    net_power_w = (
        round((batt_current_ma / 1000) * batt_v, 2)
        if batt_current_ma is not None and batt_v is not None
        else None
    )

    return {
        "is_oplus": is_oplus,
        "is_miui": is_miui,
        "is_vivo": is_vivo,
        "adapter_power_w": adapter_power_w,
        "neg_means_charging": neg_means_charging,
        "current_source": current_source,
        "charger_v_is_spec": False,
        "plug_type": plug_type,
        "plug_label": plug_type_label(plug_type, ac_powered, usb_powered, wireless_powered, dock_powered),
        "ac_powered": bool(ac_powered),
        "usb_powered": bool(usb_powered),
        "wireless_powered": bool(wireless_powered),
        "dock_powered": bool(dock_powered),
        "fast_charger": bool(fast_charger) if fast_charger is not None else False,
        "charger_technology": charger_tech,
        "charger_mv": charger_mv,
        "charger_v": charger_v,
        "battery_current_ma": batt_current_ma,
        "net_power_w": net_power_w,
        "max_charging_current_ua": max_curr_ua,
        "max_charging_current_ma": max_curr_ma,
        "max_charging_voltage_uv": max_volt_uv,
        "max_charging_voltage_v": max_volt_v,
        "max_power_w": max_power_w,
        "max_current_broadcast_ts": max_curr_ts,
        "charge_counter_mah": charge_counter_mah,
        "counter_unreliable": counter_unreliable,
        "level": level,
        "scale": scale,
        "voltage_mv": voltage_mv,
        "voltage_v": batt_v,
        "voltage_needs_precise": voltage_needs_precise,
        "battery_temp_c": batt_temp_c,
        "phone_temp_c": phone_temp_c,
        "status_code": status_code,
        "status_label": battery_status_label(status_code),
        "health_code": health_code,
        "health_label": battery_health_label(health_code),
        "technology": technology,
        "usb_hw_status": usb_hw_status,
        "m_usb_status": m_usb_status,
    }


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class MonitorState:
    def __init__(self, adb_path: str | None) -> None:
        self.adb_path = adb_path
        self.lock = threading.Lock()
        self.history: deque[dict[str, Any]] = deque(maxlen=MAX_HISTORY)
        self.events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        self.snapshots: list[dict[str, Any]] = []
        self.latest: dict[str, Any] = {
            "ts": _now_iso(),
            "epoch": time.time(),
            "adb_found": adb_path is not None,
            "connected": False,
            "state": "initializing",
            "device": None,
            "battery": None,
            "error": None if adb_path else "adb executable not found on PATH or Android SDK directory",
        }
        self.raw_dumpsys: str = ""
        self.health_cache: dict[str, Any] | None = None
        self.health_cache_epoch: float = 0.0
        self.qr_stop_event: threading.Event | None = None
        self.qr_state: dict[str, Any] = {
            "active": False,
            "status": "idle",
            "message": "",
            "name": None,
            "endpoint": None,
            "svg": "",
            "seen_pairing": 0,
            "expires_at": 0.0,
        }
        self.session_start_mah: int | None = None
        self.session_start_epoch: float | None = None
        self._prev_connected: bool | None = None
        self._prev_serial: str | None = None
        self._prev_model: str | None = None
        self._prev_transport_id: str | None = None
        self._prev_max_ma: int | None = None
        self._prev_plug_label: str | None = None
        self._prev_fast: bool | None = None
        self._prev_level: int | None = None
        self._prev_sign: int | None = None
        self._prev_broadcast_ts: str | None = None

    def _add_event(self, level: str, title: str, detail: str = "") -> None:
        self.events.appendleft(
            {
                "id": str(uuid.uuid4())[:8],
                "ts": datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "title": title,
                "detail": detail,
            }
        )

    def _run_adb(self, args: list[str], timeout: float = 4.0) -> subprocess.CompletedProcess[str]:
        assert self.adb_path is not None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(
            [self.adb_path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )

    def poll_once(self) -> None:
        ts_str = _now_iso()
        epoch = time.time()

        if not self.adb_path:
            self.adb_path = find_adb()
            if not self.adb_path:
                with self.lock:
                    self.latest = {
                        "ts": ts_str,
                        "epoch": epoch,
                        "adb_found": False,
                        "connected": False,
                        "state": "no_adb",
                        "device": None,
                        "battery": None,
                        "error": "adb not found. Install Android platform-tools or add adb to PATH.",
                    }
                return

        try:
            dev_res = self._run_adb(["devices", "-l"], timeout=4.0)
            devices = parse_devices(dev_res.stdout)
        except Exception as exc:
            with self.lock:
                self.latest = {
                    "ts": ts_str,
                    "epoch": epoch,
                    "adb_found": True,
                    "connected": False,
                    "state": "adb_error",
                    "device": None,
                    "battery": None,
                    "error": str(exc),
                }
            return

        active_device = next((d for d in devices if d["state"] == "device"), None)
        if not active_device:
            fallback = devices[0] if devices else None
            state_name = fallback["state"] if fallback else "disconnected"
            error_msg = None
            if state_name == "unauthorized":
                error_msg = "Phone connected, waiting for USB Debugging authorization prompt on device."
            elif state_name == "offline":
                error_msg = "Device is offline in ADB. Try unplugging and reconnecting the cable."

            with self.lock:
                if self._prev_connected is True:
                    self._add_event("warn", "Phone disconnected", "Waiting for USB / ADB connection")
                elif self._prev_connected is None:
                    self._add_event("info", "Monitor started", "No authorized phone detected yet")
                self._prev_connected = False
                self._prev_transport_id = None
                self.session_start_mah = None
                self.session_start_epoch = None
                self.latest = {
                    "ts": ts_str,
                    "epoch": epoch,
                    "adb_found": True,
                    "connected": False,
                    "state": state_name,
                    "device": fallback,
                    "battery": None,
                    "error": error_msg,
                }
            return

        try:
            dump_res = self._run_adb(["-s", active_device["serial"], "shell", "dumpsys", "battery"], timeout=4.5)
            raw = dump_res.stdout
            if dump_res.returncode != 0 or not raw.strip():
                raise RuntimeError(dump_res.stderr.strip() or "Empty dumpsys battery output")
        except Exception as exc:
            with self.lock:
                self.latest = {
                    "ts": ts_str,
                    "epoch": epoch,
                    "adb_found": True,
                    "connected": False,
                    "state": "read_error",
                    "device": active_device,
                    "battery": None,
                    "error": str(exc),
                }
            return

        batt = parse_dumpsys_battery(raw)
        extra_raw: list[str] = []

        # When dumpsys reports whole Volts (e.g. `voltage: 4`), fetch exact millivolts
        # from the latest sticky BATTERY_CHANGED broadcast (`battery_now_voltage_type`)
        if batt.get("voltage_needs_precise"):
            try:
                bc = self._run_adb(
                    ["-s", active_device["serial"], "shell", "dumpsys", "activity", "broadcasts", "sticky"],
                    timeout=3.5,
                )
                best_seq = -1
                best_mv = None
                for line in (bc.stdout or "").splitlines():
                    mv_m = re.search(r"battery_now_voltage_type=(\d+)", line)
                    if not mv_m:
                        continue
                    v_cand = int(mv_m.group(1))
                    if not (1000 <= v_cand <= 20000):
                        continue
                    seq_m = re.search(r"\bseq=(\d+)\b", line)
                    seq_n = int(seq_m.group(1)) if seq_m else 0
                    if seq_n >= best_seq:
                        best_seq = seq_n
                        best_mv = v_cand
                if best_mv is not None:
                    batt["voltage_mv"] = best_mv
                    batt["voltage_v"] = round(best_mv / 1000, 3)
                    if batt["battery_current_ma"] is not None:
                        batt["net_power_w"] = round((batt["battery_current_ma"] / 1000) * batt["voltage_v"], 2)
                    extra_raw.append(f"battery_now_voltage_type (exact mV): {best_mv}")
            except Exception:
                pass

        # Universal fallback #1: standard Android `dumpsys battery get -f current_now`
        # (works across most Android 11+ phones that omit current from dumpsys output)
        if batt["battery_current_ma"] is None:
            for prop_name in ("current_now", "current_average"):
                try:
                    cur_res = self._run_adb(
                        ["-s", active_device["serial"], "shell", "dumpsys", "battery", "get", "-f", prop_name],
                        timeout=3.0,
                    )
                    cur_txt = (cur_res.stdout or "").strip().splitlines()
                    if cur_res.returncode == 0 and cur_txt:
                        candidate = cur_txt[-1].strip()
                        if re.fullmatch(r"-?\d+", candidate):
                            raw_val = int(candidate)
                            if prop_name == "current_average" and raw_val == 0:
                                continue
                            # Android BatteryManager current_now is usually uA, though some OEMs return mA
                            if abs(raw_val) > 50_000 or (not batt["is_oplus"] and abs(raw_val) >= 10_000):
                                ma_val = round(raw_val / 1000)
                                unit_tag = "uA"
                            elif batt["is_oplus"] and 0 < abs(raw_val) < 15_000:
                                ma_val = raw_val
                                unit_tag = "mA"
                            else:
                                ma_val = round(raw_val / 1000)
                                unit_tag = "uA"
                            batt["battery_current_ma"] = ma_val
                            batt["current_source"] = f"android_{prop_name}"
                            if batt["voltage_v"] is not None:
                                batt["net_power_w"] = round((batt["battery_current_ma"] / 1000) * batt["voltage_v"], 2)
                            extra_raw.append(f"{prop_name} (fallback {unit_tag}): {raw_val}")
                            break
                except Exception:
                    pass

        # Fallback for charge counter if omitted from dumpsys output
        if batt["charge_counter_mah"] is None:
            try:
                cnt_res = self._run_adb(
                    ["-s", active_device["serial"], "shell", "dumpsys", "battery", "get", "-f", "counter"],
                    timeout=3.0,
                )
                cnt_txt = (cnt_res.stdout or "").strip().splitlines()
                if cnt_res.returncode == 0 and cnt_txt:
                    batt["charge_counter_mah"] = round(int(cnt_txt[-1].strip()) / 1000)
                    extra_raw.append(f"counter (fallback uAh): {cnt_txt[-1].strip()}")
            except Exception:
                pass

        # Fallback charger voltage when phone does not expose live USB line voltage
        if batt["charger_v"] is None and batt["max_charging_voltage_v"] and batt["max_charging_voltage_v"] > 0:
            batt["charger_v"] = batt["max_charging_voltage_v"]
            batt["charger_mv"] = round(batt["max_charging_voltage_v"] * 1000)
            batt["charger_v_is_spec"] = True

        if extra_raw:
            raw = raw.rstrip() + "\n--- Additional Live Readings ---\n" + "\n".join(extra_raw) + "\n"

        tid = active_device.get("transport_id")
        serial = active_device["serial"]

        with self.lock:
            self.raw_dumpsys = raw
            model_name = active_device.get("model") or serial

            # Reset graph & health cache only when a different phone model is plugged in
            # (keeps your live chart when switching the same phone between USB and Wi-Fi!)
            same_phone_model = bool(
                self._prev_model
                and active_device.get("model")
                and self._prev_model == active_device.get("model")
            )
            if self._prev_serial and self._prev_serial != serial and not same_phone_model:
                self.history.clear()
                self.health_cache = None
                self.health_cache_epoch = 0.0
                self._prev_sign = None
                self._prev_max_ma = None
                self._prev_plug_label = None
                self._prev_fast = None
                self._prev_level = None
                self._prev_broadcast_ts = None
                self.session_start_mah = batt["charge_counter_mah"]
                self.session_start_epoch = epoch
                self._add_event(
                    "ok",
                    f"Switched device: {model_name}",
                    f"{batt['plug_label']} • {active_device.get('connection', 'usb').upper()} • port #{tid or '?'} • limit {batt['max_power_w'] or '?'} W",
                )
            elif self._prev_serial and self._prev_serial != serial and same_phone_model:
                self._add_event(
                    "ok",
                    f"Link switched: {active_device.get('connection', 'usb').upper()} ({model_name})",
                    f"{batt['plug_label']} • port #{tid or '?'} • limit {batt['max_power_w'] or '?'} W",
                )
            elif not self._prev_connected:
                self._add_event(
                    "ok",
                    f"Connected: {model_name}",
                    f"{batt['plug_label']} • {active_device.get('connection', 'usb').upper()} • port #{tid or '?'} • limit {batt['max_power_w'] or '?'} W",
                )
                self.session_start_mah = batt["charge_counter_mah"]
                self.session_start_epoch = epoch
            elif tid and self._prev_transport_id and tid != self._prev_transport_id:
                self._add_event(
                    "info",
                    f"USB reconnect / port swap (#{self._prev_transport_id} → #{tid})",
                    f"{batt['plug_label']} • limit {batt['max_charging_current_ma'] or '?'} mA ({batt['max_power_w'] or '?'} W)",
                )
                self.session_start_mah = batt["charge_counter_mah"]
                self.session_start_epoch = epoch

            if self._prev_connected and (self._prev_serial == serial or same_phone_model):
                if batt["max_charging_current_ma"] != self._prev_max_ma:
                    self._add_event(
                        "info",
                        f"Max charging limit changed: {self._prev_max_ma} → {batt['max_charging_current_ma']} mA",
                        f"{batt['max_charging_voltage_v']} V = {batt['max_power_w']} W max",
                    )
                if batt["plug_label"] != self._prev_plug_label:
                    self._add_event(
                        "info",
                        f"Power source changed: {self._prev_plug_label} → {batt['plug_label']}",
                    )
                if batt["fast_charger"] != self._prev_fast:
                    self._add_event(
                        "ok" if batt["fast_charger"] else "warn",
                        f"Fast charging {'enabled' if batt['fast_charger'] else 'disabled'}",
                        f"ChargerTechnology={batt['charger_technology']}",
                    )
                if batt["level"] is not None and self._prev_level is not None and batt["level"] != self._prev_level:
                    direction = "rose" if batt["level"] > self._prev_level else "dropped"
                    self._add_event(
                        "ok" if batt["level"] > self._prev_level else "warn",
                        f"Battery {direction} to {batt['level']}%",
                        f"Charge counter: {batt['charge_counter_mah']} mAh",
                    )
                if batt["max_current_broadcast_ts"] and self._prev_broadcast_ts and batt["max_current_broadcast_ts"] != self._prev_broadcast_ts:
                    self._add_event(
                        "info",
                        "Negotiated power broadcast refreshed",
                        f"{batt['max_charging_voltage_v']} V / {batt['max_charging_current_ma']} mA",
                    )
                cur = batt["battery_current_ma"]
                if cur is not None:
                    cur_sign = -1 if cur < 0 else (1 if cur > 0 else 0)
                    if self._prev_sign is not None and cur_sign != 0 and cur_sign != self._prev_sign:
                        # OPLUS and Xiaomi/POCO/MIUI report negative while charging, positive while draining
                        if batt["neg_means_charging"]:
                            display_cur = -cur
                            label = "Started charging" if display_cur > 0 else "Switched to net draining"
                            lvl = "ok" if display_cur > 0 else "bad"
                            self._add_event(lvl, label, f"Battery current: {display_cur:+d} mA (raw: {cur} mA)")
                        else:
                            self._add_event("info", "Current polarity flipped", f"Battery current: {cur:+d} mA")
                    if cur_sign != 0:
                        self._prev_sign = cur_sign

            self._prev_connected = True
            self._prev_serial = serial
            self._prev_model = active_device.get("model")
            self._prev_transport_id = tid
            self._prev_max_ma = batt["max_charging_current_ma"]
            self._prev_plug_label = batt["plug_label"]
            self._prev_fast = batt["fast_charger"]
            self._prev_level = batt["level"]
            self._prev_broadcast_ts = batt["max_current_broadcast_ts"]

            mah_delta = None
            if batt["charge_counter_mah"] is not None and self.session_start_mah is not None:
                mah_delta = batt["charge_counter_mah"] - self.session_start_mah

            session_elapsed_sec = round(epoch - self.session_start_epoch) if self.session_start_epoch else 0

            sample = {
                "ts": ts_str,
                "short_ts": datetime.now().strftime("%H:%M:%S"),
                "epoch": epoch,
                "adb_found": True,
                "connected": True,
                "state": "device",
                "device": active_device,
                "battery": batt,
                "session_mah_delta": mah_delta,
                "session_elapsed_sec": session_elapsed_sec,
                "error": None,
            }
            self.latest = sample
            self.history.append(
                {
                    "short_ts": sample["short_ts"],
                    "epoch": epoch,
                    "battery_current_ma": batt["battery_current_ma"],
                    "charger_v": batt["charger_v"],
                    "voltage_v": batt["voltage_v"],
                    "battery_temp_c": batt["battery_temp_c"],
                    "phone_temp_c": batt["phone_temp_c"],
                    "max_power_w": batt["max_power_w"],
                    "level": batt["level"],
                    "charge_counter_mah": batt["charge_counter_mah"],
                }
            )

    def get_battery_health(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            if not force and self.health_cache and (now - self.health_cache_epoch) < 20:
                return self.health_cache
            connected = bool(self.latest.get("connected"))
            dev = dict(self.latest.get("device") or {})
            batt = dict(self.latest.get("battery") or {})

        if not self.adb_path or not connected or not dev.get("serial"):
            return {
                "ok": False,
                "error": "Connect an authorized Android phone to inspect battery health.",
            }

        serial = dev["serial"]
        try:
            bs = self._run_adb(["-s", serial, "shell", "dumpsys", "batterystats"], timeout=10.0)
            raw_bs = bs.stdout or ""
        except Exception as exc:
            return {"ok": False, "error": f"Failed to read batterystats: {exc}"}

        design_mah = _extract_int(r"Estimated battery capacity:\s*(\d+)\s*mAh", raw_bs)
        last_learned = _extract_int(r"Last learned battery capacity:\s*(\d+)\s*mAh", raw_bs)
        min_learned = _extract_int(r"Min learned battery capacity:\s*(\d+)\s*mAh", raw_bs)
        max_learned = _extract_int(r"Max learned battery capacity:\s*(\d+)\s*mAh", raw_bs)

        # Parse batterystats history lines tracking current battery level & voltage
        cur_level: int | None = None
        cur_volt: int | None = None
        peak_100_mah: int | None = None
        peak_100_ts: str | None = None
        peak_100_volt: int | None = None
        high_estimates: list[float] = []
        all_estimates: list[float] = []
        recent_points: list[dict[str, Any]] = []

        line_re = re.compile(r"^\s*(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\.\d+\s+(\d{3})\s+(.*)$")
        charge_re = re.compile(r"\bcharge=(\d+)\b")
        volt_re = re.compile(r"\bvolt=(\d+)\b")
        for line in raw_bs.splitlines():
            m = line_re.match(line)
            if not m:
                continue
            ts_tok, lvl_tok, rest = m.group(1), m.group(2), m.group(3)
            cur_level = int(lvl_tok)
            mv = volt_re.search(rest)
            if mv:
                cur_volt = int(mv.group(1))
            mc = charge_re.search(rest)
            if not mc:
                continue
            c_mah = int(mc.group(1))
            if c_mah <= 0 or cur_level <= 0:
                continue
            implied = c_mah / (cur_level / 100.0)
            if cur_level == 100 and (peak_100_mah is None or c_mah > peak_100_mah):
                peak_100_mah = c_mah
                peak_100_ts = ts_tok
                peak_100_volt = cur_volt
            if cur_level >= 80:
                high_estimates.append(implied)
            if cur_level >= 15:
                all_estimates.append(implied)
            if len(recent_points) < 200:
                recent_points.append({"ts": ts_tok, "level": cur_level, "charge_mah": c_mah, "implied_mah": round(implied)})

        # Check direct kernel/sysfs health nodes (usually SELinux-blocked on non-root OxygenOS)
        sysfs_vals: dict[str, str | None] = {
            "charge_full": None,
            "charge_full_design": None,
            "cycle_count": None,
            "battery_soh": None,
        }
        sysfs_blocked = False
        probe_cmd = (
            "for p in "
            "charge_full:/sys/class/power_supply/battery/charge_full "
            "charge_full_design:/sys/class/power_supply/battery/charge_full_design "
            "cycle_count:/sys/class/power_supply/battery/cycle_count "
            "battery_soh:/sys/class/oplus_chg/battery/battery_soh; "
            "do k=${p%%:*}; f=${p#*:}; v=$(cat \"$f\" 2>&1); echo \"$k=$v\"; done"
        )
        try:
            pr = self._run_adb(["-s", serial, "shell", probe_cmd], timeout=4.0)
            for pline in (pr.stdout or "").splitlines():
                if "=" not in pline:
                    continue
                k, v = pline.split("=", 1)
                v = v.strip()
                if "Permission denied" in v or "No such file" in v or not v:
                    if "Permission denied" in v:
                        sysfs_blocked = True
                    sysfs_vals[k] = None
                else:
                    sysfs_vals[k] = v
        except Exception:
            sysfs_blocked = True

        # Check public non-root Android 14+ sticky BATTERY_CHANGED broadcast for CYCLE_COUNT
        exact_soh_pct: float | None = None
        exact_cycle_count: int | None = None
        soh_source: str | None = None
        cycle_source: str | None = None

        try:
            bc = self._run_adb(
                ["-s", serial, "shell", "dumpsys", "activity", "broadcasts", "sticky"],
                timeout=5.0,
            )
            bc_txt = bc.stdout or ""
            # Always pick the most recent BATTERY_CHANGED broadcast (highest seq=)
            best_seq = -1
            for line in bc_txt.splitlines():
                if "android.os.extra.CYCLE_COUNT=" not in line:
                    continue
                m_cyc = re.search(r"android\.os\.extra\.CYCLE_COUNT=(\d+)", line)
                if not m_cyc:
                    continue
                m_seq = re.search(r"\bseq=(\d+)\b", line)
                seq_num = int(m_seq.group(1)) if m_seq else 0
                if seq_num >= best_seq:
                    best_seq = seq_num
                    exact_cycle_count = int(m_cyc.group(1))
                    cycle_source = "Read from Android (no root needed)"
        except Exception:
            pass

        # Check public HyperOS / MIUI State of Health setting (non-root)
        try:
            st = self._run_adb(
                ["-s", serial, "shell", "settings", "get", "secure", "pc_sec_user0_ui_soh"],
                timeout=3.0,
            )
            st_val = (st.stdout or "").strip()
            if st_val.isdigit() and 1 <= int(st_val) <= 100:
                exact_soh_pct = float(int(st_val))
                soh_source = "Read from Phone Settings (no root needed)"
        except Exception:
            pass

        # Exact hardware values from sysfs if device permits
        if exact_soh_pct is None and sysfs_vals["battery_soh"] and sysfs_vals["battery_soh"].isdigit():
            exact_soh_pct = float(sysfs_vals["battery_soh"])
            soh_source = "Read directly from phone"
        elif (
            exact_soh_pct is None
            and sysfs_vals["charge_full"]
            and sysfs_vals["charge_full_design"]
            and sysfs_vals["charge_full"].isdigit()
            and sysfs_vals["charge_full_design"].isdigit()
            and int(sysfs_vals["charge_full_design"]) > 0
        ):
            exact_soh_pct = min(100.0, round(int(sysfs_vals["charge_full"]) / int(sysfs_vals["charge_full_design"]) * 100, 1))
            soh_source = "Calculated from full battery size"
        if exact_cycle_count is None and sysfs_vals["cycle_count"] and sysfs_vals["cycle_count"].isdigit():
            exact_cycle_count = int(sysfs_vals["cycle_count"])
            cycle_source = "Read directly from phone"

        # Detect phones (e.g. Vivo MediaTek) where Estimated capacity / charge_counter
        # is scaled ~10x smaller than real battery size while Last learned is real.
        counter_scaled_warning = False
        if design_mah and design_mah < 1500 and last_learned and last_learned >= 2000:
            counter_scaled_warning = True
            design_mah = last_learned

        live_counter = batt.get("charge_counter_mah")
        live_level = batt.get("level")
        if counter_scaled_warning:
            live_implied = None
            high_avg_mah = None
            all_avg_mah = None
            peak_100_mah = None
            peak_100_ts = None
            peak_100_volt = None
        else:
            live_implied = (
                round(live_counter / (live_level / 100.0))
                if live_counter is not None and live_level and live_level > 0
                else None
            )
            high_avg_mah = round(sum(high_estimates) / len(high_estimates)) if high_estimates else None
            all_avg_mah = round(sum(all_estimates) / len(all_estimates)) if all_estimates else None

        def pct_of_design(val: int | None) -> float | None:
            if val is None or not design_mah:
                return None
            return min(100.0, round((val / design_mah) * 100, 1))

        result: dict[str, Any] = {
            "ok": True,
            "ts": _now_iso(),
            "model": dev.get("model") or serial,
            "android_health_label": batt.get("health_label"),
            "android_health_code": batt.get("health_code"),
            "technology": batt.get("technology"),
            "design_mah": design_mah,
            "last_learned_mah": last_learned,
            "min_learned_mah": min_learned,
            "max_learned_mah": max_learned,
            "live_counter_mah": live_counter,
            "live_level": live_level,
            "live_implied_mah": live_implied,
            "live_ratio_pct": pct_of_design(live_implied),
            "peak_100_mah": peak_100_mah,
            "peak_100_ts": peak_100_ts,
            "peak_100_volt_mv": peak_100_volt,
            "peak_100_ratio_pct": pct_of_design(peak_100_mah),
            "high_pct_avg_mah": high_avg_mah,
            "high_pct_samples": len(high_estimates),
            "high_pct_ratio_pct": pct_of_design(high_avg_mah),
            "all_avg_mah": all_avg_mah,
            "all_samples": len(all_estimates),
            "all_ratio_pct": pct_of_design(all_avg_mah),
            "exact_soh_pct": exact_soh_pct,
            "soh_source": soh_source,
            "exact_cycle_count": exact_cycle_count,
            "cycle_source": cycle_source,
            "sysfs_blocked": sysfs_blocked,
            "sysfs": sysfs_vals,
            "counter_scaled_warning": counter_scaled_warning,
            "note": (
                "Exact State of Health and charge cycle count were read directly from your phone without needing root."
                if exact_soh_pct is not None and exact_cycle_count is not None
                else (
                    "Exact charge cycles were read from your phone! This phone does not share its exact State of Health percentage (or accurate charge counter scaling) over non-root ADB, so check Settings → Battery → Battery Health on your phone and enter it above."
                    if counter_scaled_warning
                    else (
                        "Exact charge cycles were read from your phone. State of Health is locked unless rooted — check Settings → Battery → Battery Health on your phone."
                        if exact_cycle_count is not None
                        else (
                            "Exact State of Health was read from your phone. Charge cycles are locked unless rooted."
                            if exact_soh_pct is not None
                            else (
                                "Your phone locks direct battery health and charge cycle numbers unless it is rooted. "
                                "Some phones split the battery into two parts, so the estimate above can look lower than the real health. "
                                "For the exact official percentage, check Settings → Battery → Battery Health on your phone."
                            )
                        )
                    )
                )
            ),
        }
        with self.lock:
            self.health_cache = result
            self.health_cache_epoch = time.time()
        return result

    def _get_phone_wifi_ip(self, serial: str) -> str | None:
        if not self.adb_path:
            return None
        try:
            r = self._run_adb(["-s", serial, "shell", "ip", "-4", "addr", "show", "wlan0"], timeout=3.0)
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", r.stdout or "")
            if m:
                return m.group(1)
        except Exception:
            pass
        try:
            r = self._run_adb(["-s", serial, "shell", "ip", "route"], timeout=3.0)
            m = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", r.stdout or "")
            if m:
                return m.group(1)
        except Exception:
            pass
        return None

    def _build_qr_svg(self, payload: str) -> str:
        if not HAS_QRCODE or qrcode is None:
            raise RuntimeError("Python 'qrcode' package is not installed.")
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=4,
        )
        qr.add_data(payload)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        size = len(matrix)
        rects = [
            f'<rect x="{x}" y="{y}" width="1" height="1" fill="#181916"/>'
            for y, row in enumerate(matrix)
            for x, cell in enumerate(row)
            if cell
        ]
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
            f'shape-rendering="crispEdges" role="img" aria-label="Android Wireless Debugging QR code">'
            f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
            + "".join(rects)
            + "</svg>"
        )

    def _list_mdns_services(self) -> list[dict[str, str]]:
        mdns_list: list[dict[str, str]] = []
        if not self.adb_path:
            return mdns_list
        try:
            mres = self._run_adb(["mdns", "services"], timeout=3.0)
            for raw_line in (mres.stdout or "").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("List of"):
                    continue
                # Split on tabs or 2+ spaces so service names with single spaces still parse
                parts = [p.strip() for p in re.split(r"\t+|\s{2,}", line) if p.strip()]
                if len(parts) < 3:
                    parts = line.split()
                if len(parts) >= 3:
                    name, svc_type, endpoint = parts[0], parts[1], parts[2]
                    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+:\d+", endpoint) or re.fullmatch(r"\[[0-9a-fA-F:]+\]:\d+", endpoint):
                        kind = "pairing" if "pairing" in svc_type else "connect"
                        mdns_list.append({"name": name, "svc_type": svc_type, "type": kind, "endpoint": endpoint})
        except Exception:
            pass
        return mdns_list

    def qr_stop(self) -> dict[str, Any]:
        with self.lock:
            ev = self.qr_stop_event
            self.qr_stop_event = None
            self.qr_state = {
                "active": False,
                "status": "idle",
                "message": "QR pairing stopped.",
                "name": None,
                "endpoint": None,
                "svg": "",
                "seen_pairing": 0,
                "expires_at": 0.0,
            }
        if ev:
            ev.set()
        return {"ok": True}

    def qr_status(self) -> dict[str, Any]:
        with self.lock:
            st = dict(self.qr_state)
        rem = max(0, round(st.get("expires_at", 0.0) - time.time())) if st.get("active") else 0
        st["remaining_sec"] = rem
        st["ok"] = True
        return st

    def qr_start(self) -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found."}
        if not HAS_QRCODE:
            return {"ok": False, "error": "Python 'qrcode' library is missing."}

        self.qr_stop()
        # Use pure alphanumeric service name & password for widest Android 11-17 compatibility
        name = f"studio-{secrets.token_hex(4)}"
        password = secrets.token_hex(6)
        qr_payload = f"WIFI:T:ADB;S:{name};P:{password};;"
        svg = self._build_qr_svg(qr_payload)

        # Snapshot existing connect endpoints so we recognize newly paired devices too
        initial_pairing_eps = {s["endpoint"] for s in self._list_mdns_services() if s["type"] == "pairing"}

        stop_ev = threading.Event()
        expires_at = time.time() + 120.0
        with self.lock:
            self.qr_stop_event = stop_ev
            self.qr_state = {
                "active": True,
                "status": "waiting",
                "message": "Waiting for you to scan the QR code on your phone…",
                "name": name,
                "endpoint": None,
                "svg": svg,
                "seen_pairing": 0,
                "expires_at": expires_at,
            }

        def watcher() -> None:
            paired_ip: str | None = None
            tried_pair_eps: set[str] = set()
            last_pair_error: str | None = None

            while not stop_ev.is_set() and time.time() < expires_at:
                services = self._list_mdns_services()
                if paired_ip is None:
                    pair_svcs = [s for s in services if s["type"] == "pairing"]
                    # 1) Exact / case-insensitive service name match first
                    exact = [s for s in pair_svcs if name.lower() in s["name"].lower() and s["endpoint"] not in tried_pair_eps]
                    # 2) Fallback: any newly appeared pairing service (some OEMs rename the mDNS service)
                    fallback = [
                        s for s in pair_svcs
                        if s["endpoint"] not in tried_pair_eps and s["endpoint"] not in initial_pairing_eps
                    ]
                    candidates = exact or fallback
                    if candidates:
                        pair_svc = candidates[0]
                        ep = pair_svc["endpoint"]
                        tried_pair_eps.add(ep)
                        with self.lock:
                            self.qr_state["seen_pairing"] = len(tried_pair_eps)
                            self.qr_state["status"] = "pairing"
                            self.qr_state["message"] = f"Phone scanned QR! Pairing at {ep}…"
                        try:
                            pres = self._run_adb(["pair", ep, password], timeout=12.0)
                            pout = (pres.stdout or pres.stderr or "").strip()
                            if "successfully paired" in pout.lower():
                                paired_ip = ep.rsplit(":", 1)[0]
                                with self.lock:
                                    self.qr_state["status"] = "connecting"
                                    self.qr_state["message"] = f"Paired with {paired_ip}! Connecting wirelessly…"
                                    self._add_event("ok", f"QR paired: {ep}", "Finishing wireless connection…")
                            else:
                                last_pair_error = pout or "Pairing rejected"
                                with self.lock:
                                    self._add_event("warn", f"QR pair failed: {ep}", last_pair_error)
                                    self.qr_state["status"] = "waiting"
                                    self.qr_state["message"] = f"Tried {ep} ({last_pair_error}). Still watching — try scanning again."
                        except Exception as exc:
                            last_pair_error = str(exc)
                            with self.lock:
                                self._add_event("warn", f"QR pair error: {ep}", last_pair_error)
                                self.qr_state["status"] = "waiting"
                                self.qr_state["message"] = f"Pair error at {ep}. Still watching — try scanning again."
                else:
                    # Wait for the matching _adb-tls-connect._tcp service on that IP
                    conn_svcs = [
                        s for s in services
                        if s["type"] == "connect" and s["endpoint"].startswith(paired_ip + ":")
                    ]
                    # Prefer port 5555 if advertised, otherwise TLS connect port
                    conn_svcs.sort(key=lambda s: (0 if s["endpoint"].endswith(":5555") else 1))
                    if conn_svcs:
                        ep = conn_svcs[0]["endpoint"]
                        try:
                            cres = self._run_adb(["connect", ep], timeout=10.0)
                            cout = (cres.stdout or cres.stderr or "").strip()
                            if ("connected to" in cout.lower()) or ("already connected" in cout.lower()):
                                with self.lock:
                                    self.qr_state["active"] = False
                                    self.qr_state["status"] = "connected"
                                    self.qr_state["endpoint"] = ep
                                    self.qr_state["message"] = f"Connected wirelessly at {ep}! You can unplug USB and use any wall charger."
                                    self._add_event("ok", f"QR connected: {ep}", "Monitoring over Wi-Fi")
                                return
                        except Exception:
                            pass
                stop_ev.wait(0.7)

            if not stop_ev.is_set():
                with self.lock:
                    self.qr_state["active"] = False
                    self.qr_state["status"] = "expired"
                    if paired_ip:
                        self.qr_state["message"] = f"Paired with {paired_ip}, but could not auto-connect. Tap it under Found devices below."
                    elif last_pair_error:
                        self.qr_state["message"] = f"Last error: {last_pair_error}. Click NEW QR CODE to retry."
                    else:
                        self.qr_state["message"] = "QR expired without seeing a scan. Make sure both devices are on the same Wi-Fi (not mobile data / AP isolation)."

        threading.Thread(target=watcher, daemon=True).start()
        return {
            "ok": True,
            "svg": svg,
            "name": name,
            "status": "waiting",
            "message": "Waiting for you to scan the QR code on your phone…",
            "remaining_sec": 120,
        }

    def wireless_status(self) -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found.", "devices": [], "mdns": [], "usb_ip": None}
        devices: list[dict[str, Any]] = []
        try:
            r = self._run_adb(["devices", "-l"], timeout=4.0)
            devices = parse_devices(r.stdout or "")
        except Exception as exc:
            return {"ok": False, "error": str(exc), "devices": [], "mdns": [], "usb_ip": None}

        mdns_list = self._list_mdns_services()

        usb_dev = next((d for d in devices if d["state"] == "device" and d["connection"] == "usb"), None)
        usb_ip = self._get_phone_wifi_ip(usb_dev["serial"]) if usb_dev else None

        return {
            "ok": True,
            "devices": devices,
            "mdns": mdns_list,
            "usb_device": usb_dev,
            "usb_ip": usb_ip,
        }

    def wireless_enable_tcpip(self) -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found."}
        status = self.wireless_status()
        usb_dev = status.get("usb_device")
        if not usb_dev:
            return {"ok": False, "error": "Plug in a phone over USB first (with USB Debugging ON)."}
        serial = usb_dev["serial"]
        ip = status.get("usb_ip")
        if not ip:
            return {"ok": False, "error": "Could not find phone's Wi-Fi IP. Make sure Wi-Fi is ON and connected to the same network as your laptop."}
        try:
            res_tcp = self._run_adb(["-s", serial, "tcpip", "5555"], timeout=6.0)
            if res_tcp.returncode != 0:
                return {"ok": False, "error": (res_tcp.stderr or res_tcp.stdout or "Failed to enable wireless mode.").strip()}
            time.sleep(1.2)
            endpoint = f"{ip}:5555"
            res_conn = self._run_adb(["connect", endpoint], timeout=8.0)
            out = (res_conn.stdout or res_conn.stderr or "").strip()
            ok = ("connected to" in out.lower()) or ("already connected" in out.lower())
            if ok:
                with self.lock:
                    self._add_event("ok", f"Wireless enabled: {endpoint}", "You can unplug USB and use a wall charger now")
            return {"ok": ok, "endpoint": endpoint, "message": out if not ok else f"Connected wirelessly at {endpoint}. You can unplug the USB cable now!"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def wireless_pair(self, host_port: str, code: str) -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found."}
        hp = host_port.strip()
        cd = code.strip()
        if not _valid_host_port(hp):
            return {"ok": False, "error": "Enter pairing address like 192.168.1.25:37123"}
        if not re.fullmatch(r"\d{6}", cd):
            return {"ok": False, "error": "Enter the 6-digit pairing code shown on your phone."}
        try:
            res = self._run_adb(["pair", hp, cd], timeout=12.0)
            out = (res.stdout or res.stderr or "").strip()
            ok = "successfully paired" in out.lower()
            if ok:
                with self.lock:
                    self._add_event("ok", f"Wireless paired: {hp}", "Now connect using the phone's Wireless Debugging IP & port")
            return {"ok": ok, "message": out or ("Paired!" if ok else "Pairing failed.")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def wireless_connect(self, host_port: str) -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found."}
        hp = host_port.strip()
        if not _valid_host_port(hp):
            return {"ok": False, "error": "Enter address like 192.168.1.25:5555 or the port shown under Wireless Debugging."}
        try:
            res = self._run_adb(["connect", hp], timeout=10.0)
            out = (res.stdout or res.stderr or "").strip()
            ok = ("connected to" in out.lower()) or ("already connected" in out.lower())
            if ok:
                with self.lock:
                    self._add_event("ok", f"Wireless connected: {hp}", "Monitoring over Wi-Fi")
            return {"ok": ok, "message": out or ("Connected!" if ok else "Could not connect.")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def wireless_disconnect(self, serial: str = "") -> dict[str, Any]:
        if not self.adb_path:
            return {"ok": False, "error": "adb not found."}
        try:
            args = ["disconnect", serial.strip()] if serial.strip() else ["disconnect"]
            res = self._run_adb(args, timeout=6.0)
            out = (res.stdout or res.stderr or "").strip()
            with self.lock:
                self._add_event("info", f"Wireless disconnected{': ' + serial if serial else ''}", out)
            return {"ok": True, "message": out or "Disconnected."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_snapshot(self, label: str) -> dict[str, Any] | None:
        with self.lock:
            if not self.latest.get("connected") or not self.latest.get("battery"):
                return None
            batt = self.latest["battery"]
            dev = self.latest.get("device") or {}
            snap = {
                "id": str(uuid.uuid4())[:8],
                "label": (label.strip() or f"Port {len(self.snapshots) + 1}")[:40],
                "ts": datetime.now().strftime("%H:%M:%S"),
                "transport_id": dev.get("transport_id"),
                "plug_label": batt["plug_label"],
                "max_charging_voltage_v": batt["max_charging_voltage_v"],
                "max_charging_current_ma": batt["max_charging_current_ma"],
                "max_power_w": batt["max_power_w"],
                "charger_v": batt["charger_v"],
                "battery_current_ma": batt["battery_current_ma"],
                "net_power_w": batt["net_power_w"],
                "fast_charger": batt["fast_charger"],
                "level": batt["level"],
                "battery_temp_c": batt["battery_temp_c"],
                "phone_temp_c": batt["phone_temp_c"],
                "is_oplus": batt["is_oplus"],
                "neg_means_charging": batt["neg_means_charging"],
            }
            self.snapshots.append(snap)
            raw_cur = snap["battery_current_ma"]
            if raw_cur is not None:
                display_cur = -raw_cur if snap["neg_means_charging"] else raw_cur
                cur_text = f"{display_cur:+d} mA"
            else:
                cur_text = "—"
            self._add_event("info", f"Saved snapshot: {snap['label']}", f"{snap['max_power_w']} W limit • {cur_text}")
            return snap

    def delete_snapshot(self, snap_id: str) -> bool:
        with self.lock:
            before = len(self.snapshots)
            self.snapshots = [s for s in self.snapshots if s["id"] != snap_id]
            return len(self.snapshots) < before

    def clear_snapshots(self) -> None:
        with self.lock:
            self.snapshots = []
            self._add_event("info", "Cleared comparison snapshots")

    def payload(self) -> dict[str, Any]:
        with self.lock:
            return {
                "latest": self.latest,
                "history": list(self.history),
                "events": list(self.events),
                "snapshots": list(self.snapshots),
            }


def make_handler(state: MonitorState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep console clean

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = INDEX_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/state":
                self._send_json(state.payload())
                return

            if path == "/api/raw":
                with state.lock:
                    raw = state.raw_dumpsys
                    ts = state.latest.get("ts")
                self._send_json({"ts": ts, "raw": raw})
                return

            if path == "/api/health":
                force = "refresh=1" in self.path
                self._send_json(state.get_battery_health(force=force))
                return

            if path == "/api/wireless":
                self._send_json(state.wireless_status())
                return

            if path == "/api/wireless/qr/status":
                self._send_json(state.qr_status())
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0") or 0)
            body_bytes = self.rfile.read(min(length, 8192)) if length > 0 else b""
            data: dict[str, Any] = {}
            if body_bytes:
                try:
                    data = json.loads(body_bytes.decode("utf-8"))
                except Exception:
                    self._send_json({"error": "Invalid JSON"}, status=HTTPStatus.BAD_REQUEST)
                    return

            if path == "/api/snapshot":
                snap = state.save_snapshot(str(data.get("label", "")))
                if not snap:
                    self._send_json({"error": "No connected phone to snapshot"}, status=HTTPStatus.CONFLICT)
                    return
                self._send_json({"snapshot": snap, "snapshots": state.payload()["snapshots"]})
                return

            if path == "/api/snapshots/clear":
                state.clear_snapshots()
                self._send_json({"ok": True})
                return

            if path == "/api/wireless/tcpip":
                res = state.wireless_enable_tcpip()
                self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/wireless/pair":
                res = state.wireless_pair(str(data.get("host_port", "")), str(data.get("code", "")))
                self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/wireless/connect":
                res = state.wireless_connect(str(data.get("host_port", "")))
                self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/wireless/disconnect":
                res = state.wireless_disconnect(str(data.get("serial", "")))
                self._send_json(res)
                return

            if path == "/api/wireless/qr/start":
                res = state.qr_start()
                self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/wireless/qr/stop":
                self._send_json(state.qr_stop())
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            prefix = "/api/snapshots/"
            if path.startswith(prefix):
                snap_id = path[len(prefix):].strip("/")
                removed = state.delete_snapshot(snap_id)
                self._send_json({"ok": removed})
                return
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return Handler


def poller_loop(state: MonitorState, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        state.poll_once()
        stop_event.wait(SAMPLE_INTERVAL_SEC)


def main() -> None:
    adb = find_adb()
    state = MonitorState(adb)
    state.poll_once()

    stop_event = threading.Event()
    worker = threading.Thread(target=poller_loop, args=(state, stop_event), daemon=True)
    worker.start()

    server = ThreadingHTTPServer((HOST, PORT), make_handler(state))
    print(f"Live Charging Monitor running at http://{HOST}:{PORT}")
    print(f"ADB path: {adb or 'NOT FOUND'}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
