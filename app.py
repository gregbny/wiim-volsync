"""WiiM volume follows a HomePod, with a per-preset correction curve, plus a small web UI.

- The active preset (e.g. Dining / Living room / Movie) is read from the WiiM's SyncPlayExtraDelay,
  the value the Homebridge "Sync WiiM" TV sets. The TV script reads the presets from this
  app (/api/presets.txt), so delays are defined here only.
- A preset can also hold a WiiM balance and PEQ profile, applied when that preset becomes
  active. A manual change on the WiiM stays until the next preset change.
- WiiM volume = curve(HomePod volume). A preset's curve is its calibration points
  (HomePod -> WiiM, linear in between); with no points, it is HomePod x (1 + percent/100).
- The HomePod is the master: the WiiM is pushed only when the HomePod volume or the
  preset changes. A manual WiiM change stays until then (or until "Resync").
- Now Playing: what the HomePod plays (title, artist, position, source app) is read with
  pyatv, and play/pause/next/previous/volume are sent through it. This also works when
  someone else's iPhone streams to the HomePod: the HomePod relays the commands to it.
  The album art comes from the WiiM (the HomePod doesn't share it).
- Optional: the sound can come through airplay-router (github.com/gregbny/airplay-router).
  With its address, what it plays, the album art and the buttons go through it. The volumes
  don't: they are handled in the same way with or without it.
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
    "router": os.environ.get("ROUTER", ""),      # address of airplay-router, "" without it
    "sync_enabled": True,
    "only_when_airplay": True,
    "dry_run": False,
    "default_preset": "Living room",   # what turning the HomeKit TV off goes back to
    "presets": [  # example values: tune them by ear, from the web UI
        {"name": "Dining", "eq": None, "delay": -1.11, "balance": None, "percent": 10, "points": []},
        {"name": "Living room", "eq": None, "delay": -0.87, "balance": None, "percent": 0, "points": []},
        {"name": "Movie", "eq": None, "delay": -0.75, "balance": None, "percent": -10, "points": []},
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
    "now": None,              # what is played, see show_now()
    "router_connected": False,
    "wiim_title": None,       # title the WiiM receives (for the album art)
}
HP = {"atv": None, "now": None}  # current pyatv connection to the HomePod, and what it plays
# What airplay-router plays. "shown": it is what the player shows; "titles": the last ones
ROUTER = {"now": None, "shown": False, "titles": collections.deque(maxlen=5), "other_since": None}
ROUTER_APPS = {"airplay": "AirPlay", "spotify": "Spotify", "caldera": "Caldera"}
OTHER_SECONDS = 10  # the HomePod tells a pause a few seconds late
CONTROLS = ("play", "pause", "play_pause", "next", "previous")
EVENTS = collections.deque(maxlen=40)
WAKE = None  # asyncio.Event, created inside the running loop
SYNC = {"last_key": None, "last_sent": None, "rev": 0, "balance_key": None, "eq_key": None,
        "gen": 0}  # bumped after each write to the WiiM: a read started before it is stale
PEQ_URI = "http://moddevices.com/plugins/caps/EqNp"


# English text of the log events, for the container logs. The web UI translates events
# itself from their key and parameters (see I18N in index.html).
EVENT_TEXT = {
    "ui_port": "web UI on port {port}",
    "preset": "preset: {name}",
    "preset_ui": "preset: {name} (from the web UI)",
    "preset_none": "no preset matches the delay {delay}",
    "airplay_on": "WiiM: playing AirPlay",
    "airplay_off": "WiiM: not playing AirPlay",
    "manual_volume": "WiiM volume set by hand: {vol} (kept until the HomePod volume changes)",
    "wiim_unreachable": "WiiM unreachable: {error}",
    "homepod_connected": "connected to {name} ({host}); volume known after its first change",
    "homepod_lost": "connection to the HomePod lost",
    "homepod_not_found": "\"{name}\" not found on the network; retrying in 10 s",
    "homepod_error": "HomePod: {error}; retrying in 10 s",
    "push_volume": "HomePod {hp} · {preset} → WiiM {vol}",
    "push_balance": "{preset} → WiiM balance {balance}",
    "push_eq": "{preset} → WiiM EQ \"{eq}\"",
    "push_failed": "could not send to the WiiM: {error}",
    "settings_saved": "settings saved",
    "saved_balance": "saved for {preset}: balance {balance}",
    "saved_balance_eq": "saved for {preset}: balance {balance}, EQ \"{eq}\"",
    "point_saved": "point saved for {preset}: HomePod {hp} → WiiM {vol}",
    "point_deleted": "point deleted for {preset}: {hp} → {vol}",
    "resync": "resync requested",
    "control": "player: {action}",
    "router_connected": "connected to airplay-router",
    "router_lost": "connection to airplay-router lost: {error}",
}


def event(key, **params):
    params = {k: (v if isinstance(v, (bool, int, float)) else str(v)) for k, v in params.items()}
    log.info(EVENT_TEXT[key].format(**params) + (" [dry run]" if params.get("dry") else ""))
    EVENTS.appendleft({"time": time.strftime("%H:%M:%S"), "key": key, "params": params})


def error(key, status=400, **params):
    """API error: the web UI translates the key."""
    return web.json_response({"ok": False, "error": key, "params": params}, status=status)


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
        raise RuntimeError("WiiM address not set")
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
        raise RuntimeError(f"profile {name} refused: {r}")


def eq_list():
    return json.loads(wiim("EQv2GetList:" + urllib.parse.quote(PEQ_URI, safe=""))).get("custom", [])


def hex_text(value):
    """The WiiM sends titles as hex-encoded UTF-8."""
    try:
        return bytes.fromhex(value).decode("utf-8", "replace") or None
    except (TypeError, ValueError):
        return value or None


def wiim_artwork():
    """Album art the WiiM received over AirPlay: (bytes, content type, title) or None."""
    meta = json.loads(wiim("getMetaInfo")).get("metaData", {})
    uri = meta.get("albumArtURI") or ""
    if not uri.startswith(("http://", "https://")):
        return None
    with urllib.request.urlopen(uri, timeout=4, context=_SSL) as r:
        data = r.read()
    return data, image_type(data), meta.get("title")


def image_type(data):
    """The WiiM serves its JPEG as text/plain: tell the type from the bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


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
                event("preset", name=name) if name else event("preset_none", delay=delay)
                WAKE.set()
            airplay = status.get("status") == "play" and status.get("mode") == "1"
            if airplay != STATE["wiim_airplay"]:
                event("airplay_on" if airplay else "airplay_off")
                WAKE.set()
            if SYNC["last_sent"] is not None and vol != SYNC["last_sent"] and not STATE["override"]:
                STATE["override"] = True
                event("manual_volume", vol=vol)
            STATE.update(wiim_delay=delay, wiim_volume=vol, wiim_balance=balance, wiim_airplay=airplay,
                         preset=name, wiim_reachable=True, wiim_title=hex_text(status.get("Title")))
        except Exception as e:
            if STATE["wiim_reachable"]:
                event("wiim_unreachable", error=e)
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


