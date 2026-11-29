"""WiiM volume follows a HomePod, with a per-preset correction curve, plus a small web UI.

- The active preset (Table / Salon / Film...) is read from the WiiM's SyncPlayExtraDelay,
  the value the Homebridge "Sync WiiM" TV sets.
- WiiM volume = curve(HomePod volume). A preset's curve is its calibration points
  (HomePod -> WiiM, linear in between); with no points, it is HomePod x (1 + percent/100).
- The HomePod is the master: the WiiM is pushed only when the HomePod volume or the
  preset changes. A manual WiiM change stays until then (or until "Resync").
- Config lives in $DATA_DIR/config.json and is edited from the UI on $PORT.
"""

import asyncio
import collections
import ipaddress
import json
import logging
import os
import ssl
import time
import urllib.request
from pathlib import Path

import pyatv
import pyatv.interface
from aiohttp import web

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONF_FILE = DATA_DIR / "config.json"
PORT = int(os.environ.get("PORT", "8089"))
HERE = Path(__file__).resolve().parent

DEFAULT_CONF = {
    "homepod": os.environ.get("HOMEPOD", ""),    # name (e.g. "Cuisine") or IP
    "wiim_host": os.environ.get("WIIM_HOST", ""),
    "sync_enabled": True,
    "only_when_airplay": True,
    "dry_run": False,
    "presets": [
        {"name": "Table", "delay": -1.11, "percent": 10, "points": []},
        {"name": "Salon", "delay": -0.87, "percent": 0, "points": []},
        {"name": "Film", "delay": -0.75, "percent": -10, "points": []},
    ],
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("volsync")
logging.getLogger("pyatv").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE


# ---------------------------------------------------------------- config

def load_conf():
    if CONF_FILE.exists():
        conf = json.loads(CONF_FILE.read_text())
        if "homepod_host" in conf and "homepod" not in conf:  # older config files
            conf["homepod"] = conf.pop("homepod_host")
        return {**DEFAULT_CONF, **conf}
    return json.loads(json.dumps(DEFAULT_CONF))


def save_conf():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONF_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(CONF, indent=2, ensure_ascii=False))
    tmp.replace(CONF_FILE)


CONF = load_conf()

# ---------------------------------------------------------------- state

STATE = {
    "homepod_name": None,
    "homepod_connected": False,
    "homepod_volume": None,   # None until the HomePod reports a change
    "wiim_volume": None,
    "wiim_delay": None,
    "wiim_airplay": False,
    "wiim_reachable": False,
    "preset": None,
    "target": None,
    "override": False,        # WiiM volume changed by someone else since our last push
    "last_push": None,
}
EVENTS = collections.deque(maxlen=40)
WAKE = None  # asyncio.Event, created inside the running loop
SYNC = {"last_key": None, "last_sent": None, "rev": 0}


def event(msg):
    log.info(msg)
    EVENTS.appendleft(f"{time.strftime('%H:%M:%S')} {msg}")


def find_preset(name=None, delay=None):
    for p in CONF["presets"]:
        if name is not None and p["name"] == name:
            return p
        if delay is not None and abs(float(p["delay"]) - float(delay)) < 0.001:
            return p
    return None


def curve(preset, hp):
    """WiiM volume for a HomePod volume under a preset (0-100, rounded)."""
    factor = 1 + float(preset.get("percent", 0)) / 100
    pts = sorted((float(h), float(w)) for h, w in preset.get("points", []))
    if not pts:
        value = hp * factor
    else:
        if pts[0][0] > 0:
            pts.insert(0, (0.0, 0.0))
        if hp >= pts[-1][0]:
            h, w = pts[-1]
            value = hp * (w / h) if h > 0 else hp * factor
        else:
            value = pts[0][1]
            for (h1, w1), (h2, w2) in zip(pts, pts[1:]):
                if h1 <= hp <= h2:
                    value = w1 + (w2 - w1) * (hp - h1) / (h2 - h1) if h2 > h1 else w2
                    break
    return max(0, min(100, round(value)))


# ---------------------------------------------------------------- WiiM

def wiim(command):
    if not CONF["wiim_host"]:
        raise RuntimeError("adresse de la WiiM non réglée")
    url = f"https://{CONF['wiim_host']}/httpapi.asp?command={command}"
    with urllib.request.urlopen(url, timeout=3, context=_SSL) as r:
        return r.read().decode()


