#!/usr/bin/env python3
"""OM Tether - transfer: copies new photos and videos from the camera over
Wi-Fi to a local folder, sorted by capture date:  <folder>/<year>/<month>/
e.g.  Pictures/OM Tether/2026/01/PC060001.ORF

Never deletes anything on the memory card. Remembers what has been copied
and skips files that already exist with the same size.

Bruk:  om5sync.py            (kjører i løkke)
       om5sync.py --once     (én runde)
       om5sync.py --dry-run  (viser hva som ville blitt hentet)
"""
import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

CAMERA = "http://192.168.0.10"
HEADERS = {"User-Agent": "OI.Share v2", "Host": "192.168.0.10"}
TARGET = Path(os.environ.get("OM5_TARGET", "/mnt/foto"))
STATE = Path(os.environ.get("OM5_STATE", "/var/lib/om5/synced.json"))
INTERVAL = int(os.environ.get("OM5_INTERVAL", "30"))
EXTENSIONS = {".ORF", ".JPG", ".JPEG", ".MOV", ".MP4"}
RUNDIR = Path(os.environ.get("OM5_RUNDIR", "/run/om5"))
STATUS = RUNDIR / "sync-status.json"
TETHER_LOCK = RUNDIR / "tether.lock"
# Optional marker file in the target (guards against an unmounted network
# share). Off in the desktop app.
REQUIRE_MARKER = os.environ.get("OM5_REQUIRE_MARKER", "1") == "1"

# Styring fra tethering-siden. control.json ligger ved siden av statefilen
# (overlever omstart): {"auto": true/false, "target": "..."}. Filen
# sync-now i RUNDIR ber om en runde med en gang.
CONTROL = STATE.parent / "control.json"
NOW_FLAG = RUNDIR / "sync-now"
WAKE_FLAG = RUNDIR / "sync-wake"
REQUEST = RUNDIR / "sync-request.json"     # filer valgt for manuell overføring     # bare les innstillingene på nytt
# The desktop app lets the page choose the target folder.
TARGET_EDITABLE = os.environ.get("OM5_TARGET_EDITABLE", "0") == "1"


def read_control() -> dict:
    try:
        c = json.loads(CONTROL.read_text(encoding="utf-8"))
        return c if isinstance(c, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def write_control(**kw) -> dict:
    c = read_control()
    c.update(kw)
    CONTROL.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONTROL.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONTROL)
    return c


def apply_control() -> bool:
    """Leser styringsfilen: setter mål-mappe (laptop) og svarer om
    automatisk overføring er på."""
    global TARGET
    c = read_control()
    if TARGET_EDITABLE and c.get("target"):
        t = Path(c["target"])
        if t != TARGET:
            log.info("Saving to %s", t)
            TARGET = t
    status(auto=c.get("auto", True), target=str(TARGET))
    return c.get("auto", True)


def wait_or_now(seconds: int) -> bool:
    """Venter, men avbryter med en gang hvis «Overfør nå» er trykket.
    Svarer True når runden er bestilt fra siden."""
    end = time.time() + seconds
    while time.time() < end:
        if NOW_FLAG.exists():
            NOW_FLAG.unlink(missing_ok=True)
            return True
        if WAKE_FLAG.exists():
            WAKE_FLAG.unlink(missing_ok=True)
            return False
        time.sleep(1)
    return False


# Valgfritt (avkrysning på siden, lagret i control.json):
#   auto_clock:    still kameraklokka hver gang kameraet dukker opp
#   auto_poweroff: slå av kameraet når overføringen er ferdig
POWEROFF_DELAY = 60          # sekunder uten nye filer før kameraet slås av
_clock_set = False           # klokka er stilt for denne tilkoblingen
_done_at = None              # tidspunkt da siste overføring ble ferdig


def set_camera_clock() -> None:
    from olympuswifi.camera import OlympusCamera
    OlympusCamera().set_clock()


def power_off_camera() -> None:
    r = requests.get(f"{CAMERA}/exec_pwoff.cgi", headers=HEADERS, timeout=5)
    log.info("Turning off camera: %s %s", r.status_code, r.text.strip()[:80])