async def read_now_playing(atv):
    """What the HomePod plays (its own music, or an AirPlay stream from a phone)."""
    try:
        p = await asyncio.wait_for(atv.metadata.playing(), 3)
    except Exception:
        return
    try:
        app = atv.metadata.app
        app = app.name if app else None
    except Exception:
        app = None
    HP["now"] = {
        "state": p.device_state.name.lower(),  # idle, loading, paused, playing, stopped, seeking
        "title": p.title, "artist": p.artist, "album": p.album,
        "position": p.position, "total": p.total_time, "app": app,
    }
    show_now()


# ---------------------------------------------------------------- airplay-router

def router_plays():
    """Whether the sound comes through the router, now or before the pause."""
    now, homepod = ROUTER["now"], HP["now"]
    if now is None:
        return False
    if now["state"] == "playing":
        ROUTER["other_since"] = None
        if now["title"] and now["title"] not in ROUTER["titles"]:
            ROUTER["titles"].append(now["title"])
        return True
    title = homepod and homepod["title"]
    if not homepod or homepod["state"] != "playing" or not title or title.startswith("router") or title in ROUTER["titles"]:
        ROUTER["other_since"] = None
        return ROUTER["shown"]
    # The router is silent, and the HomePod plays something else: someone streams to it directly
    ROUTER["other_since"] = ROUTER["other_since"] or time.monotonic()
    return ROUTER["shown"] and time.monotonic() - ROUTER["other_since"] < OTHER_SECONDS


def show_now():
    ROUTER["shown"] = router_plays()
    STATE["now"] = ROUTER["now"] if ROUTER["shown"] else HP["now"]


def router(path, body=None):
    host = CONF["router"].strip()
    url = f"http://{host if ':' in host else host + ':8091'}{path}"
    request = urllib.request.Request(url, None if body is None else json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=4) as r:
        return r.read()


