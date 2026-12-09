#!/usr/bin/env python3
"""om5tether - tethering i nettleseren for OM-5 II over kameraets Wi-Fi.

* Live view (MJPEG), utløser med valgfritt AF-punkt, innstillinger
* Bla i bildene på minnekortet, åpne dem og laste ned originalen
* Info: ledig plass på kortet, data fra live view-strømmen

Mens tjenesten bruker kameraet, settes /run/om5/tether.lock, slik at
om5sync tar pause (kameraet tåler ikke to styrere samtidig).
"""
from datetime import datetime
import json
import subprocess
import logging
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

import requests
from olympuswifi.camera import OlympusCamera
from olympuswifi.lvreceiver import LiveViewReceiver as _LibReceiver

PORT_HTTP = 8080
PORT_LV = 40000
import os
RUNDIR = Path(os.environ.get("OM5_RUNDIR", "/run/om5"))
LOCK = RUNDIR / "tether.lock"
SYNC_STATUS = RUNDIR / "sync-status.json"
SYNC_STATE = Path(os.environ.get("OM5_STATE", "/var/lib/om5/synced.json"))
SYNC_CONTROL = SYNC_STATE.parent / "control.json"
SYNC_NOW = RUNDIR / "sync-now"
SYNC_WAKE = RUNDIR / "sync-wake"
SYNC_REQUEST = RUNDIR / "sync-request.json"     # filer valgt på minnekortsiden
TARGET_EDITABLE = os.environ.get("OM5_TARGET_EDITABLE", "0") == "1"
BIND = os.environ.get("OM5_BIND", "0.0.0.0")
PROPS = ["takemode", "focalvalue", "shutspeedvalue", "isospeedvalue",
         "expcomp", "wbvalue", "drivemode"]
# Vises bare i modusen de hører til (SCN, ART, video)
MODE_PROPS = {"Scene2": ["SceneSub"], "ART": ["artfilter2"], "movie": ["exposemovie"]}
CAMERA = "http://192.168.0.10"
HEADERS = {"User-Agent": "OI.Share v2", "Host": "192.168.0.10"}
PATH_OK = re.compile(r"^/DCIM/[A-Za-z0-9_]+/[A-Za-z0-9_]+\.(ORF|JPG|JPEG|MOV|MP4)$", re.I)

log = logging.getLogger("om5tether")


