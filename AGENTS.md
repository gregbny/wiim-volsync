# Notes for coding agents

Small project, no build step. Read this before changing it.

## Layout

- `app.py`: the whole service (asyncio + aiohttp). Three tasks: `wiim_poller` (reads the
  WiiM every 2 s), `homepod_connection` (pyatv, listens to the HomePod volume),
  `sync_worker` (applies balance, EQ and volume). Web API under `/api/*`.
- `index.html`: the web UI, vanilla JS, no dependencies. All strings, log events and API
  errors are translated there (`I18N`, keys `ev_*` for events, `err_*` for errors).
  The server sends events as `{time, key, params}` and errors as `{error, params}`;
  `EVENT_TEXT` in `app.py` only gives the English text for the container logs.
- `homebridge/`: Cmd4 TV accessory and its `state_cmd` script (POSIX sh, curl, awk).
  The script reads `/api/presets.txt`: `default <n>` then `<n>|<delay>|<balance>|<name>`.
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

## Testing

No test suite. Run locally against a real WiiM and HomePod with dry run on
(`{"dry_run": true}` in `$DATA_DIR/config.json`): it logs what it would send without
changing anything.

```bash
DATA_DIR=./data PORT=8099 HOMEPOD=Kitchen WIIM_HOST=<wiim-ip> uv run --python 3.12 --with-requirements requirements.txt python app.py
```
