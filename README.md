# OM Tether

Remote control and photo transfer for the **OM System OM-5 Mark II** over the
camera's own Wi-Fi, in your web browser. Other OM System / Olympus cameras that
use the same smartphone Wi-Fi protocol (OI.Share / OM Image Share) will
probably work too, but are **untested**.

Languages: English, Norsk, Svenska, Dansk, Suomi, Deutsch, Español, Français
(chosen automatically from the browser; change it at the top right).

![OM Tether live view](screenshots/live-view.png)

## What it does

- **Live view** with grid, exposure line, histogram, highlight/shadow warning,
  magnifier (2×/4×/8×) and focus peaking. Click in the image to focus there;
  right-click for magnifier and peaking.
- **Take photos**, burst, video, B mode (Live Bulb / Live Time / Live
  Composite), interval shooting, camera settings.
- **Memory card**: browse, view photos with shooting data and in-camera star
  ratings, download, delete.
- **Automatic transfer** of new photos and videos to a folder on your
  computer, sorted as `year/month` (e.g. `2026/01`). Nothing is ever deleted
  from the card by the transfer.
- Set the camera clock, turn the camera off.

Everything runs on your own computer. Nothing is sent anywhere else.

## Install

You need **Python 3.10 or newer** (https://www.python.org/downloads/).

**Windows:** run `install-windows.bat` once (answer *Yes* to the firewall
question – live view comes in from the camera as UDP). Start with
`start-windows.bat`.

**macOS:** run `install-mac.command` once (right-click → *Open* the first
time if macOS blocks it). Start with `start-mac.command`. When macOS asks
whether Python may accept incoming connections, choose *Allow*.

## Connecting to the camera

1. Turn on Wi-Fi on the camera (the smartphone connection).
2. Connect the computer to the camera's Wi-Fi network (the name and password
   are shown on the camera's screen).
   - **Windows:** after you have connected once, `start-windows.bat` finds and
     connects to the camera's network by itself, and stops Windows from
     switching back to your home network while tethering.
   - **macOS:** connect from the Wi-Fi menu each time.
3. Start OM Tether. The page opens at http://localhost:8080

While connected to the camera, the computer has no internet through Wi-Fi.

## Uninstall

**Windows:** run `uninstall-windows.bat`, then delete the folder.
**macOS:** run `uninstall-mac.command`, then move the folder to the Trash.
Transferred photos are never deleted.

## Settings

Choose the photo folder on the page (*Transfer to computer → Saved in*).
`omtether.json` (created on first start) holds the start values: folder,
automatic transfer on/off, check interval and port.

---

# OM Tether (norsk)

Fjernstyring og bildeoverføring for **OM System OM-5 Mark II** over kameraets
eget Wi-Fi, i nettleseren. Andre OM System/Olympus-kameraer med samme
mobil-protokoll virker trolig, men er **ikke testet**.

**Installer:** Windows: kjør `install-windows.bat` én gang og start med
`start-windows.bat`. macOS: kjør `install-mac.command` én gang og start med
`start-mac.command`. Krever Python 3.10 eller nyere.

**Koble til:** slå på Wi-Fi i kameraet og koble datamaskinen til kameraets
nett (navn og passord vises på kameraet). På Windows kobler programmet til
selv neste gang. Bildene lagres i mappen du velger, sortert i `år/måned`.

**Avinstaller:** kjør `uninstall-windows.bat` / `uninstall-mac.command` og slett
mappen. Overførte bilder slettes aldri.