class LiveViewReceiver(_LibReceiver):
    """Mer robust mottak enn bibliotekets:
    * stor nok buffer for hele UDP-pakken (Windows feiler på 4096 og stopper
      mottaket; Linux kutter pakken stille, som gir grå felt i bildet)
    * større mottakskø i operativsystemet, så færre pakker går tapt
    * bilder som ikke kan dekodes helt, kastes - forrige gode bilde blir stående
    """
    def __init__(self, q):
        super().__init__(q)
        self.dropped = 0
        self.good = 0
        self.sizes = []                 # størrelse på de siste gode bildene
        self.packets = 0
        self.small_run = 0

    def receive_packets(self, port: int) -> None:
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            except OSError:
                pass
            sock.bind(("", port))
            sock.settimeout(1)
            while self.running:
                try:
                    packet = sock.recv(65535)
                except socket.timeout:
                    continue
                except OSError as e:
                    log.info("Live view receiver: %s", e)
                    self.init_frame(valid=False)
                    continue
                self.packets += 1
                try:
                    self.process_packet(packet)
                except Exception:
                    self.init_frame(valid=False)

    def process_frame(self, frame: bytes) -> None:
        if frame[:2] != self.JPEG_START or frame[-2:] != self.JPEG_END:
            self.dropped += 1
            return
        try:
            import io
            from PIL import Image, ImageFile
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            with Image.open(io.BytesIO(frame)) as im:
                # Dekod i 1/8 størrelse: hele datastrømmen leses (så et bilde
                # med manglende biter avvises fortsatt), men det koster en
                # brøkdel av full dekoding - viktig på en Raspberry Pi.
                im.draft("L", (max(1, im.width // 8), max(1, im.height // 8)))
                im.load()
        except Exception:
            self.dropped += 1
            return
        # Et bilde som mangler biter, dekodes uten feil, men får grå felt
        # nederst. Det er da tydelig mindre enn de foregående - kast det.
        # Kast bare enkeltstående «halve» bilder. Blir flere bilder på rad
        # mindre (mørkere motiv, B-modus, ny oppløsning), er det ekte - godta.
        if len(self.sizes) >= 8 and self.small_run < 3:
            med = sorted(self.sizes)[len(self.sizes) // 2]
            if len(frame) < 0.5 * med:
                self.small_run += 1
                self.dropped += 1
                return
        if self.small_run >= 3:
            self.sizes = []                      # nytt nivå: begynn på nytt
        self.small_run = 0
        self.sizes = (self.sizes + [len(frame)])[-20:]
        self.good += 1
        super().process_frame(frame)


NOTIFY_Q = RUNDIR / "notify-queue.jsonl"


def notify_event(kind: str, text: str) -> None:
    """No notifications in the local version."""
    return


# Text values are returned as @keys and translated on the page
_PROGRAMS = {i: f"@prog.{i}" for i in range(1, 9)}
_METERING = {i: f"@meter.{i}" for i in (1, 2, 3, 5, 6)}


def parse_exif(head: bytes) -> dict:
    """Vanlige opptaksdata fra starten av en JPG eller ORF."""
    import warnings
    from PIL import Image
    if head[:2] == b"\xff\xd8":
        i = head.find(b"Exif\x00\x00")
        if i < 0:
            return {}
        data = head[i:]
    elif head[:4] in (b"IIRO", b"IIRS", b"MMOR"):
        data = head[:2] + (b"\x2a\x00" if head[:2] == b"II" else b"\x00\x2a") + head[4:]
    else:
        return {}
    ex = Image.Exif()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            ex.load(data)
            e = {**dict(ex.items()), **dict(ex.get_ifd(0x8769).items())}
            gps = dict(ex.get_ifd(0x8825).items())
        except Exception:
            return {}
    txt = lambda v: str(v).strip("\x00 ").strip() if v is not None else None
    out = {}
    if e.get(0x0110):
        out["camera"] = txt(e[0x0110])
    if txt(e.get(0xA434)):
        out["lens"] = txt(e[0xA434])
    et = e.get(0x829A)
    if et:
        et = float(et)
        out["shutter"] = f"1/{round(1 / et)} s" if et < 0.5 else f"{et:g} s"
    if e.get(0x829D):
        out["aperture"] = f"f/{float(e[0x829D]):.1f}"
    if e.get(0x8827):
        iso = e[0x8827]
        out["ISO"] = str(iso[0] if isinstance(iso, tuple) else iso)
    if e.get(0x920A):
        fl = float(e[0x920A])
        eq = e.get(0xA405) or round(fl * 2)            # Micro Four Thirds: ×2
        out["focal"] = f"{fl:g} mm ({eq} mm @ff)"
    if e.get(0x9204) is not None:
        out["ev"] = f"{float(e[0x9204]):+.1f} EV"
    if e.get(0x8822) in _PROGRAMS:
        out["program"] = _PROGRAMS[e[0x8822]]
    if e.get(0x9207) in _METERING:
        out["metering"] = _METERING[e[0x9207]]
    if e.get(0x9209) is not None:
        out["flash"] = "@flash.fired" if int(e[0x9209]) & 1 else "@flash.notfired"
    if e.get(0xA403) is not None:
        out["wb"] = "@wb.manual" if e[0xA403] else "@wb.auto"
    if e.get(0x9003):
        out["taken"] = txt(e[0x9003]).replace(":", ".", 2)
    if e.get(0xA002) and e.get(0xA003):
        out["res"] = f"{e[0xA002]} × {e[0xA003]}"
    if gps.get(2) and gps.get(4):
        dms = lambda v: float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
        la, lo = dms(gps[2]), dms(gps[4])
        la = -la if gps.get(1) == "S" else la
        lo = -lo if gps.get(3) == "W" else lo
        out["gps"] = f"{la:.5f}, {lo:.5f}"
    return out


def parse_ext(ext: bytes) -> dict:
    """Deler RTP-utvidelsen fra live view i felter: {id: bytes}."""
    out, i = {}, 0
    ext = ext or b""
    while i + 4 <= len(ext):
        fid = int.from_bytes(ext[i:i + 2], "big")
        n = int.from_bytes(ext[i + 2:i + 4], "big")
        out[fid] = ext[i + 4:i + 4 + 4 * n]
        i += 4 + 4 * n
    return out


def shutter_field(ext: bytes):
    """Felt 8: (teller, nevner) for aktuell lukkertid, eller None.
    I B-modus står en kode (>= 0xff00) i telleren."""
    d = parse_ext(ext).get(8, b"")
    if len(d) < 12:
        return None
    return int.from_bytes(d[8:10], "big"), int.from_bytes(d[10:12], "big")


def read_sync_control() -> dict:
    try:
        return json.loads(SYNC_CONTROL.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def cam_enabled() -> bool:
    return read_sync_control().get("enabled", True) is not False


def write_sync_control(**kw) -> dict:
    c = read_sync_control()
    c.update(kw)
    SYNC_CONTROL.parent.mkdir(parents=True, exist_ok=True)
    tmp = SYNC_CONTROL.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SYNC_CONTROL)
    return c


def check_target(path: str) -> str:
    """Accepts only a full path to a writable folder."""
    t = Path(path).expanduser()
    if not t.is_absolute():
        raise ValueError("Enter a full path, e.g. D:\\Photos")
    t.mkdir(parents=True, exist_ok=True)
    probe = t / ".om5-skrivetest"
    probe.write_text("ok")
    probe.unlink()
    return str(t)


def browse_folder(start: str) -> str:
    """Native folder picker on this computer."""
    import sys
    if sys.platform == "darwin":
        # Tk must run on the main thread on macOS - use AppleScript instead
        script = 'POSIX path of (choose folder with prompt "Choose a folder for photos from the camera"'
        if start and Path(start).is_dir():
            safe = start.replace("\\", "\\\\").replace('"', '\\"')
            script += f' default location (POSIX file "{safe}")'
        script += ")"
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=600)
        return r.stdout.strip().rstrip("/") if r.returncode == 0 else ""
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(initialdir=start or None, mustexist=False,
                                       title="Choose a folder for photos from the camera") or ""
    finally:
        root.destroy()


def touch_lock():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.touch()


class Tether:
    def __init__(self):
        self.cam = None
        self.lock = threading.RLock()
        self.lvqty = "0640x0480"
        self.liveview = False
        self.frame = None
        self.frame_time = 0.0
        self.extension = b""
        self.funcids_xml = ""
        self.frame_cond = threading.Condition()
        self.clients = 0
        self.passive_clients = 0
        self.lv_started = 0.0
        self.last_client = 0.0
        self.last_use = 0.0            # siste gang kortet ble brukt (bla/åpne)
        self.last_shot = None
        self.receiver = None
        self.thumbs = {}               # mellomlager for miniatyrbilder
        # Modus valgt her (f.eks. SCN + motivprogram). Kameraet går tilbake
        # til modushjulet hver gang det bytter avspilling -> opptak, så
        # valget legges inn igjen etter hver slik veksling.
        self.sticky = {}
        self.exposing = False          # Bulb/Live Composite pågår
        self.focus_locked = False      # satt av «Fokuser», brukes av neste bilde
        self.bulb_busy = False         # venter på at B-eksponering/støyreduksjon blir ferdig
        self.recording = False         # videoopptak pågår
        self.grace_until = 0.0         # vakthunden lar live view være i fred til da
        self.interval = None           # pågående/siste intervallopptak (dict)
        # Kameraet har ingen kommando for å lese klokka. Avviket beregnes i
        # stedet fra et bilde tatt herfra (filens tid mot serverens tid da
        # utløseren ble sendt), eller settes til 0 når klokka stilles.
        self.clock = {"offset": None, "src": None, "at": 0.0}
        self.shot_times = []           # serverens tid for bilder tatt fra siden
        self.ratings = {}              # sti -> stjerner (fra XMP i starten av filen)
        self._heads = {}               # sti -> første 64 kB av filen
        self.card_gen = 0              # øker når noe tas/slettes fra siden
        self._alert_t = 0.0            # sist sjekket for varsler
        self._alerted = {}             # varsler som er sendt (og ikke nullstilt)
        self.bursting = 0              # serieopptak: tidspunkt utløseren ble trykket
        self.rec_start = 0.0
        self.waiting = False           # en tråd venter på at eksponeringen blir ferdig
        self.lv_fails = 0              # omstarter på rad uten bilder
        self.lv_error = ""             # vises på siden når live view gir opp
        threading.Thread(target=self._watchdog, daemon=True).start()

    # ---- tilkobling ---------------------------------------------------------
    def camera(self) -> OlympusCamera:
        with self.lock:
            if self.cam is None:
                self.cam = OlympusCamera()
                log.info("Connected to %s", self.cam.get_camera_model())
            return self.cam

    def reset(self, why: str):
        # Samme feil logges bare én gang i minuttet (ellers fylles loggen når
        # kameraet er av, eller når hjemmenettet har en annen enhet på .10).
        key = re.sub(r"0x[0-9a-f]+", "", why)[-120:]
        now = time.time()
        if getattr(self, "_last_reset", ("", 0))[0] != key or now - self._last_reset[1] > 60:
            log.warning("Lost the camera: %s", why)
            self._last_reset = (key, now)
        self.cam = None
        self.liveview = False
        self._stop_receiver()
        LOCK.unlink(missing_ok=True)

    last_contact = 0.0

    def reachable(self) -> bool:
        # The camera answers slowly or not at all for a moment while it writes
        # a photo; live view frames or a recent answer count as contact.
        if time.time() - self.last_contact < 3:
            return True
        try:
            ok = requests.get(f"{CAMERA}/get_caminfo.cgi", headers=HEADERS,
                              timeout=2).ok
        except requests.RequestException:
            ok = False
        if ok:
            self.last_contact = time.time()
            return True
        return time.time() - self.last_contact < 10

    # ---- live view ----------------------------------------------------------
    def _start_receiver(self):
        if self.receiver:
            return
        q = queue.SimpleQueue()
        self.receiver = LiveViewReceiver(q)
        threading.Thread(target=self.receiver.receive_packets, args=(PORT_LV,),
                         daemon=True).start()

        def pump(rcv=self.receiver):
            while rcv.running:
                try:
                    item = q.get(timeout=1)
                except queue.Empty:
                    continue
                self.last_contact = time.time()
                if item.extension:
                    self._log_fields(item.extension)
                self.lv_fails = 0
                self.lv_error = ""
                with self.frame_cond:
                    self.frame = item.jpeg
                    if item.extension:
                        self.extension = item.extension
                    self.frame_time = time.time()
                    self.frame_cond.notify_all()
        threading.Thread(target=pump, daemon=True).start()

    # Felt som endrer seg hele tiden (bildeteller, AF-ramme) logges ikke.
    _QUIET_FIELDS = {1, 2}

    def _log_fields(self, ext: bytes):
        """Logger felt i live view-dataene som endrer seg, så vi kan kartlegge
        dem (f.eks. hvilket tall som følger zoomringen)."""
        if not log.isEnabledFor(logging.DEBUG):
            return                      # kartleggingen er ferdig - bare ved feilsøking
        now = {fid: d.hex() for fid, d in parse_ext(ext).items()}
        prev = getattr(self, "_prev_fields", None)
        self._prev_fields = now
        if prev is None:
            return
        for fid, hx in now.items():
            if fid not in self._QUIET_FIELDS and prev.get(fid) != hx:
                log.debug("Felt %d endret: %s -> %s", fid, prev.get(fid), hx)

    def _stop_receiver(self):
        if self.receiver:
            self.receiver.shut_down()
            self.receiver = None

    def start_liveview(self, lvqty=None):
        with self.lock:
            if lvqty:
                self.lvqty = lvqty
            self.lv_error = ""
            touch_lock()
            self._wait_for_sync()
            cam = self.camera()
            self._start_receiver()
            if self.liveview:
                cam.stop_liveview()
            # Som OlympusCamera.start_liveview, men tar vare på XML-svaret
            # (lista over hvilke data som følger med live view-strømmen).
            if cam._action_begin(cam.CamMode.PLAY):
                try:
                    cam._switch_cammode(cammode=cam.CamMode.RECORD, lvqty=self.lvqty)
                    st = cam._camera_status
                    st.liveview_lvqty, st.liveview_port = self.lvqty, PORT_LV
                    r = cam.send_command("exec_takemisc", com="startliveview",
                                         port=PORT_LV)
                    self.funcids_xml = r.text
                    st.liveview_active = True
                finally:
                    cam._action_end()
            if not self.liveview:
                self.lv_started = time.time()
            self.liveview = True
            self.focus_locked = False
            self.last_client = self.frame_time = time.time()
            log.info("Live view started (%s)", self.lvqty)
            self._reapply_sticky(cam)

    def _reapply_sticky(self, cam):
        if not self.sticky or self.exposing:
            return
        order = ["takemode"] + [k for k in self.sticky if k != "takemode"]
        for k in order:
            v = self.sticky.get(k)
            if v is None:
                continue
            try:
                if cam.get_camprop(k) != v:
                    cam.set_camprop(k, v)
                    log.info("Re-applied %s=%s after mode change", k, v)
            except Exception as e:
                log.info("Could not apply %s=%s: %s", k, v, e)

    def _wait_for_sync(self, timeout=6):
        """Gi om5sync tid til å avbryte en pågående overføring (den ser
        låsfilen og stopper mellom to biter)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                st = json.loads(SYNC_STATUS.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                return
            if st.get("state") != "henter":
                return
            time.sleep(0.3)

    def stop_liveview(self):
        if (self.exposing and self.lv_exposing()) or self.recording:
            log.info("Not stopping live view: camera is exposing or recording")
            return
        with self.lock:
            if self.cam and self.liveview:
                try:
                    self.cam.stop_liveview()
                except Exception as e:
                    log.warning("stop_liveview: %s", e)
            self.liveview = False
            self._stop_receiver()
            if time.time() - self.last_use > 30:
                LOCK.unlink(missing_ok=True)
            log.info("Live view stopped")

    def _check_alerts(self) -> None:
        """Kort nesten fullt / kameraet varmt - ett varsel per tilfelle."""
        if not self.liveview or time.time() - self._alert_t < 60:
            return
        self._alert_t = time.time()
        try:
            lv = decode_lv([{"id": i, "hex": d.hex()} for i, d in parse_ext(self.extension).items()])
        except Exception:
            return
        left = lv.get("shots_left")
        if left is not None:
            if left < 50 and not self._alerted.get("kort"):
                self._alerted["kort"] = True
                notify_event("kort", f"Minnekortet er nesten fullt: {left} bilder igjen.")
            elif left > 150:
                self._alerted["kort"] = False
        if lv.get("temp_warning") and not self._alerted.get("varme"):
            self._alerted["varme"] = True
            notify_event("heat", "Camera reports high temperature.")
        elif lv.get("temp_warning") is False:
            self._alerted["varme"] = False

    def _watchdog(self):
        while True:
            time.sleep(3)
            try:
                self._check_alerts()
                if time.time() - self.last_use < 30:
                    touch_lock()
                elif not self.liveview:
                    LOCK.unlink(missing_ok=True)
                if self.liveview and not cam_enabled():
                    self.stop_liveview()
                    continue
                if not self.liveview or self.exposing or self.recording or self.bursting \
                        or self.interval_running() or time.time() < self.grace_until:
                    if self.exposing or self.interval_running():
                        touch_lock()
                    continue
                touch_lock()
                if self.clients == 0 and time.time() - self.last_client > 20:
                    self.stop_liveview()
                elif time.time() - self.frame_time > self._lv_timeout():
                    rx = self.receiver
                    stats = (f"{rx.packets} pakker, {rx.good} bilder, {rx.dropped} kastet"
                             if rx else "ingen mottaker")
                    if self.lv_fails >= 2:
                        # Ikke fortsett å starte på nytt: hver omstart veksler
                        # kameraet mellom avspilling og opptak (skjermen blinker).
                        self.lv_error = ("The camera does not send live view in this mode/setting "
                                         f"({self.camprop_safe('takemode')}). Try another mode.")
                        log.warning("Live view gives up after %d restarts (%s)", self.lv_fails, stats)
                        self.lv_fails = 0
                        self.stop_liveview()
                    else:
                        self.lv_fails += 1
                        log.info("No live view frames - restarting (%s)", stats)
                        self.start_liveview()
            except Exception as e:
                if "errorcode=1005" in str(e) or "errorcode=3001" in str(e):
                    log.info("Watchdog: camera busy (%s) - retrying later", str(e)[-40:])
                    self.grace_until = time.time() + 5
                    continue
                self.reset(str(e))

    # ---- utløser og innstillinger ------------------------------------------
    def shoot(self, x=None, y=None) -> str:
        with self.lock:
            if not self.liveview:
                self.start_liveview()
                time.sleep(1.5)
            cam = self.camera()
            args = {"com": "starttake"}
            if self.focus_locked:
                # Fokus er allerede låst med «Fokuser»: ikke send punkt, så
                # kameraet ikke fokuserer på nytt (som et halvtrykk som holdes).
                log.info("Shooting with locked focus")
            elif x is not None and y is not None:
                args["point"] = self._point(x, y)
            self.shot_times = (self.shot_times + [time.time()])[-20:]
            cam.send_command("exec_takemotion", **args)
            self.focus_locked = False
            if "continuous" in str(self.sticky.get("drivemode") or self.camprop_safe("drivemode")):
                # Serie: slipp utløseren, ellers fortsetter kameraet i det uendelige
                time.sleep(0.3)
                cam.send_command("exec_takemotion", com="stoptake")
                log.info("Burst: released shutter after normal press")
            # Eksponerer kameraet fortsatt etter 2,5 s (lang lukkertid eller
            # Live Composite i SCN)? Da må det IKKE spørres om bildet - kameraet
            # svarer 1005 og kan miste tilkoblingen. Vent i bakgrunnen.
            t0 = time.time()
            while time.time() - t0 < 2.5:
                time.sleep(0.25)
                if self.lv_exposing() is False and time.time() - t0 > 0.8:
                    break
            if self.lv_exposing():
                log.info("Camera still exposing after release - waiting in background")
                self.exposing = True
                threading.Thread(target=self._bulb_wait_done, daemon=True).start()
                return "EXPOSING"
            for com in ("getrecview", "getlastjpg"):
                try:
                    r = cam.send_command("exec_takemisc", com=com)
                    if r.content[:2] == b"\xff\xd8":
                        self.last_shot = r.content
                        break
                except Exception as e:
                    log.info("%s: %s", com, e)
            return "Photo taken"

    # ---------- intervallopptak (timelapse) ----------
    def interval_running(self) -> bool:
        return bool(self.interval and self.interval.get("running"))

    def interval_start(self, count: int, every: float, delay: float) -> dict:
        if self.interval_running():
            raise RuntimeError("An interval shoot is already running.")
        if not cam_enabled():
            raise RuntimeError("The camera connection is disabled.")
        if self.recording or self.exposing or self.bulb_busy or self.bursting:
            raise RuntimeError("The camera is busy – wait until the shot/exposure is finished.")
        if not 1 <= every <= 24 * 3600:
            raise ValueError("The interval must be between 1 second and 24 hours.")
        if not 0 <= count <= 99999:
            raise ValueError("Invalid number of shots.")
        if not 0 <= delay <= 24 * 3600:
            raise ValueError("Invalid delay.")
        st = {"running": True, "stopping": False, "count": count, "every": every,
              "delay": delay, "taken": 0, "started": time.time(),
              "next_at": time.time() + delay, "late": 0, "error": None, "ended": None}
        self.interval = st
        log.info("Interval started: %s shots, every %.1f s, starting in %.0f s",
                 count or "∞", every, delay)
        threading.Thread(target=self._interval_run, args=(st,), daemon=True).start()
        return self.interval_status()

    def interval_stop(self) -> None:
        if self.interval_running():
            self.interval["stopping"] = True
            log.info("Interval: stop requested")

    def interval_status(self) -> dict:
        st = self.interval
        if not st:
            return {"running": False}
        out = {k: st[k] for k in ("running", "stopping", "count", "every", "delay",
                                  "taken", "late", "error")}
        out["next_in"] = round(max(0, st["next_at"] - time.time()), 1) if st.get("next_at") else None
        out["elapsed"] = round((st["ended"] or time.time()) - st["started"])
        return out

    def _interval_keepalive(self):
        """Holder overføringen (om5sync) unna mens intervallopptaket pågår."""
        self.last_use = time.time()
        touch_lock()

    def _interval_run(self, st: dict) -> None:
        t0, i, fails = st["next_at"], 0, 0
        # Lange intervaller: slå av live view mellom bildene (sparer batteri),
        # men bare når ingen ser på strømmen.
        def pause_lv():
            return st["every"] >= 20 and self.clients == 0
        try:
            while not st["stopping"] and (st["count"] == 0 or i < st["count"]):
                due = t0 + i * st["every"]
                st["next_at"] = due
                while not st["stopping"]:
                    self._interval_keepalive()
                    if self.exposing or self.bulb_busy:
                        time.sleep(0.5)          # forrige bilde eksponerer/lagres fortsatt
                        continue
                    left = due - time.time()
                    if left <= 0:
                        break
                    if not self.liveview and left <= 6 and cam_enabled():
                        with self.lock:          # live view i god tid før neste bilde
                            if not self.liveview:
                                self.start_liveview()
                    time.sleep(min(0.5, left))
                if st["stopping"]:
                    break
                if not cam_enabled():
                    st["error"] = "Kamerakontakt ble deaktivert"
                    break
                if time.time() - due > 1.5:
                    # For sent (lang eksponering, lagring, feil): ikke ta igjen
                    # tapte bilder i en klump - flytt resten av planen i stedet.
                    st["late"] += 1
                    log.info("Interval shot %d is %.1f s late", i + 1, time.time() - due)
                    t0 += time.time() - due
                st["next_at"] = None
                try:
                    self.shoot()
                    fails = 0
                except Exception as e:
                    fails += 1
                    log.warning("Interval shot %d failed (%d): %s", i + 1, fails, e)
                    if fails >= 3:
                        st["error"] = f"Stopped after 3 errors in a row: {e}"
                        break
                    time.sleep(3)
                    continue
                i += 1
                st["taken"] = i
                if pause_lv() and (st["count"] == 0 or i < st["count"]):
                    while (self.exposing or self.bulb_busy) and not st["stopping"]:
                        self._interval_keepalive()
                        time.sleep(0.5)
                    with self.lock:
                        if self.liveview and not self.exposing and \
                                t0 + i * st["every"] - time.time() > 10:
                            self.stop_liveview()
        except Exception as e:
            log.exception("Interval stopped")
            st["error"] = str(e)
        finally:
            st["running"] = False
            st["next_at"] = None
            st["ended"] = time.time()
            if st["error"]:
                notify_event("intervall", f"Intervallopptaket stoppet etter {st['taken']} bilder: {st['error']}")
            elif st["taken"]:
                notify_event("intervall", f"Intervallopptaket er ferdig: {st['taken']} bilder"
                             + (" (stoppet)" if st["stopping"] else "") + ".")
            log.info("Interval done: %d shots%s", st["taken"],
                     " (stoppet)" if st["stopping"] else "")

    def _refresh_values(self, cam) -> dict:
        """Gyldige verdier avhenger av modus (f.eks. ISO, utløsermodus), så
        lista hentes på nytt hver gang. Oppdaterer også bibliotekets kopi,
        ellers avviser set_camprop verdier som er gyldige i den nye modusen."""
        if cam._action_begin(cam.CamMode.RECORD):
            try:
                desc = cam.xml_query("get_camprop", com="desc", propname="desclist")
            finally:
                cam._action_end()
            desc = desc if isinstance(desc, list) else [desc]
            fresh = {d["propname"]: d["enum"].split() for d in desc
                     if d.get("attribute") == "getset" and "enum" in d}
            if fresh:
                cam.camprop_name2values = fresh
        return cam.get_settable_propnames_and_values()

    def _point(self, x, y) -> str:
        w, h = (int(v) for v in self.lvqty.split("x"))
        if x is None or y is None:
            x = y = 0.5
        return f"{int(x * w):04d}x{int(y * h):04d}"

    def focus(self, x=None, y=None) -> dict:
        """Autofokus på valgt punkt (som å trykke utløseren halvveis)."""
        if self.exposing:
            raise RuntimeError("Cannot focus while an exposure is running (errorcode=3001)")
        with self.lock:
            if not self.liveview:
                self.start_liveview()
                time.sleep(1.5)
            cam = self.camera()
            pt = self._point(x, y)
            w, h = (int(v) for v in self.lvqty.split("x"))
            fx, fy = (0.5, 0.5) if x is None or y is None else (x, y)
            pt320 = f"{int(fx * 320):04d}x{int(fy * 240):04d}"
            # Kameraet ga feil 1001 på takeready alene. Prøv kjente varianter
            # i tur og orden og logg hva som virker.
            attempts = [
                ("assign+takeready", [("assignafframe", pt), ("takeready", pt)]),
                ("takeready 320x240", [("takeready", pt320)]),
                ("assign+takeready 320x240", [("assignafframe", pt320), ("takeready", pt320)]),
            ]
            txt, used, errors = "", None, []
            for name, steps in attempts:
                try:
                    for com, p in steps:
                        r = cam.send_command("exec_takemotion", com=com, point=p)
                        txt = r.text
                    used = name
                    break
                except Exception as e:
                    errors.append(f"{name}: {e}")
                    log.info("Focus %s failed: %s", name, e)
            if used is None:
                # Siste utvei: bare sett AF-punktet, fokus skjer når bildet tas
                try:
                    cam.send_command("exec_takemotion", com="assignafframe", point=pt)
                    return {"ok": True, "focused": None, "assigned_only": True,
                            "raw": "; ".join(errors)[:300]}
                except Exception as e:
                    raise RuntimeError("Focus failed: " + "; ".join(errors + [str(e)]))
            low = txt.lower()
            ok = None
            found = re.findall(r">\s*(ok|ng)\s*<", low)
            if "ng" in found:
                ok = False
            elif "ok" in found:
                ok = True
            log.info("Focus %s (%s): %s", pt, used, txt[:200])
            self.focus_locked = ok is not False
            return {"ok": True, "focused": ok, "method": used, "raw": txt[:300]}

    def release_af(self):
        self.focus_locked = False
        with self.lock:
            if self.cam:
                try:
                    self.cam.send_command("exec_takemotion", com="releaseafframe")
                except Exception as e:
                    log.info("releaseafframe: %s", e)

    def props(self) -> dict:
        with self.lock:
            cam = self.camera()
            try:
                values = self._refresh_values(cam)
            except Exception as e:
                log.info("desclist: %s", e)
                values = cam.get_settable_propnames_and_values()
            out = {}
            for p in PROPS:
                try:
                    out[p] = {"value": cam.get_camprop(p), "values": values.get(p, [])}
                except Exception as e:
                    out[p] = {"value": "", "values": [], "error": str(e)}
            mode_now = out.get("takemode", {}).get("value")
            want = self.sticky.get("takemode")
            if want and mode_now and mode_now != want:
                if self.liveview and time.time() - self.frame_time < 5:
                    # Live view har gått uten avbrudd: modushjulet er vridd.
                    log.info("Mode dial changed to %s - forgetting selected %s", mode_now, want)
                    self.sticky = {}
                else:
                    self._reapply_sticky(cam)
                    out["takemode"]["value"] = cam.get_camprop("takemode")
            for p in MODE_PROPS.get(out.get("takemode", {}).get("value"), []):
                try:
                    out[p] = {"value": cam.get_camprop(p), "values": values.get(p, [])}
                except Exception as e:
                    log.info("%s: %s", p, e)
            return out

    def lv_word(self, fid: int):
        """Første 32-bits ord i et felt fra siste live view-bilde (None om det mangler)."""
        d = parse_ext(self.extension).get(fid, b"")
        return int.from_bytes(d[:4], "big") if len(d) >= 4 else None

    def btype_code(self):
        sf = shutter_field(self.extension)
        return sf[0] - 65536 if sf and sf[0] >= 0xff00 else None

    def _lv_timeout(self) -> float:
        """Ved lang lukkertid (f.eks. 1,6" eller fyrverkeri 4") sender kameraet
        live view-bilder sjeldnere. Vent da lenger før live view startes på nytt."""
        sf = shutter_field(self.extension)
        if sf and sf[0] < 0xff00 and sf[1]:
            return max(8.0, 3 * sf[0] / sf[1] + 4)
        return 8.0

    def lv_exposing(self):
        """Felt 3, bit 0x20: kameraet eksponerer (kartlagt 7.12.2026)."""
        v = self.lv_word(3)
        return None if v is None else bool(v & 0x20)

    def _wait_exposure_end(self, timeout: float) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.lv_exposing() is False and time.time() - self.frame_time < 1.5:
                return True
            time.sleep(0.25)
        return False

    def camprop_safe(self, name):
        try:
            return self.cam.get_camprop(name) if self.cam else "?"
        except Exception:
            return "?"

    def mode(self) -> str:
        """Bare opptaksmodus - rask nok til å spørres ofte."""
        with self.lock:
            return self.camera().get_camprop("takemode")

    def reread_dial(self) -> str:
        """Glem modus valgt på siden og les modushjulet på nytt. Kameraet
        leser hjulet når det går fra avspilling til opptak, så live view
        startes på nytt."""
        with self.lock:
            self.sticky = {}
            was_on = self.liveview
            cam = self.camera()
            if self.liveview:
                self.stop_liveview()
            try:
                cam.send_command("switch_cammode", mode="play")
                time.sleep(0.5)
            except Exception as e:
                log.info("switch play: %s", e)
            if was_on:
                self.start_liveview()
            else:
                cam.send_command("switch_cammode", mode="rec")
            m = cam.get_camprop("takemode")
            log.info("Mode dial re-read: %s", m)
            return m

    def burst(self, action: str, x=None, y=None, held_ms=None) -> dict:
        """Serieopptak: utløseren holdes nede (starttake) til siden slipper
        (stoptake). Uten stoptake tar kameraet bilder til bufferen/kortet er
        fullt (sett 7.12.2026). Sikring: slippes automatisk etter 30 s."""
        with self.lock:
            if action == "start":
                if not self.liveview:
                    self.start_liveview()
                    time.sleep(1.5)
                cam = self.camera()
                args = {"com": "starttake"}
                if not self.focus_locked and x is not None and y is not None:
                    args["point"] = self._point(x, y)
                cam.send_command("exec_takemotion", **args)
                self.focus_locked = False
                self.bursting = time.time()
                started = self.bursting
                log.info("Burst started")

                def guard():
                    time.sleep(30)
                    with self.lock:              # venter til en pågående stopp er ferdig
                        if self.bursting != started:
                            return               # allerede sluppet fra siden
                        log.warning("Burst released automatically after 30 s")
                        self.burst("stop")
                threading.Thread(target=guard, daemon=True).start()
                return {"bursting": True}
            # Kom starten sent fram (kameraet var opptatt), holdes utløseren
            # like lenge som knappen faktisk ble holdt på siden.
            if self.bursting and held_ms:
                rest = held_ms / 1000 - (time.time() - self.bursting)
                if rest > 0.05:
                    log.info("Burst: start was %.1f s late - holding shutter %.1f s more", rest, rest)
                    time.sleep(min(rest, 30))
            r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params={"com": "stoptake"},
                             headers=HEADERS, timeout=15)
            held = time.time() - (self.bursting or time.time())
            self.bursting = 0
            log.info("Burst stopped after %.1f s: %s %s", held, r.status_code, r.text.strip()[:80])
            # Kameraet skriver bufferen til kortet: vent på at det blir ferdig
            # Ingen forhåndsvisning etter serie: kameraet skriver fortsatt mange
            # filer til kortet. Vent i stedet litt ekstra etter at det er ferdig.
            self.exposing = True

            threading.Thread(target=self._bulb_wait_done, kwargs={"fetch": False},
                             daemon=True).start()
            return {"bursting": False}

    def movie(self, action: str) -> dict:
        """Videoopptak: exec_takemotion startmovietake/stopmovietake
        (finnes i kameraets kommandoliste, kartlagt 7.12.2026)."""
        with self.lock:
            if action == "start":
                if not self.liveview:
                    self.start_liveview()
                    time.sleep(1.5)
                self.camera()
                r = None
                for params in ({"com": "startmovietake", "liveview": "on"},
                               {"com": "startmovietake"}):
                    r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params=params,
                                     headers=HEADERS, timeout=10)
                    log.info("Video start %s: %s %s", params, r.status_code, r.text.strip()[:120])
                    if r.ok:
                        self.recording, self.rec_start = True, time.time()
                        return {"recording": True}
                raise RuntimeError(f"The camera did not start recording ({r.status_code}: {r.text.strip()[:100]})")
            r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params={"com": "stopmovietake"},
                             headers=HEADERS, timeout=15)
            log.info("Video stop: %s %s (%.0f s)", r.status_code, r.text.strip()[:120],
                     time.time() - self.rec_start)
            self.recording = False
            self.frame_time = time.time() + 10       # kameraet lagrer filen
            if not r.ok:
                raise RuntimeError(f"The camera answered {r.status_code} to stop: {r.text.strip()[:100]}")
            return {"recording": False}

    def bulb(self, action: str, final: bool = False) -> dict:
        """B-modus og Live Composite, trinn for trinn.
        action="press":   som et trykk på utløseren (starttake)
        action="release": slipp utløseren (stoptake)
        final=True:       avslutt eksponeringen
        Avslutning skjer alltid med stoptake (kartlagt 7.12.2026: avslutter
        både Live Bulb og Live Composite). Det sendes ALDRI et ekstra trykk
        for å avslutte: under støyreduksjon etter en lang eksponering tolker
        kameraet det som en ny eksponering og kan henge seg opp."""
        with self.lock:
            if self.bulb_busy:
                raise RuntimeError("The camera is saving/noise-reducing the previous exposure – wait a moment.")
            first = not self.exposing
            if first:
                # Første trinn: live view må gå (kameraet godtar ikke utløseren uten)
                if not self.liveview:
                    self.start_liveview()
                    time.sleep(1.5)
                self.camera()
            if final:
                return self._bulb_finish()
            if action != "press":
                raise RuntimeError("Unknown step")
            # Vern: et nytt trykk mens kameraet allerede eksponerer (Bulb/Time)
            # er aldri riktig - det kan starte en ny eksponering.
            if not first and self.lv_exposing() and not self._comp_armed():
                raise RuntimeError("The camera is already exposing – use “Stop”.")
            r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params={"com": "starttake"},
                             headers=HEADERS, timeout=15)
            log.info("B mode starttake: %s %s", r.status_code, r.text.strip()[:160])
            if not r.ok:
                raise RuntimeError(f"The camera answered {r.status_code}: {r.text.strip()[:120]}")
            self.exposing = True
            # Hva skjedde? Felt 20 = composite klargjort, felt 3 = eksponerer.
            time.sleep(1.2)
            kind = "comp_ready" if self._comp_armed() else \
                   ("exposing" if self.lv_exposing() else "unknown")
            log.info("B mode state after press: %s", kind)
            return {"state": kind, "raw": r.text.strip()[:200]}

    def _comp_armed(self) -> bool:
        v = self.lv_word(20)
        return bool(v) and (v >> 16) == 1     # 2 dukker opp i SCN - ikke composite

    def _bulb_finish(self) -> dict:
        r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params={"com": "stoptake"},
                         headers=HEADERS, timeout=15)
        log.info("B mode stop with stoptake: %s %s", r.status_code, r.text.strip()[:160])
        if not r.ok:
            raise RuntimeError(f"The camera answered {r.status_code} to stoptake: {r.text.strip()[:120]}")
        # Etter en lang eksponering kan støyreduksjon ta like lang tid som selve
        # eksponeringen. Vent i bakgrunnen og la siden følge med via /api/status.
        self.bulb_busy = True
        threading.Thread(target=self._bulb_wait_done, daemon=True).start()
        return {"state": "processing", "raw": r.text.strip()[:200]}

    def _bulb_wait_done(self, fetch: bool = True):
        """Venter til kameraet er ferdig. Siden holdes «opptatt» til
        forhåndsvisningen er hentet, så ingen innstilling sendes samtidig
        (et modusbytte midt i henting hengte kameraet 7.12.2026)."""
        self.waiting = True
        try:
            t0 = time.time()
            ended = self._wait_exposure_end(15 * 60)
            log.info("Exposure %s after %.0f s", "finished" if ended else "not confirmed finished",
                     time.time() - t0)
            self.frame_time = time.time() + 15      # vakthunden venter litt ekstra
            if not fetch:
                time.sleep(3)                        # kortskriving etter serie
                return
            time.sleep(2)
            for c in ("getrecview", "getlastjpg"):
                try:
                    rr = requests.get(f"{CAMERA}/exec_takemisc.cgi", params={"com": c},
                                      headers=HEADERS, timeout=10)
                    if rr.content[:2] == b"\xff\xd8":
                        self.last_shot = rr.content
                        break
                except Exception as e:
                    log.info("%s: %s", c, e)
                    break                            # svarer ikke: ikke mas på kameraet
        finally:
            self.exposing = False
            self.bulb_busy = False
            self.waiting = False

    def bulb_abort(self) -> None:
        """Nødstopp: slipp utløseren og glem tilstanden."""
        for com in ("stoptake",):
            try:
                r = requests.get(f"{CAMERA}/exec_takemotion.cgi", params={"com": com},
                                 headers=HEADERS, timeout=10)
                log.info("Emergency stop %s: %s %s", com, r.status_code, r.text.strip()[:120])
            except requests.RequestException as e:
                log.info("Emergency stop %s: %s", com, e)
        if not getattr(self, "waiting", False):
            self.exposing = False      # ellers nullstiller ventetråden når kameraet er ferdig

    def set_prop(self, name, value):
        with self.lock:
            cam = self.camera()
            self.grace_until = time.time() + 8     # live view kan stoppe litt ved bytte
            cam.set_camprop(name, value)
            log.info("Set %s=%s", name, value)
            if name == "shutspeedvalue" and str(value).startswith("live"):
                # B-typen: get_camprop melder feil type i B, så sjekk mot koden
                # i live view-dataene (felt 8) at kameraet beholder valget.
                want = {"livecomp": -5, "livetime": -3, "livebulb": -2}.get(value)
                got = None
                for _ in range(10):
                    time.sleep(0.5)
                    got = self.btype_code()
                log.info("Check after 5 s: %s wanted code %s, camera has %s", value, want, got)
                if got is not None and want is not None and got != want:
                    name_now = {-5: "Live Composite", -3: "Live Time", -2: "Live Bulb"}.get(got, got)
                    raise ValueError(f"The camera switched back to {name_now}. "
                                     f"Choose the B type on the camera instead.")
            if name == "takemode":
                self.sticky = {"takemode": value}
            elif name in ("SceneSub", "artfilter2", "exposemovie"):
                self.sticky[name] = value

    # ---- minnekortet ----------------------------------------------------------
    def _card_begin(self):
        """Bla/åpne krever avspillingsmodus: stopp live view først."""
        self.last_use = time.time()
        touch_lock()
        if self.liveview:
            self.stop_liveview()

    def _card_get(self, cmd, **args):
        """Kortkommando. Etter et bilde tatt uten live view står kameraet i
        opptaksmodus og svarer 1001 på miniatyr/visning: bytt til avspilling
        og prøv én gang til. 1001 er ikke tapt forbindelse."""
        cam = self.camera()
        try:
            return cam.send_command(cmd, **args)
        except Exception as e:
            if "errorcode=1001" not in str(e):
                raise
        try:
            cam.send_command("switch_cammode", mode="play")
            time.sleep(0.4)
            return cam.send_command(cmd, **args)
        except Exception as e:
            if "errorcode=1001" in str(e):
                raise ValueError("The camera is not ready to show the image yet")
            raise

    def images(self, fresh: bool = True) -> list:
        with self.lock:
            self._card_begin()
            cam = self.camera()
            try:
                synced = json.loads(SYNC_STATE.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                synced = {}
            out = []
            for f in cam.list_images():
                key = f"{f.file_name}|{f.file_size}|{f.date_time}"
                out.append({"path": f.file_name, "name": f.file_name.rsplit("/", 1)[-1],
                            "size": f.file_size, "time": f.date_time,
                            "on_nas": key in synced})
            out.sort(key=lambda i: (i["time"], i["name"]), reverse=True)
            if fresh:                  # «Les kortet»: stjerner kan ha blitt endret i kameraet
                self.ratings.clear()
                self._heads.clear()
            self._clock_from_card(out)
            return out

    def _clock_from_card(self, files: list) -> None:
        """Nyeste fil på kortet ↔ siste bilde tatt herfra (innen 15 min)."""
        if not files or not self.shot_times or time.time() - self.shot_times[-1] > 900:
            return
        newest = max(files, key=lambda f: f["path"])        # DCF-nummeret øker
        try:
            cam_t = datetime.fromisoformat(newest["time"]).timestamp()
        except (TypeError, ValueError):
            return
        off = cam_t - self.shot_times[-1]
        self.clock = {"offset": round(off), "at": time.time(),
                      "src": "fra " + newest["name"]}
        log.info("Camera clock is off by %+.0f s (from %s)", off, newest["name"])

    def clock_status(self) -> dict:
        try:                    # automatisk stilling gjøres av om5sync
            t = float(json.loads(SYNC_STATUS.read_text()).get("clock_set_at") or 0)
            if t > self.clock["at"]:
                self.clock = {"offset": 0, "at": t,
                              "src": "stilt " + datetime.fromtimestamp(t).strftime("%H:%M")}
        except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
            pass
        return {"offset": self.clock["offset"], "src": self.clock["src"]}

    def head(self, path: str) -> bytes:
        """De første 64 kB av en fil på kortet: der står både EXIF og stjerner."""
        if path in self._heads:
            return self._heads[path]
        with self.lock:
            self._card_begin()
            data = b""
            with requests.get(f"{CAMERA}{path}", headers=HEADERS, stream=True,
                              timeout=(5, 15)) as r:
                r.raise_for_status()
                for chunk in r.iter_content(4096):
                    data += chunk
                    if len(data) >= 65536:
                        break
        if len(self._heads) > 300:
            self._heads.clear()
        self._heads[path] = data
        return data

    def rating(self, path: str):
        """Stjernene står i XMP i starten av filen (ORF ~3 kB, JPG ~40 kB)."""
        if path in self.ratings:
            return self.ratings[path]
        data = self.head(path)
        # JPG har en gammel XMP-kopi inne i EXIF-blokken (alltid 0) og den
        # gjeldende i eget XMP-segment rett etter, ved ca. 40 kB: bruk den siste.
        hits = re.findall(rb'xmp:Rating(?:="|>)\s*(-?\d)', data)
        val = int(hits[-1]) if hits else 0
        self.ratings[path] = max(0, val)
        return self.ratings[path]

    def thumb(self, path) -> bytes:
        if path in self.thumbs:
            return self.thumbs[path]
        with self.lock:
            self._card_begin()
            data = self._card_get("get_thumbnail", DIR=path).content
            if data[:2] != b"\xff\xd8":
                # Ferskt bilde som kameraet ikke er ferdig med - ikke husk feilsvaret
                raise ValueError("The thumbnail is not ready yet")
            if len(self.thumbs) > 500:
                self.thumbs.clear()
            self.thumbs[path] = data
            return data

    def view(self, path) -> bytes:
        with self.lock:
            self._card_begin()
            cam = self.camera()
            for cmd, args in (("get_resizeimg", {"DIR": path, "size": "1600"}),
                              ("get_screennail", {"DIR": path})):
                try:
                    r = self._card_get(cmd, **args)
                    if r.content[:2] == b"\xff\xd8":
                        return r.content
                except Exception as e:
                    log.info("%s %s: %s", cmd, path, e)
            return self.thumb(path)

    def set_clock(self) -> None:
        """Stiller kameraklokka etter containerens klokke (Europe/Oslo)."""
        with self.lock:
            self._card_begin()
            self.camera().set_clock()
            self.clock = {"offset": 0, "at": time.time(),
                          "src": "stilt " + datetime.now().strftime("%H:%M")}
            log.info("Camera clock set")

    def power_off(self) -> None:
        """Slår av kameraet (exec_pwoff, som i OI.Share)."""
        with self.lock:
            if self.liveview:
                self.stop_liveview()
            r = requests.get(f"{CAMERA}/exec_pwoff.cgi", headers=HEADERS, timeout=5)
            log.info("Camera turned off from the page: %s %s", r.status_code, r.text.strip()[:80])
            self.cam = None
            LOCK.unlink(missing_ok=True)

    def erase(self, path) -> None:
        """Sletter en fil på minnekortet (permanent)."""
        with self.lock:
            self._card_begin()
            self.camera().send_command("exec_erase", DIR=path)
            self.thumbs.pop(path, None)
            log.info("Deleted %s from the card", path)

    def info(self) -> dict:
        out = {"lvqty": self.lvqty, "liveview": self.liveview}
        if self.receiver:
            out["lv_good"], out["lv_dropped"] = self.receiver.good, self.receiver.dropped
        # Mistanke (7.12.2026): spørringen om ledig plass får kameraet til å
        # lese B-typen fra menyen på nytt, slik at et valg fra siden forsvinner.
        # I B-modus brukes derfor siste kjente verdi.
        sf = shutter_field(self.extension)
        in_b = bool(sf) and sf[0] >= 0xff00
        if in_b or self.exposing:
            out["free_bytes"] = getattr(self, "_free_cache", None)
            out["free_raw"] = "(ikke spurt i B-modus)"
            r = None
        try:
            if in_b or self.exposing:
                raise requests.RequestException("hoppet over")
            r = requests.get(f"{CAMERA}/get_unusedcapacity.cgi", headers=HEADERS, timeout=3)
            # Svaret er XML, f.eks. <unused>63890000000</unused> - les tallet
            # inne i elementet (ikke "1" fra <?xml version="1.0"?>).
            txt = re.sub(r"<\?xml[^>]*\?>", "", r.text)
            nums = [int(n) for n in re.findall(r">\s*(\d+)\s*<", txt)] or \
                   [int(n) for n in re.findall(r"\d+", txt)]
            out["free_bytes"] = max(nums) if nums else None
            self._free_cache = out["free_bytes"]
            out["free_raw"] = r.text.strip()[:200]
        except requests.RequestException:
            out.setdefault("free_bytes", None)
        # Hvilke data følger med live view-strømmen (navn fra kameraet)
        names = []
        if self.funcids_xml.startswith("<?xml"):
            try:
                for el in ElementTree.fromstring(self.funcids_xml):
                    names.append(dict(el.attrib))
            except ElementTree.ParseError:
                pass
        out["lv_funcids"] = names
        # Rå RTP-utvidelse fra siste live view-bilde, delt i felter
        fields = [{"id": fid, "words": len(data) // 4, "hex": data.hex(),
                   "u32": [int.from_bytes(data[j:j + 4], "big")
                           for j in range(0, len(data) - 3, 4)][:8]}
                  for fid, data in parse_ext(self.extension).items()]
        out["lv_fields"] = fields
        out["lv"] = decode_lv(fields)
        return out


def _s16(v):
    return v - 65536 if v >= 32768 else v


def _s32(v):
    return v - 2**32 if v >= 2**31 else v


def _shutter(num, den):
    if not num or not den:
        return None
    if num >= den:
        return f'{num / den:g}"'
    return f"1/{den / num:g}"


def decode_lv(fields) -> dict:
    """Tolker feltene i live view-strømmen (kartlagt mot OM-5 II, des. 2026).
    Id-ene er funnet ved å sammenligne med kameraets innstillinger."""
    f = {x["id"]: bytes.fromhex(x["hex"]) for x in fields}
    w = lambda b: [int.from_bytes(b[i:i + 4], "big") for i in range(0, len(b) - 3, 4)]
    h = lambda b: [int.from_bytes(b[i:i + 2], "big") for i in range(0, len(b) - 1, 2)]
    out = {}
    if 8 in f and len(f[8]) >= 12:          # lukkertid: maks, min, aktuell (teller/nevner)
        v = h(f[8])
        # I B-modus står det en kode (0xfffb/0xfffb) i stedet for en lukkertid
        out["shutter"] = None if v[4] >= 0xff00 else _shutter(v[4], v[5])
        if v[4] >= 0xff00 and v[4] == v[5]:
            # B-typen som kode (kartlagt 7.12.2026). Kameraet rapporterer ikke
            # B-typen riktig via get_camprop, men denne koden følger menyen.
            code = v[4] - 65536
            out["btype_code"] = code
            # Bekreftet mot kameraet 7.12.2026
            out["btype"] = {-5: "livecomp", -3: "livetime", -2: "livebulb"}.get(code)
        # Raskeste tillatte lukkertid. Med blits montert (uten HSS) senker
        # kameraet denne til synkhastigheten 1/250 - slik oppdages blitsen.
        out["shutter_fastest"] = _shutter(v[2], v[3])
        out["flash_detected"] = bool(v[2]) and v[3] / v[2] <= 320
    if 9 in f:                              # blender: maks, min, aktuell (x10)
        v = w(f[9])
        out["aperture"] = (f"F{v[2] / 10:.1f}" if v[2] < 100 else f"F{v[2] // 10}") if len(v) > 2 else None
        if len(v) > 1:                      # objektivets område ved nåværende zoom
            out["aperture_max"] = v[0] / 10     # minste åpning, f.eks. F22
            out["aperture_min"] = v[1] / 10     # største åpning, f.eks. F4.0
    if 10 in f:                             # eksp.komp.: maks, min, aktuell (x10)
        v = [_s32(x) for x in w(f[10])]
        out["expcomp"] = f"{v[2] / 10:+.1f}" if len(v) > 2 else None
    if 12 in f:                             # ISO (aktuell)
        v = w(f[12])
        out["iso"] = str(v[0]) if v and v[0] else "Auto"
        out["iso_flags"] = v[1] if len(v) > 1 else None   # endret seg da blitsen ble montert
    if 18 in f:                             # zoom: ?, korteste, aktuell, lengste (mm)
        v = h(f[18])                        # kartlagt 7.12.2026: 12-45 mm gir 8, 12, 12..45, 45
        if len(v) >= 4:
            out["focal_mm"] = v[2]
            out["focal_range"] = f"{v[1]}–{v[3]} mm"
    if 5 in f:                              # gjenværende bilder på kortet
        out["shots_left"] = w(f[5])[0]
    if 19 in f:                             # gjenværende videotid (sekunder)
        out["movie_left_s"] = w(f[19])[0]
    if 6 in f:                              # temperaturvarsel
        out["temp_warning"] = bool(w(f[6])[0])
    if 16 in f:                             # kameraets eksponeringsvarsel (tolket)
        out["expwarn"] = w(f[16])[0]
    if 14 in f:                             # sideforhold
        v = h(f[14])
        out["aspect"] = f"{v[0]}:{v[1]}" if len(v) == 2 else None
    return out


T = Tether()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, data, ctype="image/jpeg", cache=False, filename=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def _guard(self, fn):
        try:
            return fn()
        except ValueError as e:
            # Kameraet sa nei til en innstilling - forbindelsen er i orden
            self._json({"ok": False, "error": str(e)}, 409)
        except Exception as e:
            if "errorcode=3001" in str(e) or "errorcode=1005" in str(e):
                # Kameraet er opptatt (eksponering/Live Composite pågår) - ikke koble fra
                self._json({"ok": False, "busy": True,
                            "error": "The camera is busy – an exposure or Live Composite is running."}, 409)
                return
            T.reset(str(e))
            self._json({"ok": False, "error": str(e)}, 503)

    def _path(self, q):
        p = q.get("path", [""])[0]
        if not PATH_OK.match(p):
            self.send_error(400, "Ugyldig sti")
            return None
        return p

    # Kall som snakker med kameraet. Under en eksponering svarer kameraet
    # med feil (1005) eller henger, så de avvises her uten å spørre det.
    BUSY_PATHS = {"/api/props", "/api/mode", "/api/allprops", "/api/images", "/api/thumb",
                  "/api/view", "/api/file", "/api/liveview/start", "/api/liveview/stop",
                  "/api/shoot", "/api/setclock", "/api/erase", "/api/focus",
                  "/api/rereaddial", "/api/afrelease", "/api/prop", "/api/sync/now", "/api/poweroff",
                  "/api/sync/files", "/api/ratings", "/api/meta"}

    # Det som ikke kan kjøres mens intervallopptaket bruker kameraet
    # (innstillinger og live view er tillatt).
    INTERVAL_BLOCK = {"/api/images", "/api/thumb", "/api/ratings", "/api/meta", "/api/view", "/api/file", "/api/erase",
                      "/api/sync/now", "/api/sync/files", "/api/liveview/stop", "/api/setclock",
                      "/api/poweroff", "/api/mode", "/api/movie", "/api/burst", "/api/bulb",
                      "/api/shoot", "/api/enabled"}

    def _busy(self, path) -> bool:
        if path in self.BUSY_PATHS | {"/api/bulb", "/api/movie", "/api/burst", "/api/info", "/api/mode", "/stream.mjpg", "/api/last.jpg"} \
                and not cam_enabled():
            self._json({"ok": False, "disabled": True,
                        "error": "The camera is disabled on this page. Turn it back on at the top."}, 409)
            return True
        if T.interval_running() and path in self.INTERVAL_BLOCK:
            self._json({"ok": False, "busy": True,
                        "error": "An interval shoot is running – stop it first."}, 409)
            return True
        if (T.exposing or T.bulb_busy or T.recording) and path in self.BUSY_PATHS:
            self._json({"ok": False, "busy": True,
                        "error": ("Video recording is running – stop it first." if T.recording else
                                  "The camera is exposing or saving – wait, or stop the exposure.")}, 409)
            return True
        return False

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        passive = u.path == "/stream.mjpg" and "passive=1" in u.query
        if not passive and self._busy(u.path):
            return
        if u.path == "/":
            body = (Path(__file__).parent / "om5tether.html").read_bytes()
            self._bytes(body, "text/html; charset=utf-8")
        elif u.path == "/api/status":
            # Under eksponering spørres ikke kameraet (det er opptatt).
            en = cam_enabled()
            self._json({"enabled": en, "wifi_control": False,
                        "reachable": False if not en else (True if T.exposing else T.reachable()),
                        "liveview": T.liveview, "exposing": T.exposing,
                        "bulb_busy": T.bulb_busy, "recording": T.recording,
                        "rec_s": round(time.time() - T.rec_start) if T.recording else 0, "has_last_t": T.last_shot is not None,
                        "lv_error": T.lv_error,
                        "lvqty": T.lvqty, "connected": T.cam is not None,
                        "has_last": T.last_shot is not None,
                        "interval": T.interval_status(), "clock": T.clock_status(),
                        "card_gen": T.card_gen})
        elif u.path == "/api/onnas":
            # Hvilke filer på kortet som er hentet (fra overføringens liste,
            # uten å spørre kameraet).
            try:
                synced = json.loads(SYNC_STATE.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                synced = {}
            self._json({"paths": sorted({k.split("|", 1)[0] for k in synced})})
        elif u.path == "/api/sync":
            try:
                self._json(json.loads(SYNC_STATUS.read_text()))
            except (FileNotFoundError, json.JSONDecodeError):
                self._json({"state": "ukjent"})
        elif u.path == "/api/props":
            self._guard(lambda: self._json(T.props()))
        elif u.path == "/api/sync/settings":
            c = read_sync_control()
            try:
                st = json.loads(SYNC_STATUS.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                st = {}
            self._json({"auto": c.get("auto", True), "editable": TARGET_EDITABLE,
                        "auto_clock": bool(c.get("auto_clock")),
                        "auto_poweroff": bool(c.get("auto_poweroff")),
                        "target": c.get("target") or st.get("target") or ""})
        elif u.path == "/api/mode":
            self._guard(lambda: self._json({"takemode": T.mode()}))
        elif u.path == "/api/allprops":
            self._guard(lambda: self._json(T.camera().get_settable_propnames_and_values()))
        elif u.path == "/api/info":
            self._json(T.info())
        elif u.path == "/api/images":
            self._guard(lambda: self._json(T.images(fresh=q.get("fresh", ["1"])[0] != "0")))
        elif u.path == "/api/meta":
            p = self._path(q)
            if p:
                def run():
                    out = {"exif": {}, "rating_cam": None}
                    if not p.upper().endswith((".MOV", ".MP4")):
                        h = T.head(p)
                        out["exif"] = parse_exif(h)
                        out["rating_cam"] = T.rating(p)
                    self._json(out)
                self._guard(run)
        elif u.path in ("/api/thumb", "/api/view"):
            p = self._path(q)
            if p:
                fn = T.thumb if u.path == "/api/thumb" else T.view
                self._guard(lambda: self._bytes(fn(p), cache=True))
        elif u.path == "/api/file":
            p = self._path(q)
            if p:
                self._guard(lambda: self._original(p))
        elif u.path == "/api/last.jpg":
            if not T.last_shot:
                self.send_error(404)
                return
            self._bytes(T.last_shot)
        elif u.path == "/stream.mjpg":
            self._stream(passive=q.get("passive", ["0"])[0] == "1")
        else:
            self.send_error(404)

    def _original(self, p):
        with T.lock:
            T._card_begin()
            r = requests.get(f"{CAMERA}{p}", headers=HEADERS, stream=True, timeout=(5, 60))
            r.raise_for_status()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{p.rsplit("/", 1)[-1]}"')
            if r.headers.get("Content-Length"):
                self.send_header("Content-Length", r.headers["Content-Length"])
            self.end_headers()
            for chunk in r.iter_content(256 * 1024):
                self.wfile.write(chunk)
                T.last_use = time.time()

    CARD_CHANGERS = {"/api/shoot", "/api/burst", "/api/movie", "/api/bulb", "/api/erase"}

    def do_POST(self):
        u = urlparse(self.path)
        if u.path in self.CARD_CHANGERS:
            T.card_gen += 1                     # minnekortsiden leser kortet på nytt
        # Bare siden selv får styre kameraet. Andre nettsider kan ikke sende
        # denne headeren uten at nettleseren først spør serveren (og får nei).
        if self.headers.get("X-OM5") != "1":
            self._json({"ok": False, "error": "The request did not come from the OM Tether page."}, 403)
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "Invalid request."}, 400)
            return
        if not isinstance(data, dict):
            data = {}
        if self._busy(u.path):
            return
        if u.path == "/api/liveview/start":
            self._guard(lambda: (T.start_liveview(data.get("lvqty")),
                                 self._json({"ok": True})))
        elif u.path == "/api/liveview/stop":
            self._guard(lambda: (T.stop_liveview(), self._json({"ok": True})))
        elif u.path == "/api/shoot":
            self._guard(lambda: self._json(
                (lambda m: {"ok": True, "exposing": m == "EXPOSING",
                            "msg": "The camera is still exposing …" if m == "EXPOSING" else m})(
                    T.shoot(data.get("x"), data.get("y")))))
        elif u.path == "/api/setclock":
            self._guard(lambda: (T.set_clock(), self._json({"ok": True})))
        elif u.path == "/api/erase":
            paths = data.get("paths") or []
            if not paths or not all(PATH_OK.match(p) for p in paths):
                self.send_error(400, "Ugyldig sti")
                return

            def run():
                before = {i["path"] for i in T.images(fresh=False)}
                for p in paths:
                    if p not in before:
                        continue                  # allerede borte
                    # Én feil skal ikke stoppe resten. Kameraet sletter RAW og
                    # JPG av samme bilde sammen: tvillingen svarer da 2001.
                    for attempt in range(3):
                        try:
                            T.erase(p)
                            break
                        except Exception as e:
                            if "errorcode=2001" in str(e):
                                log.info("%s was already gone (deleted together with its RAW/JPG twin)", p)
                                break
                            log.info("Deleting %s, attempt %d: %s", p, attempt + 1, e)
                            time.sleep(0.8)
                    time.sleep(0.3)
                # Fasit: hva ligger faktisk igjen på kortet?
                remaining = {i["path"] for i in T.images(fresh=False)}
                deleted = [p for p in paths if p not in remaining]
                still = [p for p in paths if p in remaining]
                also = sorted(before - remaining - set(paths))   # tatt med av kameraet
                if also:
                    log.warning("The camera also deleted: %s", ", ".join(also))
                self._json({"ok": not still, "deleted": deleted, "failed": still, "also": also})
            self._guard(run)
        elif u.path == "/api/focus":
            self._guard(lambda: self._json(T.focus(data.get("x"), data.get("y"))))
        elif u.path == "/api/enabled":
            on = bool(data.get("on"))
            if not on:
                if T.exposing:
                    self._json({"ok": False, "error": "The camera is exposing – stop it first."}, 409)
                    return
                T.liveview and T.stop_liveview()
                write_sync_control(enabled=False)
                T.reset("disabled from the page")
            else:
                write_sync_control(enabled=True)
            log.info("Camera %s from the page", "enabled" if on else "disabled")
            SYNC_WAKE.parent.mkdir(parents=True, exist_ok=True)
            SYNC_WAKE.touch()
            self._json({"ok": True, "enabled": on})
        elif u.path == "/api/sync/auto":
            c = write_sync_control(auto=bool(data.get("on")))
            log.info("Automatic transfer %s", "on" if c["auto"] else "off")
            SYNC_WAKE.parent.mkdir(parents=True, exist_ok=True)
            SYNC_WAKE.touch()                    # oppdater status med en gang
            self._json({"ok": True, "auto": c["auto"]})
        elif u.path == "/api/ratings":
            paths = [p for p in (data.get("paths") or [])[:50]
                     if isinstance(p, str) and PATH_OK.match(p)
                     and not p.upper().endswith((".MOV", ".MP4"))]
            def run():
                out = {}
                for p in paths:
                    try:
                        out[p] = T.rating(p)
                    except requests.RequestException as e:
                        log.info("Rating %s: %s", p, e)
                self._json({"ok": True, "ratings": out})
            self._guard(run)
        elif u.path == "/api/sync/option":
            name = data.get("name")
            if name not in ("auto_clock", "auto_poweroff"):
                self._json({"ok": False, "error": "Unknown option."}, 400)
                return
            c = write_sync_control(**{name: bool(data.get("on"))})
            log.info("Option %s %s", name, "on" if c[name] else "off")
            self._json({"ok": True, name: c[name]})
        elif u.path == "/api/interval":
            if data.get("action") == "stop":
                T.interval_stop()
                self._json({"ok": True, **T.interval_status()})
                return
            try:
                st = T.interval_start(int(data.get("count", 0)), float(data.get("every", 0)),
                                      float(data.get("delay", 0)))
                self._json({"ok": True, **st})
            except (ValueError, RuntimeError, TypeError) as e:
                self._json({"ok": False, "error": str(e)}, 400)
        elif u.path == "/api/poweroff":
            self._guard(lambda: (T.power_off(), self._json({"ok": True})))
        elif u.path == "/api/sync/now":
            # Live view og overføring kan ikke gå samtidig: stopp live view
            # og fjern låsen, så starter hentingen med en gang.
            T.last_use = 0
            if T.liveview:
                T.stop_liveview()
            LOCK.unlink(missing_ok=True)
            SYNC_NOW.parent.mkdir(parents=True, exist_ok=True)
            SYNC_NOW.touch()
            log.info("Transfer started from the page")
            self._json({"ok": True})
        elif u.path == "/api/sync/files":
            # Manuell overføring av valgte filer fra minnekortsiden
            paths = [p for p in (data.get("paths") or []) if isinstance(p, str) and PATH_OK.match(p)]
            if not paths:
                self._json({"ok": False, "error": "No valid files selected."}, 400)
                return
            try:
                old = json.loads(SYNC_REQUEST.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                old = []
            want = list(dict.fromkeys(old + paths))
            SYNC_REQUEST.parent.mkdir(parents=True, exist_ok=True)
            SYNC_REQUEST.write_text(json.dumps(want), encoding="utf-8")
            T.last_use = 0
            if T.liveview:
                T.stop_liveview()
            LOCK.unlink(missing_ok=True)
            SYNC_NOW.touch()
            log.info("Manual transfer of %d files requested", len(paths))
            self._json({"ok": True, "queued": len(want)})
        elif u.path == "/api/burst":
            self._guard(lambda: self._json({"ok": True, **T.burst(data.get("action", "start"),
                                                                     data.get("x"), data.get("y"),
                                                                     data.get("held_ms"))}))
        elif u.path == "/api/movie":
            self._guard(lambda: self._json({"ok": True, **T.movie(data.get("action", "start"))}))
        elif u.path == "/api/sync/target":
            if not TARGET_EDITABLE:
                self._json({"ok": False, "error": "The folder cannot be changed here."}, 400)
                return
            try:
                t = check_target(str(data.get("target", "")).strip())
            except Exception as e:
                self._json({"ok": False, "error": f"Cannot use the folder: {e}"}, 400)
                return
            write_sync_control(target=t)
            log.info("New photo folder: %s", t)
            SYNC_WAKE.parent.mkdir(parents=True, exist_ok=True)
            SYNC_WAKE.touch()
            self._json({"ok": True, "target": t})
        elif u.path == "/api/sync/browse":
            if not TARGET_EDITABLE:
                self.send_error(404)
                return
            try:
                self._json({"ok": True, "path": browse_folder(str(data.get("start", "")))})
            except Exception as e:
                self._json({"ok": False, "error": f"The folder picker could not be opened: {e}"}, 500)
        elif u.path == "/api/rereaddial":
            self._guard(lambda: self._json({"ok": True, "takemode": T.reread_dial()}))
        elif u.path == "/api/afrelease":
            T.release_af()
            self._json({"ok": True})
        elif u.path == "/api/bulb":
            act = data.get("action")
            if act == "abort":
                T.bulb_abort()
                self._json({"ok": True})
                return
            if act not in ("press", "release"):
                self.send_error(400)
                return
            try:
                self._json({"ok": True, **T.bulb(act, bool(data.get("final")))})
            except Exception as e:
                # Ikke koble fra midt i en eksponering - bare meld feilen.
                log.info("B mode error: %s", e)
                self._json({"ok": False, "error": str(e)}, 409)
        elif u.path == "/api/prop":
            self._guard(lambda: (T.set_prop(data["name"], data["value"]),
                                 self._json({"ok": True})))
        else:
            self.send_error(404)

    def _stream(self, passive=False):
        """passive: does not start live view itself."""
        if not passive:
            try:
                if not T.liveview:
                    T.start_liveview()
            except Exception as e:
                T.reset(str(e))
                self.send_error(503, str(e))
                return
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        counted = False
        last = None
        idle_sent = 0.0

        def send(jpg):
            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                             + f"Content-Length: {len(jpg)}\r\n\r\n".encode()
                             + jpg + b"\r\n")
        try:
            while True:
                if T.liveview:
                    if not counted:
                        T.clients += 1
                        T.passive_clients += passive
                        counted = True
                    with T.frame_cond:
                        T.frame_cond.wait(timeout=5)
                        frame = T.frame
                    T.last_client = time.time()
                    if frame is None or frame is last:
                        continue
                    last = frame
                    send(frame)
                else:
                    if not passive:
                        break
                    if counted:
                        T.clients -= 1
                        T.passive_clients -= passive
                        counted = False
                    last = None
                    if time.time() - idle_sent > 5:
                        ph = placeholder_jpeg()
                        if ph:
                            send(ph)
                        idle_sent = time.time()
                    time.sleep(1)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if counted:
                T.clients -= 1
                T.passive_clients -= passive
            T.last_client = time.time()


def placeholder_jpeg(text="Live view off") -> bytes:
    """Black image with text."""
    global _PLACEHOLDER
    if _PLACEHOLDER is None:
        try:
            from io import BytesIO
            from PIL import Image, ImageDraw
            im = Image.new("RGB", (640, 480), (0, 0, 0))
            d = ImageDraw.Draw(im)
            try:
                from PIL import ImageFont
                f = ImageFont.load_default(size=28)
            except Exception:
                f = None
            d.text((320, 240), text, fill=(150, 150, 150), anchor="mm", font=f)
            b = BytesIO(); im.save(b, "JPEG", quality=80)
            _PLACEHOLDER = b.getvalue()
        except Exception:
            _PLACEHOLDER = b""
    return _PLACEHOLDER


_PLACEHOLDER = None


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    LOCK.unlink(missing_ok=True)
    log.info("OM Tether on port %d", PORT_HTTP)
    ThreadingHTTPServer((BIND, PORT_HTTP), Handler).serve_forever()


if __name__ == "__main__":
    main()
