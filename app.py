"""WiiM volume follows a HomePod, with a per-preset correction curve, plus a small web UI.

- The active preset (Table / Salon / Film...) is read from the WiiM's SyncPlayExtraDelay,
  the value the Homebridge "Sync WiiM" TV sets. The TV script reads the presets from this
  app (/api/presets.txt), so delays are defined here only.
- A preset can also hold a WiiM balance and PEQ profile, applied when that preset becomes
  active. A manual change on the WiiM stays until the next preset change.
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
import urllib.parse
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
    "default_preset": "Salon",   # what turning the HomeKit TV off goes back to
    "presets": [
        {"name": "Table", "eq": None, "delay": -1.11, "balance": None, "percent": 10, "points": []},
        {"name": "Salon", "eq": None, "delay": -0.87, "balance": None, "percent": 0, "points": []},
        {"name": "Film", "eq": None, "delay": -0.75, "balance": None, "percent": -10, "points": []},
    ],
}
MAX_PRESETS = 6  # inputs declared on the HomeKit TV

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
        conf = {**DEFAULT_CONF, **conf}
        for p in conf["presets"]:
            p.setdefault("balance", None)
            p.setdefault("eq", None)
        return conf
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
    "wiim_balance": None,
    "wiim_eq": None,          # name of the active PEQ profile, "" if PEQ is off
    "wiim_airplay": False,
    "wiim_reachable": False,
    "preset": None,
    "target": None,
    "override": False,        # WiiM volume changed by someone else since our last push
    "last_push": None,
}
EVENTS = collections.deque(maxlen=40)
WAKE = None  # asyncio.Event, created inside the running loop
SYNC = {"last_key": None, "last_sent": None, "rev": 0, "balance_key": None, "eq_key": None,
        "gen": 0}  # bumped after each write to the WiiM: a read started before it is stale
PEQ_URI = "http://moddevices.com/plugins/caps/EqNp"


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


def wiim_json(command, payload):
    return json.loads(wiim(command + ":" + urllib.parse.quote(
        json.dumps(payload, separators=(",", ":")), safe="")))


def eq_source():
    return json.loads(wiim("EQGetBand")).get("source_name") or "wifi"


def read_eq():
    """Name of the PEQ profile on the current source, "" if PEQ is off."""
    state = wiim_json("EQGetLV2SourceBandEx", {"source_name": eq_source(), "pluginURI": PEQ_URI})
    return state.get("Name", "") if str(state.get("EQStat", "")).lower() == "on" else ""


def load_eq(name):
    r = wiim_json("EQv2SourceLoad", {"source_name": eq_source(), "pluginURI": PEQ_URI, "Name": name})
    if r.get("Name") != name:
        raise RuntimeError(f"profil {name} refusé: {r}")


def eq_list():
    return json.loads(wiim("EQv2GetList:" + urllib.parse.quote(PEQ_URI, safe=""))).get("custom", [])


def read_wiim():
    delay = json.loads(wiim("GetSyncPlayExtraDelay"))["SyncPlayExtraDelay"]
    status = json.loads(wiim("getPlayerStatus"))
    try:
        balance = float(wiim("getChannelBalance"))
    except Exception:
        balance = None
    return float(delay), status, balance


async def wiim_poller():
    loop = asyncio.get_running_loop()
    tick = 0
    while True:
        try:
            gen = SYNC["gen"]
            delay, status, balance = await loop.run_in_executor(None, read_wiim)
            if SYNC["gen"] != gen:  # we wrote to the WiiM meanwhile: read again
                await asyncio.sleep(0.3)
                continue
            if tick % 5 == 0:  # the EQ needs 2 extra calls: every 10 s is enough
                try:
                    STATE["wiim_eq"] = await loop.run_in_executor(None, read_eq)
                except Exception:
                    STATE["wiim_eq"] = None
            tick += 1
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
            STATE.update(wiim_delay=delay, wiim_volume=vol, wiim_balance=balance, wiim_airplay=airplay,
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
        await apply_balance(loop)
        await apply_eq(loop)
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
                SYNC["gen"] += 1
                SYNC["last_sent"] = target
                STATE.update(wiim_volume=target, override=False, last_push=time.time())
            except Exception as e:
                event(f"échec de l'envoi à la WiiM: {e}")
                SYNC["last_key"] = None


async def apply_balance(loop):
    """Set the active preset's balance once, when the preset (or its balance) changes.
    A manual balance change on the WiiM stays until then."""
    preset = find_preset(name=STATE["preset"])
    if preset is None or preset.get("balance") is None:
        SYNC["balance_key"] = None
        return
    bal = float(preset["balance"])
    key = (preset["name"], bal)
    if key == SYNC["balance_key"] or not CONF["sync_enabled"]:
        return
    SYNC["balance_key"] = key
    current = STATE["wiim_balance"]
    if current is not None and abs(current - bal) < 0.005:
        return
    dry = CONF["dry_run"]
    event(f"{preset['name']} → balance WiiM {bal:+.2f}" + (" [simulation]" if dry else ""))
    if not dry:
        try:
            await loop.run_in_executor(None, wiim, f"setChannelBalance:{bal:.2f}")
            SYNC["gen"] += 1
            STATE["wiim_balance"] = bal
        except Exception as e:
            event(f"échec de l'envoi de la balance: {e}")
            SYNC["balance_key"] = None


async def apply_eq(loop):
    """Load the active preset's PEQ profile once, when the preset (or its profile) changes."""
    preset = find_preset(name=STATE["preset"])
    if preset is None or not preset.get("eq"):
        SYNC["eq_key"] = None
        return
    name = preset["eq"]
    key = (preset["name"], name)
    if key == SYNC["eq_key"] or not CONF["sync_enabled"]:
        return
    SYNC["eq_key"] = key
    try:
        current = await loop.run_in_executor(None, read_eq)
    except Exception:
        current = None
    if current == name:
        STATE["wiim_eq"] = name
        return
    dry = CONF["dry_run"]
    event(f"{preset['name']} → EQ WiiM « {name} »" + (" [simulation]" if dry else ""))
    if not dry:
        try:
            await loop.run_in_executor(None, load_eq, name)
            SYNC["gen"] += 1
            STATE["wiim_eq"] = name
        except Exception as e:
            event(f"échec du chargement de l'EQ: {e}")
            SYNC["eq_key"] = None