def read_wiim():
    delay = json.loads(wiim("GetSyncPlayExtraDelay"))["SyncPlayExtraDelay"]
    status = json.loads(wiim("getPlayerStatus"))
    return float(delay), status


async def wiim_poller():
    loop = asyncio.get_running_loop()
    while True:
        try:
            delay, status = await loop.run_in_executor(None, read_wiim)
            vol = int(status.get("vol", 0))
            preset = find_preset(delay=delay)
            name = preset["name"] if preset else None
            if name != STATE["preset"]:
                event(f"preset: {name or 'aucun (délai ' + str(delay) + ')'}")
                WAKE.set()
            airplay = status.get("status") == "play" and status.get("mode") == "1"
            if airplay != STATE["wiim_airplay"]:
                event("WiiM: lecture AirPlay" if airplay else "WiiM: pas en lecture AirPlay")
                WAKE.set()
            if SYNC["last_sent"] is not None and vol != SYNC["last_sent"] and not STATE["override"]:
                STATE["override"] = True
                event(f"WiiM réglée à la main: {vol} (gardé jusqu'au prochain changement du HomePod)")
            STATE.update(wiim_delay=delay, wiim_volume=vol, wiim_airplay=airplay,
                         preset=name, wiim_reachable=True)
        except Exception as e:
            if STATE["wiim_reachable"]:
                event(f"WiiM injoignable: {e}")
            STATE["wiim_reachable"] = False
        await asyncio.sleep(2)


# ---------------------------------------------------------------- HomePod

class VolumeListener(pyatv.interface.AudioListener):
    def volume_update(self, old_level, new_level):
        STATE["homepod_volume"] = float(new_level)
        WAKE.set()

    def outputdevices_update(self, old_devices, new_devices):
        pass

    def volume_device_update(self, output_device, old_level, new_level):
        pass


class ConnectionListener(pyatv.interface.DeviceListener):
    def __init__(self):
        self.lost = False

    def connection_lost(self, exception):
        self.lost = True

    def connection_closed(self):
        self.lost = True


def is_ip(value):
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


async def find_homepod(loop, wanted):
    """Find a HomePod by IP, or by name over mDNS (so its IP may change)."""
    if is_ip(wanted):
        confs = await pyatv.scan(loop, hosts=[wanted], timeout=5)
        return confs[0] if confs else None
    for c in await pyatv.scan(loop, timeout=5):
        if c.name.casefold() == wanted.casefold():
            return c
    return None


async def homepod_connection():
    loop = asyncio.get_running_loop()
    while True:
        wanted = CONF["homepod"].strip()
        atv = None
        try:
            if not wanted:
                await asyncio.sleep(2)
                continue
            found = await find_homepod(loop, wanted)
            if not found:
                raise RuntimeError(f"« {wanted} » introuvable sur le réseau")
            host = str(found.address)
            atv = await pyatv.connect(found, loop)
            vol_listener, conn = VolumeListener(), ConnectionListener()  # pyatv holds weak refs
            atv.audio.listener = vol_listener
            atv.listener = conn
            STATE.update(homepod_name=found.name, homepod_connected=True, homepod_volume=None)
            event(f"connecté à {found.name} ({host}); volume connu au premier changement")
            initial = atv.audio.volume
            while not conn.lost and CONF["homepod"].strip() == wanted:
                await asyncio.sleep(1)
                # Fallback in case a change is missed by the listener
                if STATE["homepod_volume"] is None and atv.audio.volume != initial:
                    STATE["homepod_volume"] = float(atv.audio.volume)
                    WAKE.set()
            if conn.lost:
                event("connexion au HomePod perdue")
        except Exception as e:
            event(f"HomePod: {e}; nouvel essai dans 10 s")
            await asyncio.sleep(10)
        finally:
            STATE.update(homepod_connected=False, homepod_volume=None)
            if atv:
                atv.close()


# ---------------------------------------------------------------- sync

