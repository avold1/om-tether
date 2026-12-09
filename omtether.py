#!/usr/bin/env python3
"""OM Tether - remote control and photo transfer for OM System OM-5 Mark II
(and probably other OM System / Olympus cameras with the same Wi-Fi app
protocol - untested) over the camera's own Wi-Fi.

Connect the computer to the camera's Wi-Fi, run this file (or start.bat /
start.command), and the page opens at http://localhost:8080

Settings in omtether.json next to this file (created on first start):
  "target":   folder for photos (year/month subfolders are created)
  "sync":     true = copy new photos automatically
  "interval": seconds between card checks
  "port":     web page port
"""
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "omtether.json"
if sys.platform == "win32":
    DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "OMTether"
elif sys.platform == "darwin":
    DATA = Path.home() / "Library" / "Application Support" / "OMTether"
else:
    DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "omtether"

DEFAULTS = {
    "target": str(Path.home() / "Pictures" / "OM Tether"),
    "sync": True,
    "interval": 15,
    "port": 8080,
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG.exists():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            print(f"Error in {CONFIG.name}: {e} - using defaults")
    else:
        CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg


CAMERA_SSID = re.compile(r"^(OM-|E-M|E-P|E-PL|PEN|TG-|OM SYSTEM)", re.I)


def camera_reachable() -> bool:
    try:
        import requests
        r = requests.get("http://192.168.0.10/get_caminfo.cgi", timeout=2,
                         headers={"User-Agent": "OI.Share v2", "Host": "192.168.0.10"},
                         proxies={"http": None, "https": None})
        return r.status_code == 200 and ("caminfo" in r.text.lower() or "<model" in r.text.lower())
    except Exception:
        return False


def _netsh(*args) -> str:
    r = subprocess.run(["netsh", "wlan", *args], capture_output=True, timeout=20)
    for enc in ("utf-8", "cp850", "cp1252"):
        try:
            return r.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return r.stdout.decode("utf-8", "replace")


def connect_camera_wifi() -> None:
    """Windows: if a camera network is visible and Windows already knows it
    (you have connected once and entered the password), connect to it."""
    if camera_reachable():
        print("  Camera found on its Wi-Fi.")
        return
    if sys.platform != "win32":
        print("  Connect this computer to the camera's Wi-Fi, then the page finds the camera.")
        return
    try:
        seen = [m.group(1).strip() for m in re.finditer(r"(?m)^SSID \d+ : (.+)$", _netsh("show", "networks"))]
        cams = [s for s in seen if CAMERA_SSID.match(s)]
        if not cams:
            print("  No camera Wi-Fi visible. Turn on Wi-Fi on the camera (smartphone connection)")
            print("  and connect this computer to it; the page finds the camera by itself.")
            return
        for ssid in cams:
            known = subprocess.run(["netsh", "wlan", "show", "profile", f"name={ssid}"],
                                   capture_output=True, timeout=20).returncode == 0
            if not known:
                print(f"  Found camera Wi-Fi \"{ssid}\", but Windows has not connected to it before.")
                print("  Connect once from the Wi-Fi menu and enter the password shown on the camera.")
                continue
            print(f"  Connecting to camera Wi-Fi \"{ssid}\" ...")
            # Keep Windows from jumping back to a network with internet while tethering
            subprocess.run(["netsh", "wlan", "set", "profileparameter", f"name={ssid}", "autoSwitch=no"],
                           capture_output=True, timeout=20)
            subprocess.run(["netsh", "wlan", "connect", f"name={ssid}"], capture_output=True, timeout=20)
            for _ in range(15):
                time.sleep(1)
                if camera_reachable():
                    print("  Connected.")
                    return
            print("  Could not reach the camera yet - the page keeps trying.")
            return
    except Exception as e:
        print(f"  Wi-Fi check skipped: {e}")


def main():
    cfg = load_config()
    (DATA / "run").mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "OM5_RUNDIR": str(DATA / "run"),
        "OM5_STATE": str(DATA / "synced.json"),
        "OM5_TARGET": cfg["target"],
        "OM5_INTERVAL": str(cfg["interval"]),
        "OM5_REQUIRE_MARKER": "0",
        "OM5_BIND": "127.0.0.1",          # only this computer may control the camera
        "OM5_TARGET_EDITABLE": "1",
    })
    sys.path.insert(0, str(HERE))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(DATA / "omtether.log", encoding="utf-8")])
    import om5sync
    import om5tether

    ctl = om5sync.read_control()
    if "auto" not in ctl:
        ctl = om5sync.write_control(auto=bool(cfg["sync"]))
    target = Path(ctl.get("target") or cfg["target"])
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"Cannot create {target}: {e}")
    threading.Thread(target=om5sync.run_loop, args=(int(cfg["interval"]),), daemon=True).start()

    url = f"http://localhost:{cfg['port']}/"
    print()
    connect_camera_wifi()
    print()
    print("  OM Tether is running")
    print(f"  Page:   {url}")
    print(f"  Photos: {target}")
    print("  Close this window to quit.")
    print()
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    om5tether.PORT_HTTP = int(cfg["port"])
    om5tether.main()


if __name__ == "__main__":
    main()