# ---------------------------------------------------------------- web

async def index(request):
    return web.FileResponse(HERE / "index.html")


async def api_state(request):
    presets = [{**p, "curve": [curve(p, h) for h in range(0, 101, 5)]} for p in CONF["presets"]]
    return web.json_response({"state": STATE, "conf": {**CONF, "presets": presets, "max_presets": MAX_PRESETS},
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
        presets = []
        for p in body["presets"]:
            bal = p.get("balance")
            presets.append({
                "name": str(p["name"]).replace("|", " ").strip(),
                "delay": round(float(p["delay"]), 3),
                "balance": None if bal in (None, "") else max(-1.0, min(1.0, round(float(bal), 2))),
                "eq": str(p.get("eq") or "").strip() or None,
                "percent": float(p.get("percent", 0)),
                "points": [[float(h), float(w)] for h, w in p.get("points", [])],
            })
        error = check_presets(presets)
        if error:
            return web.json_response({"ok": False, "error": error}, status=400)
        CONF["presets"] = presets
    if "default_preset" in body:
        CONF["default_preset"] = str(body["default_preset"])
    if not find_preset(name=CONF.get("default_preset")):
        CONF["default_preset"] = CONF["presets"][0]["name"]
    save_conf()
    SYNC["rev"] += 1
    WAKE.set()
    event("réglages enregistrés")
    return web.json_response({"ok": True})


def check_presets(presets):
    if not 1 <= len(presets) <= MAX_PRESETS:
        return f"entre 1 et {MAX_PRESETS} presets (entrées de la TV HomeKit)"
    names = [p["name"] for p in presets]
    if any(not n for n in names) or len(set(n.casefold() for n in names)) != len(names):
        return "chaque preset doit avoir un nom, différent des autres"
    delays = sorted(p["delay"] for p in presets)
    if any(b - a < 0.001 for a, b in zip(delays, delays[1:])):
        return "deux presets ont le même délai: l'app ne pourrait pas les distinguer"
    return None


async def api_balance(request):
    """Save the WiiM's current balance and PEQ profile in the active preset."""
    preset = find_preset(name=STATE["preset"])
    bal = STATE["wiim_balance"]
    if preset is None or bal is None:
        return web.json_response({"ok": False, "error": "preset ou balance WiiM inconnu"}, status=400)
    try:
        STATE["wiim_eq"] = await asyncio.get_running_loop().run_in_executor(None, read_eq)
    except Exception:
        pass
    preset["balance"] = round(bal, 2)
    if STATE["wiim_eq"]:
        preset["eq"] = STATE["wiim_eq"]
        SYNC["eq_key"] = (preset["name"], preset["eq"])
    save_conf()
    SYNC["balance_key"] = (preset["name"], preset["balance"])  # already on the WiiM
    eq = f", EQ « {preset['eq']} »" if STATE["wiim_eq"] else ""
    event(f"enregistré pour {preset['name']}: balance {bal:+.2f}{eq}")
    return web.json_response({"ok": True})


async def api_activate(request):
    """Switch the WiiM to a preset (sets its delay; balance, EQ and volume follow).
    The HomeKit TV picks it up at its next poll."""
    body = await request.json()
    preset = find_preset(name=body.get("preset"))
    if preset is None:
        return web.json_response({"ok": False, "error": "preset inconnu"}, status=400)
    delay = float(preset["delay"])
    try:
        await asyncio.get_running_loop().run_in_executor(None, wiim, f"SetSyncPlayExtraDelay:{delay:.3f}")
    except Exception as e:
        return web.json_response({"ok": False, "error": f"WiiM: {e}"}, status=502)
    SYNC["gen"] += 1
    if STATE["preset"] != preset["name"]:
        event(f"preset: {preset['name']} (depuis l'interface)")
    STATE.update(preset=preset["name"], wiim_delay=delay)
    WAKE.set()
    return web.json_response({"ok": True})


async def api_eqlist(request):
    try:
        names = await asyncio.get_running_loop().run_in_executor(None, eq_list)
    except Exception as e:
        return web.json_response({"ok": False, "error": f"liste des EQ illisible: {e}"}, status=502)
    return web.json_response(names)


async def api_presets_txt(request):
    """For the Homebridge TV script: 'default <n>' then '<n>|<delay>|<balance>|<name>' (n from 1)."""
    lines = []
    for i, p in enumerate(CONF["presets"], 1):
        if p["name"] == CONF.get("default_preset"):
            lines.append(f"default {i}")
    for i, p in enumerate(CONF["presets"], 1):
        bal = "" if p.get("balance") is None else f"{float(p['balance']):.2f}"
        lines.append(f"{i}|{float(p['delay']):.3f}|{bal}|{p['name']}")
    return web.Response(text="\n".join(lines) + "\n", content_type="text/plain", charset="utf-8")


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
    SYNC["balance_key"] = None
    SYNC["eq_key"] = None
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
        web.post("/api/balance", api_balance),
        web.get("/api/presets.txt", api_presets_txt),
        web.get("/api/eqlist", api_eqlist),
        web.post("/api/activate", api_activate),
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