async def router_poller():
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(1)
        now = connected = None
        if CONF["router"].strip():
            try:
                now = json.loads(await loop.run_in_executor(None, router, "/api/now"))
                connected = True
                now = None if now["state"] == "idle" else {
                    "state": now["state"], "title": now["title"], "artist": now["artist"], "album": now["album"],
                    "position": (now["position_ms"] or 0) / 1000, "total": now["duration_ms"] and now["duration_ms"] / 1000,
                    "app": ROUTER_APPS.get(now["source"]), "artwork": now["artwork"],
                }
            except Exception as e:
                now = None
                if STATE["router_connected"]:
                    event("router_lost", error=e)
        if connected and not STATE["router_connected"]:
            event("router_connected")
        STATE["router_connected"] = bool(connected)
        ROUTER["now"] = now
        show_now()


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
                event("homepod_not_found", name=wanted)
                await asyncio.sleep(10)
                continue
            host = str(found.address)
            atv = await pyatv.connect(found, loop)
            vol_listener, conn = VolumeListener(), ConnectionListener()  # pyatv holds weak refs
            atv.audio.listener = vol_listener
            atv.listener = conn
            STATE.update(homepod_name=found.name, homepod_connected=True, homepod_volume=None)
            HP["atv"] = atv
            event("homepod_connected", name=found.name, host=host)
            initial = atv.audio.volume
            while not conn.lost and CONF["homepod"].strip() == wanted:
                await asyncio.sleep(1)
                await read_now_playing(atv)
                # Fallback in case a change is missed by the listener
                if STATE["homepod_volume"] is None and atv.audio.volume != initial:
                    STATE["homepod_volume"] = float(atv.audio.volume)
                    WAKE.set()
            if conn.lost:
                event("homepod_lost")
        except Exception as e:
            event("homepod_error", error=e)
            await asyncio.sleep(10)
        finally:
            STATE.update(homepod_connected=False, homepod_volume=None)
            HP.update(atv=None, now=None)
            show_now()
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
        event("push_volume", hp=f"{hp:.0f}", preset=preset["name"], vol=target, dry=dry)
        if not dry:
            try:
                await loop.run_in_executor(None, wiim, f"setPlayerCmd:vol:{target}")
                SYNC["gen"] += 1
                SYNC["last_sent"] = target
                STATE.update(wiim_volume=target, override=False, last_push=time.time())
            except Exception as e:
                event("push_failed", error=e)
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
    event("push_balance", preset=preset["name"], balance=f"{bal:+.2f}", dry=dry)
    if not dry:
        try:
            await loop.run_in_executor(None, wiim, f"setChannelBalance:{bal:.2f}")
            SYNC["gen"] += 1
            STATE["wiim_balance"] = bal
        except Exception as e:
            event("push_failed", error=e)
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
    event("push_eq", preset=preset["name"], eq=name, dry=dry)
    if not dry:
        try:
            await loop.run_in_executor(None, load_eq, name)
            SYNC["gen"] += 1
            STATE["wiim_eq"] = name
        except Exception as e:
            event("push_failed", error=e)
            SYNC["eq_key"] = None


# ---------------------------------------------------------------- web

async def index(request):
    return web.FileResponse(HERE / "index.html", headers={"Cache-Control": "no-cache"})


async def api_state(request):
    presets = [{**p, "curve": [curve(p, h) for h in range(0, 101, 5)]} for p in CONF["presets"]]
    return web.json_response({"state": STATE, "conf": {**CONF, "presets": presets, "max_presets": MAX_PRESETS},
                              "events": list(EVENTS)})


async def api_config(request):
    body = await request.json()
    for key in ("homepod", "wiim_host", "router"):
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
        problem = check_presets(presets)
        if problem:
            return error(problem, max=MAX_PRESETS)
        CONF["presets"] = presets
    if "default_preset" in body:
        CONF["default_preset"] = str(body["default_preset"])
    if not find_preset(name=CONF.get("default_preset")):
        CONF["default_preset"] = CONF["presets"][0]["name"]
    save_conf()
    SYNC["rev"] += 1
    WAKE.set()
    event("settings_saved")
    return web.json_response({"ok": True})


def check_presets(presets):
    if not 1 <= len(presets) <= MAX_PRESETS:
        return "presets_count"
    names = [p["name"] for p in presets]
    if any(not n for n in names) or len(set(n.casefold() for n in names)) != len(names):
        return "presets_names"
    delays = sorted(p["delay"] for p in presets)
    if any(b - a < 0.001 for a, b in zip(delays, delays[1:])):
        return "presets_delays"
    return None


async def api_balance(request):
    """Save the WiiM's current balance and PEQ profile in the active preset."""
    preset = find_preset(name=STATE["preset"])
    bal = STATE["wiim_balance"]
    if preset is None or bal is None:
        return error("balance_unknown")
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
    if STATE["wiim_eq"]:
        event("saved_balance_eq", preset=preset["name"], balance=f"{bal:+.2f}", eq=preset["eq"])
    else:
        event("saved_balance", preset=preset["name"], balance=f"{bal:+.2f}")
    return web.json_response({"ok": True})


