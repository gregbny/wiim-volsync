# WiiM Volume Sync

Une WiiM (Pro, Mini, Amp…) suit le volume d'un HomePod en AirPlay multiroom,
avec des presets de position (Table / Salon / Film…) qui regroupent délai de
synchro, balance, EQ et correction de volume, et une petite interface web pour
les régler et calibrer.

- **Presets** : jusqu'à 6, créés et modifiés dans l'interface. Chacun a un délai
  de synchro (`SyncPlayExtraDelay`), et en option une balance et un profil PEQ de la WiiM.
- **Preset actif** : lu sur la WiiM, d'après son délai. Il est choisi par la TV
  « Sync WiiM » de Homebridge ([homebridge/](homebridge/)) ou par l'app WiiM.
  Quand il change, l'app applique sa balance et son EQ ; un réglage manuel sur la
  WiiM reste jusqu'au prochain changement de preset.
- **Changer de preset** : depuis la TV HomeKit, l'app WiiM, ou les boutons de
  l'interface (la TV HomeKit suit en 10 s environ).
- **Volume** : WiiM = courbe(volume HomePod). Sans point de calibration :
  HomePod × (1 + correction %). Avec des points, la courbe passe par eux
  (linéaire entre deux points, proportionnelle au-delà du dernier).
- **Le HomePod est maître** : la WiiM n'est réglée que quand le volume du HomePod
  ou le preset change. Un réglage manuel de la WiiM reste jusque-là, ou jusqu'à
  « Resynchroniser ».
- Le HomePod est retrouvé **par son nom** sur le réseau (mDNS), son IP peut changer.
  Il est lu via [pyatv](https://pyatv.dev), sans appairage.

## Installation sur Unraid

1. Récupérer le modèle :

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-wiim-volsync.xml https://raw.githubusercontent.com/gregbny/wiim-volsync/main/unraid/wiim-volsync.xml
   ```

2. Onglet **Docker** → **Add Container** → modèle **wiim-volsync**.
   Renseigner le nom du HomePod (ex. `Cuisine`) et l'IP de la WiiM, puis **Apply**.
3. Interface : `http://<ip-unraid>:8089`.

Le conteneur doit être en réseau `host` (déjà réglé dans le modèle) pour voir les HomePod.
Mises à jour : **Check for updates** dans l'onglet Docker.

### Sans Unraid

```bash
docker run -d --name wiim-volsync --restart unless-stopped --network host -e HOMEPOD=Cuisine -e WIIM_HOST=192.168.1.20 -v /chemin/vers/data:/data ghcr.io/gregbny/wiim-volsync:latest
```

## Calibration

1. Mettre le preset voulu et jouer de la musique en AirPlay sur les deux.
2. Régler le HomePod, ajuster la WiiM à l'oreille (app WiiM ou télécommande).
3. **Enregistrer ce point** : il entre dans la courbe du preset. Recommencer à
   plusieurs volumes si l'écart n'est pas linéaire.

Bon à savoir : le volume du HomePod n'est connu qu'après son premier changement
(au démarrage et après une reconnexion). C'est une limite du HomePod.

## Variables

| Variable    | Défaut  | Rôle                                                        |
|-------------|---------|-------------------------------------------------------------|
| `HOMEPOD`   |         | Nom ou IP du HomePod (premier démarrage, puis dans l'UI)    |
| `WIIM_HOST` |         | IP de la WiiM (premier démarrage, puis dans l'UI)           |
| `PORT`      | `8089`  | Port de l'interface                                         |
| `DATA_DIR`  | `/data` | Réglages et calibration (`config.json`)                     |

## Homebridge (presets dans HomeKit)

[homebridge/](homebridge/) contient une TV [Cmd4](https://github.com/ztalbot2000/homebridge-cmd4)
« Sync WiiM » dont les entrées sont les presets de l'app (6 au maximum) :

- copier `wiim-sync.sh` dans le dossier de Homebridge (`/homebridge`) et y mettre
  l'adresse de l'app et l'IP de la WiiM ;
- ajouter `cmd4-accessory.json` dans la liste `accessories` de la plateforme Cmd4.

Le script lit les presets (noms, délais, balances) sur l'app : tout se règle dans
l'interface. Il en garde une copie (`wiim-sync.cache`) pour fonctionner si l'app
est arrêtée. L'ordre des presets dans l'interface est celui des entrées de la TV ;
le preset « défaut » est celui remis quand on éteint la TV.
