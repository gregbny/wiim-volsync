# WiiM Volume Sync

Make a [WiiM](https://www.wiimhome.com) streamer (Pro, Mini, Amp…) play nicely with an
Apple HomePod in an AirPlay multiroom group:

- **The WiiM follows the HomePod's volume**, through a correction curve you calibrate by ear.
- **Listening-position presets** (e.g. Dining / Living room / Movie) bundle the WiiM's
  multiroom sync delay, balance, PEQ profile and volume correction.
- **A "Now Playing" screen** for the phone (add it to the home screen): album art, title,
  play/pause, next/previous and volume, even when someone else's iPhone is streaming.
- **A small web UI** (English / French), behind the cog, to switch, edit and calibrate presets.
- **Optional HomeKit control**: a Homebridge "TV" whose inputs are the presets.

Runs as a single Docker container (made for Unraid, works anywhere with host networking).

## How it works

- **Presets** (up to 6) are created and edited in the web UI. Each one has a sync delay
  (the WiiM's `SyncPlayExtraDelay`) and, optionally, a balance and a PEQ profile.
- **Active preset**: read from the WiiM, by its current delay. It is switched from the web
  UI, the HomeKit TV ([homebridge/](homebridge/)) or the WiiM app. When it changes, the app
  applies its balance and EQ; a manual change on the WiiM stays until the next preset change.
- **Volume**: WiiM = curve(HomePod volume). Without calibration points:
  HomePod × (1 + correction %). With points, the curve goes through them (linear between
  two points, proportional beyond the last one).
- **The HomePod is the master**: the WiiM volume is set only when the HomePod volume or the
  preset changes. A manual WiiM change stays until then, or until "Resync".
- The HomePod is found **by name** on the network (mDNS), so its IP may change. Its volume is
  read with [pyatv](https://pyatv.dev), no pairing needed.

## Now Playing

The home page shows what the HomePod plays, with its controls. On an iPhone, open
`http://<server-ip>:8089` in Safari, then **Share → Add to Home Screen**: it opens full
screen, like an app.

- Title, artist, album, position and source app come from the HomePod (pyatv).
- Play/pause, next and previous go to the HomePod, which relays them to the device that
  streams. So anyone at home can pause music that someone else's iPhone sends over AirPlay.
- The volume pill sets the HomePod; the WiiM follows through the active preset's curve.
  It is made for low volumes: the first 15 % take about 40 % of its width, dragging is
  relative and slowed down, and − / + change it by 1 (hold to repeat).
- The album art comes from the WiiM (the HomePod doesn't share it), so it shows when the
  WiiM is part of the AirPlay group.
- The preset buttons under the player switch the listening position. Everything else
  (calibration, presets, settings, log) is behind the cog.

## Install on Unraid

1. Get the template:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-wiim-volsync.xml https://raw.githubusercontent.com/gregbny/wiim-volsync/main/unraid/wiim-volsync.xml
   ```

2. **Docker** tab → **Add Container** → template **wiim-volsync**.
   Fill in the HomePod name (e.g. `Kitchen`) and the WiiM IP, then **Apply**.
3. Web UI: `http://<unraid-ip>:8089`.

The container must use `host` networking (set in the template) to see the HomePods.
Updates: **Check for updates** in the Docker tab.

### Without Unraid

```bash
docker run -d --name wiim-volsync --restart unless-stopped --network host -e HOMEPOD=Kitchen -e WIIM_HOST=192.168.1.20 -v /path/to/data:/data ghcr.io/gregbny/wiim-volsync:latest
```

## Calibration

1. Select the preset and play music over AirPlay on both speakers.
2. Set the HomePod volume, adjust the WiiM by ear (WiiM app or remote).
3. **Save this point**: it becomes part of the preset's curve. Repeat at a few volumes
   if the gap is not linear.
4. Balance and EQ: set them in the WiiM app, then **Save balance + EQ** for the active preset.

Note: the HomePod volume is only known after its first change (on start and after a
reconnection). This is a HomePod limitation.

## Settings

| Variable    | Default | Purpose                                                  |
|-------------|---------|----------------------------------------------------------|
| `HOMEPOD`   |         | HomePod name or IP (first start, then in the web UI)     |
| `WIIM_HOST` |         | WiiM IP (first start, then in the web UI)                |
| `ROUTER`    |         | Optional: IP of [airplay-router](https://github.com/gregbny/airplay-router), for titles, artwork and buttons (first start, then in the web UI) |
| `PORT`      | `8089`  | Web UI port                                              |
| `DATA_DIR`  | `/data` | Settings and calibration (`config.json`)                 |

The web UI language follows the browser (English or French) and can be switched with
the button at the top right.

## HomeKit (Homebridge)

[homebridge/](homebridge/) holds a [Cmd4](https://github.com/ztalbot2000/homebridge-cmd4)
"TV" accessory whose inputs are the app's presets (6 at most):

- copy `wiim-sync.sh` to the Homebridge folder (`/homebridge`) and set the app URL and
  the WiiM IP at the top;
- add `cmd4-accessory.json` to the `accessories` list of the Cmd4 platform, then restart
  Homebridge and add the TV in the Home app (it is published as a separate accessory).

The script reads the presets (names, delays, balances) from the app, so everything is
edited in the web UI. It keeps a copy (`wiim-sync.cache`) to keep working if the app is
down. The preset order in the web UI is the order of the TV inputs; the "default" preset is
the one applied when the TV is turned off.

## WiiM HTTP API used

All on `https://<wiim>/httpapi.asp?command=` (self-signed certificate):

| Purpose            | Command                                                                     |
|--------------------|-----------------------------------------------------------------------------|
| Sync delay         | `GetSyncPlayExtraDelay`, `SetSyncPlayExtraDelay:<value>` (unit undocumented) |
| Volume, AirPlay    | `getPlayerStatus`, `setPlayerCmd:vol:<0-100>`                               |
| Balance            | `getChannelBalance`, `setChannelBalance:<-1.0..1.0>`                        |
| PEQ profiles       | `EQv2GetList:<plugin URI>`, `EQGetLV2SourceBandEx:<json>`, `EQv2SourceLoad:<json>` |
| Album art, titles  | `getMetaInfo` (`albumArtURI`; the JPEG is served as `text/plain`), `getPlayerStatus` (hex-encoded `Title`) |

PEQ commands use the plugin URI `http://moddevices.com/plugins/caps/EqNp` and a JSON
parameter (`source_name`, `pluginURI`, `Name`), URL-encoded. Thanks to
[cvdlinden/wiim-httpapi](https://cvdlinden.github.io/wiim-httpapi/) and
[pywiim](https://github.com/mjcumming/pywiim) for documenting them.

## License

[MIT](LICENSE)