async def sync_worker():
    loop = asyncio.get_running_loop()
    while True:
        try:
            await asyncio.wait_for(WAKE.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        WAKE.clear()
        hp, preset = STATE["homepod_volume"], find_preset(name=STATE["preset"])
        if hp is None or preset is None:
            STATE["target"] = None
            continue
        target = curve(preset, hp)
        STATE["target"] = target
        if not CONF["sync_enabled"]:
            continue
        if CONF["only_when_airplay"] and not STATE["wiim_airplay"]:
            SYNC["last_key"] = None  # resync as soon as AirPlay starts again
            continue
        key = (round(hp, 1), preset["name"], SYNC["rev"])
        if key == SYNC["last_key"]:
            continue
        SYNC["last_key"] = key
        if target == STATE["wiim_volume"] and not STATE["override"]:
            SYNC["last_sent"] = target
            continue
        dry = CONF["dry_run"]
        event(f"HomePod {hp:.0f} · {preset['name']} → WiiM {target}" + (" [simulation]" if dry else ""))
        if not dry:
            try:
                await loop.run_in_executor(None, wiim, f"setPlayerCmd:vol:{target}")
                SYNC["last_sent"] = target
                STATE.update(wiim_volume=target, override=False, last_push=time.time())
            except Exception as e:
                event(f"échec de l'envoi à la WiiM: {e}")
                SYNC["last_key"] = None


# ---------------------------------------------------------------- web

async def index(request):
    return web.FileResponse(HERE / "index.html")


async def api_state(request):
    presets = [{**p, "curve": [curve(p, h) for h in range(0, 101, 5)]} for p in CONF["presets"]]
    return web.json_response({"state": STATE, "conf": {**CONF, "presets": presets},
                              "events": list(EVENTS)})


async def api_config(request):
    body = await request.json()
    for key in ("homepod", "wiim_host"):
        if key in body:
            CONF[key] = str(body[key]).strip()
    for key in ("sync_enabled", "only_when_airplay", "dry_run"):
        if key in body:
            CONF[key] = bool(body[key])
    if "presets" in body:
        CONF["presets"] = [{
            "name": str(p["name"]).strip(),
            "delay": float(p["delay"]),
            "percent": float(p.get("percent", 0)),
            "points": [[float(h), float(w)] for h, w in p.get("points", [])],
        } for p in body["presets"]]
    save_conf()
    SYNC["rev"] += 1
    WAKE.set()
    event("réglages enregistrés")
    return web.json_response({"ok": True})


async def api_point(request):
    """Save (current HomePod volume -> current WiiM volume) as a point of the active preset."""
    body = await request.json() if request.can_read_body else {}
    preset = find_preset(name=body.get("preset") or STATE["preset"])
    hp, w = STATE["homepod_volume"], STATE["wiim_volume"]
    if preset is None or hp is None or w is None:
        return web.json_response({"ok": False, "error": "preset, volume HomePod ou WiiM inconnu"}, status=400)
    pts = [pt for pt in preset["points"] if abs(pt[0] - hp) >= 1]
    pts.append([round(hp, 1), float(w)])
    preset["points"] = sorted(pts)
    save_conf()
    SYNC["rev"] += 1
    SYNC["last_key"] = (round(hp, 1), preset["name"], SYNC["rev"])  # don't re-push what was just saved
    SYNC["last_sent"] = w
    STATE["override"] = False
    event(f"point enregistré pour {preset['name']}: HomePod {hp:.0f} → WiiM {w}")
    return web.json_response({"ok": True})


async def api_point_delete(request):
    body = await request.json()
    preset = find_preset(name=body["preset"])
    if preset:
        idx = int(body["index"])
        if 0 <= idx < len(preset["points"]):
            h, w = preset["points"].pop(idx)
            save_conf()
            SYNC["rev"] += 1
            WAKE.set()
            event(f"point supprimé pour {preset['name']}: {h:.0f} → {w:.0f}")
    return web.json_response({"ok": True})


async def api_resync(request):
    SYNC["last_key"] = None
    STATE["override"] = False
    WAKE.set()
    event("resynchronisation demandée")
    return web.json_response({"ok": True})


async def api_scan(request):
    confs = await pyatv.scan(asyncio.get_running_loop(), timeout=5)
    devices = [{"name": c.name, "address": str(c.address), "model": c.device_info.model_str}
               for c in confs]
    return web.json_response(sorted(devices, key=lambda d: d["name"]))


async def main():
    global WAKE
    WAKE = asyncio.Event()
    app = web.Application()
    app.add_routes([
        web.get("/", index),
        web.get("/api/state", api_state),
        web.post("/api/config", api_config),
        web.post("/api/point", api_point),
        web.post("/api/point/delete", api_point_delete),
        web.post("/api/resync", api_resync),
        web.get("/api/scan", api_scan),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    event(f"interface sur le port {PORT}")
    await asyncio.gather(wiim_poller(), homepod_connection(), sync_worker())


if __name__ == "__main__":
    asyncio.run(main())