async def api_activate(request):
    """Switch the WiiM to a preset (sets its delay; balance, EQ and volume follow).
    The HomeKit TV picks it up at its next poll."""
    body = await request.json()
    preset = find_preset(name=body.get("preset"))
    if preset is None:
        return error("preset_unknown")
    delay = float(preset["delay"])
    try:
        await asyncio.get_running_loop().run_in_executor(None, wiim, f"SetSyncPlayExtraDelay:{delay:.3f}")
    except Exception as e:
        return error("wiim", 502, error=str(e))
    SYNC["gen"] += 1
    if STATE["preset"] != preset["name"]:
        event("preset_ui", name=preset["name"])
    STATE.update(preset=preset["name"], wiim_delay=delay)
    WAKE.set()
    return web.json_response({"ok": True})


async def api_eqlist(request):
    try:
        names = await asyncio.get_running_loop().run_in_executor(None, eq_list)
    except Exception as e:
        return error("eqlist", 502, error=str(e))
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
        return error("point_unknown")
    pts = [pt for pt in preset["points"] if abs(pt[0] - hp) >= 1]
    pts.append([round(hp, 1), float(w)])
    preset["points"] = sorted(pts)
    save_conf()
    SYNC["rev"] += 1
    SYNC["last_key"] = (round(hp, 1), preset["name"], SYNC["rev"])  # don't re-push what was just saved
    SYNC["last_sent"] = w
    STATE["override"] = False
    event("point_saved", preset=preset["name"], hp=f"{hp:.0f}", vol=w)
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
            event("point_deleted", preset=preset["name"], hp=f"{h:.0f}", vol=f"{w:.0f}")
    return web.json_response({"ok": True})


async def api_resync(request):
    SYNC["last_key"] = None
    SYNC["balance_key"] = None
    SYNC["eq_key"] = None
    STATE["override"] = False
    WAKE.set()
    event("resync")
    return web.json_response({"ok": True})


async def api_control(request):
    """Player buttons, sent to the HomePod (which relays them to the phone that streams)."""
    action = (await request.json()).get("action")
    if action not in CONTROLS:
        return error("control_unknown")
    sent = False
    if ROUTER["shown"]:
        try:
            await asyncio.get_running_loop().run_in_executor(None, router, "/api/control", {"action": action})
            sent = True
        except Exception as e:
            log.info("the router doesn't take the button, trying the HomePod: %s", e)
    atv = HP["atv"]
    if atv is None and not sent:
        return error("homepod_offline", 503)
    try:
        if not sent:
            await asyncio.wait_for(getattr(atv.remote_control, action)(), 5)
    except Exception as e:
        return error("control", 502, error=str(e) or type(e).__name__)
    event("control", action=action)
    if STATE["now"] and action in ("play", "pause", "play_pause"):  # shown before the next read
        playing = STATE["now"]["state"] == "playing"
        STATE["now"]["state"] = "playing" if action == "play" or (action == "play_pause" and not playing) else "paused"
    return web.json_response({"ok": True})


async def api_volume(request):
    """Set the HomePod volume (0-100); the WiiM follows through its curve."""
    level = max(0.0, min(100.0, float((await request.json())["level"])))
    atv = HP["atv"]
    if atv is None:
        return error("homepod_offline", 503)
    try:
        await asyncio.wait_for(atv.audio.set_volume(level), 5)
    except Exception as e:
        return error("control", 502, error=str(e) or type(e).__name__)
    STATE["homepod_volume"] = level
    WAKE.set()
    return web.json_response({"ok": True})


async def api_artwork(request):
    """Album art of the current track, from the router if it plays, the WiiM, else from the HomePod. 404 if none."""
    loop = asyncio.get_running_loop()
    path = ROUTER["shown"] and (ROUTER["now"] or {}).get("artwork")
    if path:
        try:
            data = await loop.run_in_executor(None, router, path)
            if image_type(data).startswith("image/"):
                return web.Response(body=data, content_type=image_type(data), headers={"Cache-Control": "max-age=3600"})
        except Exception:
            pass
    title = (STATE["now"] or {}).get("title")
    try:
        art = await loop.run_in_executor(None, wiim_artwork)
        if art and art[1].startswith("image/") and (not title or not art[2] or art[2] == title):  # not the previous track's
            return web.Response(body=art[0], content_type=art[1], headers={"Cache-Control": "max-age=3600"})
    except Exception:
        pass
    atv = HP["atv"]
    if atv is not None:
        try:
            info = await asyncio.wait_for(atv.metadata.artwork(width=600), 4)
            if info and info.bytes:
                return web.Response(body=info.bytes, content_type=info.mimetype or "image/jpeg",
                                    headers={"Cache-Control": "max-age=3600"})
        except Exception:
            pass
    return web.Response(status=404)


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
        web.post("/api/control", api_control),
        web.post("/api/volume", api_volume),
        web.get("/api/artwork", api_artwork),
        web.static("/static", HERE / "static"),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    event("ui_port", port=PORT)
    await asyncio.gather(wiim_poller(), homepod_connection(), sync_worker(), router_poller())


if __name__ == "__main__":
    asyncio.run(main())
