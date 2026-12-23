# Notes for coding agents

Small project, no build step. Read this before changing it.

## Layout

- `app.py`: the whole service (asyncio + aiohttp). Three tasks: `wiim_poller` (reads the
  WiiM every 2 s), `homepod_connection` (pyatv, listens to the HomePod volume),
  `sync_worker` (applies balance, EQ and volume). Web API under `/api/*`.
- Now Playing: `homepod_connection` also reads `atv.metadata.playing()` every second into
  `STATE["now"]`, and keeps the connection in `HP["atv"]` for `/api/control` and
  `/api/volume`. `/api/artwork` proxies the WiiM's album art (HTTPS, self-signed).
- airplay-router (optional, `router` setting): `router_poller` reads its `/api/now` every
  second. `router_plays()` decides whether the player shows the router or the HomePod;
  buttons and artwork follow. It never touches volumes, presets or the WiiM.
- `index.html`: the web UI, vanilla JS, no dependencies. The player is the home screen;
  the settings view (`#settings`) is behind the cog. All strings, log events and API
  errors are translated there (`I18N`, keys `ev_*` for events, `err_*` for errors).
  The server sends events as `{time, key, params}` and errors as `{error, params}`;
  `EVENT_TEXT` in `app.py` only gives the English text for the container logs.
- `homebridge/`: Cmd4 TV accessory and its `state_cmd` script (POSIX sh, curl, awk).
  The script reads `/api/presets.txt`: `default <n>` then `<n>|<delay>|<balance>|<name>`.
- `static/`: web app manifest and icons (`tools/make_icons.py` renders the icons).
- `unraid/`: Unraid Docker template. `.github/workflows/docker.yml` builds
  `ghcr.io/gregbny/wiim-volsync` (amd64 + arm64) on each push to `main`.

## Gotchas

- `srptools` must stay at 1.0.1: 2.0 breaks pyatv 0.18's AirPlay pairing
  ("Failed to set up remote control channel").
- pyatv keeps weak references to listeners: keep strong references.
- The HomePod volume is unknown (0.0) until its first change after connecting.
- After writing to the WiiM, bump `SYNC["gen"]`: a poll started before the write is stale
  and must be discarded (otherwise it flips the preset back or fakes a manual change).
- Cmd4 TV inputs must be `CONFIGURED`. Unconfigured inputs make the Home app drop the
  input picker; hide unused inputs with the visibility state instead.
- Cmd4 crash-loops Homebridge if a cached accessory changes type but keeps its
  displayName: rename it instead.
- A preset is recognised by its delay (tolerance 0.001), so delays must be unique.
- Player commands sent to the HomePod are relayed to the iPhone that streams (tested with
  Plexamp). The HomePod reports the new play state a few seconds late: the UI holds the
  requested state for 4 s.
- The settings sheet is shown/hidden in JS, without hash or history navigation: an iOS
  home-screen app has no back button and `history.back()` left users stuck there.
- Dry run only covers writes to the WiiM: player buttons and the volume slider still act
  on the HomePod.

## Testing

No test suite. Run locally against a real WiiM and HomePod with dry run on
(`{"dry_run": true}` in `$DATA_DIR/config.json`): it logs what it would send without
changing anything.

```bash
DATA_DIR=./data PORT=8099 HOMEPOD=Kitchen WIIM_HOST=<wiim-ip> uv run --python 3.12 --with-requirements requirements.txt python app.py
```