def optional_tasks(ctl: dict, fetched: int) -> None:
    """Klokke ved tilkobling og avslåing etter overføring."""
    global _clock_set, _done_at
    if ctl.get("enabled", True) is False or TETHER_LOCK.exists():
        return                      # deaktivert, eller siden bruker kameraet nå
    if fetched and not _status.get("queue") and not _status.get("error"):
        _done_at = time.time()
    if not (ctl.get("auto_clock") or (ctl.get("auto_poweroff") and _done_at)):
        return
    if not camera_available():
        _clock_set = False          # neste gang kameraet dukker opp, stilles klokka igjen
        _done_at = None
        return
    if ctl.get("auto_clock") and not _clock_set:
        try:
            set_camera_clock()
            log.info("Camera clock set automatically")
            status(clock_set_at=time.time())
        except Exception as e:
            log.warning("Could not set camera clock: %s", e)
        _clock_set = True           # ikke prøv igjen før neste tilkobling
    if ctl.get("auto_poweroff") and _done_at and not fetched \
            and time.time() - _done_at >= POWEROFF_DELAY:
        _done_at = None
        try:
            power_off_camera()
            status(state="kamera_slatt_av", current=None)
        except requests.RequestException as e:
            log.warning("Could not turn off camera: %s", e)


def run_loop(interval: int) -> None:
    status(total_synced=len(load_state()))
    forced = False
    while True:
        n = 0
        try:
            auto = apply_control()
            ctl = read_control()
            req = pop_request()
            if ctl.get("enabled", True) is False:
                status(state="deaktivert", current=None)
            elif req:
                log.info("Manual transfer of %d selected files", len(req))
                n = sync_once(only=req)
                if _status.get("state") == "pause_tethering":
                    # avbrutt fordi kameraet ble brukt: prøv resten ved neste runde
                    REQUEST.write_text(json.dumps(sorted(req)), encoding="utf-8")
                elif n:
                    log.info("Copied %d selected files", n)
            elif auto or forced:
                n = sync_once()
                if n:
                    log.info("Copied %d new files", n)
            else:
                status(state="av", current=None)
            optional_tasks(ctl, n)
        except Exception:
            log.exception("Unexpected error")
        forced = wait_or_now(interval)


_status = {"state": "starter", "current": None, "done_bytes": 0,
           "total_bytes": 0, "queue": 0, "recent": [], "last_check": None,
           "total_synced": 0, "error": None}


_status_lock = threading.Lock()


def status(**kw) -> None:
    """Skriver status til /run/om5/sync-status.json for tethering-siden."""
    with _status_lock:              # geotag-jobben skriver fra egen tråd
        _status.update(kw)
        _status["updated"] = datetime.now().isoformat(timespec="seconds")
        try:
            STATUS.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATUS.with_suffix(".tmp")
            tmp.write_text(json.dumps(_status))
            tmp.replace(STATUS)
        except OSError:
            pass


def tether_active() -> bool:
    if read_control().get("enabled", True) is False:
        return True                 # deaktivert fra siden: ikke rør kameraet
    try:
        return time.time() - TETHER_LOCK.stat().st_mtime < 30
    except FileNotFoundError:
        return False

log = logging.getLogger("om5sync")


def camera_available() -> bool:
    try:
        r = requests.get(f"{CAMERA}/get_caminfo.cgi", headers=HEADERS, timeout=3)
        return r.ok
    except requests.RequestException:
        return False


def list_images():
    """Returnerer [(sti, størrelse, datetime)] for alle bilder på kortet."""
    from olympuswifi.camera import OlympusCamera
    cam = OlympusCamera()
    bilder = []
    for f in cam.list_images():
        if Path(f.file_name).suffix.upper() not in EXTENSIONS:
            continue
        bilder.append((f.file_name, int(f.file_size),
                       datetime.fromisoformat(f.date_time)))
    return bilder


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_json(p: Path, d) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def target_path(cam_path: str, size: int, taken: datetime) -> Path:
    folder = TARGET / str(taken.year) / f"{taken.month:02d}"
    name = Path(cam_path).name
    dest = folder / name
    # Samme filnavn kan dukke opp igjen når kameraets teller går rundt.
    n = 1
    while dest.exists() and dest.stat().st_size != size:
        dest = folder / f"{Path(name).stem}_{n}{Path(name).suffix}"
        n += 1
    return dest


def download(cam_path: str, dest: Path, size: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    t0 = time.time()
    last = 0.0
    done = 0
    status(state="henter", current=cam_path, done_bytes=0, total_bytes=size)
    with requests.get(f"{CAMERA}{cam_path}", headers=HEADERS,
                      stream=True, timeout=(5, 60)) as r:
        r.raise_for_status()
        with open(tmp, "wb") as fh:
            for chunk in r.iter_content(256 * 1024):
                if tether_active():
                    # Tethering-siden vil bruke kameraet: avbryt med en gang,
                    # filen hentes på nytt senere.
                    raise InterruptedError("avbrutt for tethering")
                fh.write(chunk)
                done += len(chunk)
                if time.time() - last > 1:
                    status(done_bytes=done)
                    last = time.time()
    if tmp.stat().st_size != size:
        tmp.unlink(missing_ok=True)
        raise IOError(f"wrong size for {cam_path}")
    tmp.rename(dest)
    sek = time.time() - t0
    recent = [{"file": Path(cam_path).name, "dest": str(dest), "mb": round(size / 1e6, 1),
               "sek": round(sek), "tid": datetime.now().isoformat(timespec="seconds")}]
    status(recent=(recent + _status["recent"])[:15], current=None,
           total_synced=_status["total_synced"] + 1)
    log.info("Copied %s -> %s (%.1f MB, %.0f s)", cam_path, dest,
             size / 1e6, sek)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


# Filer som har feilet: {nøkkel: antall forsøk}. Etter MAX_TRIES hoppes de
# over (til tjenesten startes på nytt), så én dårlig fil ikke stopper køen.
_fails = {}
MAX_TRIES = 3


def pop_request() -> set:
    try:
        req = set(json.loads(REQUEST.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return set()
    REQUEST.unlink(missing_ok=True)
    return req


def sync_once(dry_run: bool = False, only=None) -> int:
    # With REQUIRE_MARKER, only write when the target share is mounted.
    status(last_check=datetime.now().isoformat(timespec="seconds"))
    if not REQUIRE_MARKER:
        try:
            TARGET.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            status(state="mappe_feil", error={"k": "err.folder", "p": {"path": str(TARGET), "e": str(e)}}, current=None)
            return 0
    if REQUIRE_MARKER and not (TARGET / ".om5-nas").exists():
        log.warning("Folder %s is not available - waiting", TARGET)
        status(state="nas_mangler", current=None)
        return 0
    if tether_active():
        status(state="pause_tethering", current=None)
        return 0
    if not camera_available():
        log.debug("Kameraet svarer ikke")
        # «slått av» blir stående til kameraet er på igjen
        status(state="kamera_slatt_av" if _status.get("state") == "kamera_slatt_av"
               else "ingen_kamera", current=None, queue=0)
        return 0
    state = load_state()
    alle = list_images()
    ventende = [b for b in alle if f"{b[0]}|{b[1]}|{b[2].isoformat()}" not in state]
    if only is not None:
        # Manuelt valgt: også filer som er hentet før, hvis de mangler i mappen
        ventende = [b for b in alle if b[0] in only]
    status(state="sjekker", queue=len(ventende))
    hentet = 0
    for cam_path, size, taken in ventende:
        if tether_active():
            status(state="pause_tethering", current=None)
            break
        key = f"{cam_path}|{size}|{taken.isoformat()}"
        if key in state and (only is None or Path(state[key]).exists()):
            continue
        if _fails.get(key, 0) >= MAX_TRIES and only is None:
            continue                    # hoppet over - prøves igjen ved manuell overføring
        dest = target_path(cam_path, size, taken)
        if dest.exists() and dest.stat().st_size == size:
            state[key] = str(dest)
            continue
        if dry_run:
            print(f"{cam_path}  ->  {dest}")
            continue
        try:
            download(cam_path, dest, size)
        except InterruptedError:
            dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)
            log.info("Paused %s because the camera is in use on the page", cam_path)
            status(state="pause_tethering", current=None)
            break
        except Exception as feil:  # nettverket til kameraet er ustabilt
            dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)
            _fails[key] = _fails.get(key, 0) + 1
            name = Path(cam_path).name
            if not camera_available():
                log.warning("Lost the camera during %s: %s", cam_path, feil)
                _fails[key] -= 1        # ikke filens skyld
                status(error={"k": "err.lostcam", "p": {"name": name}}, current=None)
                break
            if _fails[key] >= MAX_TRIES:
                log.warning("Skipping %s after %d attempts: %s", cam_path, MAX_TRIES, feil)
                status(skipped=sorted({*_status.get("skipped", []), name}))
                status(error={"k": "err.skipped", "p": {"name": name, "n": MAX_TRIES}}, current=None)
                continue
            log.warning("Could not copy %s (attempt %d): %s", cam_path, _fails[key], feil)
            status(error={"k": "err.file", "p": {"name": name, "e": str(feil)}}, current=None)
            break
        _fails.pop(key, None)
        if Path(cam_path).name in _status.get("skipped", []):
            status(skipped=[n for n in _status["skipped"] if n != Path(cam_path).name])
        state[key] = str(dest)
        save_state(state)
        hentet += 1
        status(queue=max(0, _status["queue"] - 1), error=None)
    if not dry_run:
        save_state(state)
        if _status["state"] in ("sjekker", "henter"):
            status(state="ferdig", current=None,
                   queue=sum(1 for b in ventende
                             if f"{b[0]}|{b[1]}|{b[2].isoformat()}" not in state))
    return hentet


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")

    if args.once or args.dry_run:
        n = sync_once(args.dry_run)
        if not args.dry_run:
            log.info("Done: %d new files", n)
        return

    log.info("Transfer started: %s, checking every %d s", TARGET, INTERVAL)
    run_loop(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
