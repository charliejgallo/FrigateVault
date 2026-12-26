# Installing on a ZimaBoard

Step by step, for a ZimaBoard or any other NAS with ZimaOS. It was written
for a ZimaBoard 2 with ZimaOS 1.8. CasaOS and other Docker hosts should work
too, but have not been tested.

## First: is this for you?

**FrigateVault was built for one particular setup.** It is not a general backup
tool for Frigate. It makes sense if yours looks like this:

```
   Home Assistant server                          NAS (ZimaBoard)
 ┌──────────────────────────┐                ┌──────────────────────────┐
 │ Frigate, as an app       │   MQTT, SMB    │ FrigateVault             │
 │ records to its LOCAL     │ ◀───────────── │ copies each event to the │ ──▶ Dropbox
 │ /media/frigate           │   (it reads)   │ big disk                 │    (optional)
 └──────────────────────────┘                └──────────────────────────┘
```

- Home Assistant and Frigate run on one machine, and the NAS is another one.
- Frigate records to the local `media` folder of that machine.
- You want to keep events for longer than that disk allows.

### The problem it solves

Frigate used to record straight to the NAS, on an SMB share that Home Assistant
mounted under `/media`. That depends on the order in which the machines start:

1. The Frigate server starts before the NAS, so the share is not there yet.
2. Frigate does not find its folder and creates it, on the server's own disk.
3. The NAS comes up, but Home Assistant OS no longer mounts the share, because
   that location already exists on the local disk.

From then on, recordings go to the wrong disk until someone notices and sorts it
out by hand.

FrigateVault turns it around. Frigate always records locally and does not need the
NAS for anything. The NAS is the one that connects, reads and keeps its own copy,
so the two machines can start in any order.

**What happens while the NAS is off:** Frigate keeps recording locally, but
FrigateVault does not hear about those events. When it is back, **Overview → Recover
what is missing** compares Frigate's own database with the archive and fetches what
is missing, as long as Frigate still has it.

### When you do not need it

- Frigate already runs on the NAS: raise its own retention instead.
- Your server's disk already holds as many days as you want.
- You want to archive continuous recordings: only events are copied.

## 1. Prepare Home Assistant

**Frigate must record locally.** If it still records to a network share, move it
back to the local disk first. Recording has to be enabled, because videos are cut
out of the recordings:

```yaml
record:
  enabled: true
```

A few days of retention for alerts and detections are enough. They are the margin
FrigateVault has to catch up if something fails.

**MQTT.** Frigate must be connected to a broker, usually the Mosquitto app. Create
a Home Assistant user for FrigateVault under *Settings → People → Users*;
Mosquitto accepts it.

**Samba.** Install the *Samba share* app, set a username and password, and leave
`media` and `app_configs` among its enabled shares (`addon_configs` in older
versions). The first one has the recordings; the second one, Frigate's database,
which is only read to recover missed events. From another computer you should be able to open
`smb://<home-assistant-ip>/media` and see `frigate/recordings` inside.

Give Home Assistant a fixed IP address, or a DHCP reservation in your router.

## 2. Find the big disk

Open the ZimaOS **Files** app and look at the name of your big disk or RAID. One
called `NAS-Storage` is `/media/NAS-Storage`, and the archive goes there, for
example in `/media/NAS-Storage/Frigate/archive`. Create that folder.

**`/DATA` is not the big disk**: it lives on the small internal storage, and only
the configuration and the database go there.

## 3. Install

There are two ways. The app store one needs no terminal, and is the newest: a first
install from it has not been tested yet. The other one has been in use for longer.

### From the ZimaOS app store

1. In the ZimaOS *App Store*, add a source with this address. It needs the app store
   of ZimaOS 1.8 or a similar version:
   ```
   https://charliejgallo.github.io/FrigateVault/index.json
   ```
2. Look for **FrigateVault** and choose the **custom install**, because there are
   values to fill in before it starts. They are in the table below.
3. Change the folder of the `/archive` volume to the one from step 2 of this guide.
4. Install, and open the panel at `http://<nas-ip>:8723`.

### Building it on the NAS

1. Turn on SSH in *Settings → Developer Mode → SSH Access*, and connect with your
   ZimaOS user: `ssh <user>@<nas-ip>`.
2. Download it:
   ```bash
   sudo git clone https://github.com/charliejgallo/FrigateVault.git /DATA/FrigateVault
   ```
3. Create the settings file and fill in the values of the table below:
   ```bash
   cd /DATA/FrigateVault && sudo cp .env.example .env && sudo chmod 600 .env && sudo vi .env
   ```
4. Build and start it. The first time takes a few minutes, because it downloads
   ffmpeg:
   ```bash
   sudo ./install-zimaos.sh
   ```

It stops if the archive folder would end up on the system disk. That means the big
disk is not mounted or the path is wrong.

### Values to fill in

| Variable | What to put |
|---|---|
| `FV_SMB_HOST` | IP address of the Home Assistant server |
| `FV_SMB_USER`, `FV_SMB_PASS` | Username and password of the Samba app |
| `FV_MQTT_USER`, `FV_MQTT_PASS` | The MQTT user from step 1 |
| `FV_ARCHIVE_HOST_DIR` | The archive folder. Only when building it; in the app store it is the `/archive` volume |
| `FV_PASSWORD` | Password for the panel. Without one, anyone on your network can open it |
| `FV_LANG` | `en`, `es` or `pt` |
| `FV_NAS_DAYS`, `FV_MAX_GIB` | How long to keep videos, and how much space they may take |
| `TZ` | Your time zone, such as `Europe/Madrid` |

These values are used on the first start only. After that, everything is changed
from the panel.

## 4. Check that it works

1. The status at the top of the panel should go from *starting* to *ok*, with
   *MQTT connected*.
2. Walk in front of a camera. The event appears in the **Events** tab a while after
   it ends: it waits 30 seconds for Frigate to finish writing the video.
3. Open the **Simulator** after a day or two. It works out, from your own events,
   how many days fit in the space you gave it.

If the status does not reach *ok*, it says why. See
[Troubleshooting](#troubleshooting).

In Home Assistant, a *FrigateVault* device appears on its own under the MQTT
integration.

## 5. Copy to Dropbox (optional)

Create your own free app at
[dropbox.com/developers/apps](https://www.dropbox.com/developers/apps): *Create
app* → *Scoped access* → **App folder**. Under *Permissions* enable
`files.content.write` and `files.content.read`. Then paste the **App key** in the
panel's Dropbox tab. No secret is needed: it uses PKCE.

## Update

The panel and Home Assistant show when there is a new version. FrigateVault asks
GitHub once a day and sends nothing about your installation. `FV_UPDATE_CHECK=0`
turns it off on a new installation, and `"update_check": false` in `config.json` on
an existing one.

- **From ZimaOS**: with the store added, the update shows up in the *Update* tab of the
  installed apps, sometimes as *Image update available*. ZimaOS reads its stores
  again once a day, around midnight, so it can take until the next day. Settings and folders stay as
  they are. If the app was installed by hand from a compose file, ZimaOS does not know
  which store it belongs to until its `x-casaos` block has these two lines:
  ```yaml
  id: io.github.charliejgallo.frigatevault
  repo_id: charliejgallo-frigatevault
  ```
- **Built on the NAS**: `docker restart` does **not** run new code, the container has
  to be recreated. This does it, also when the container is managed by ZimaOS:
  ```bash
  cd /DATA/FrigateVault && sudo git pull && sudo ./install-zimaos.sh update
  ```

### Going back

Before a new version touches the database, it is copied to
`/DATA/AppData/frigatevault/backups/before-<new version>/`, with the settings. The
last two copies are kept.

If a new version does not work for you, open the app's settings in ZimaOS and change
the image tag back to the previous version, for example
`ghcr.io/charliejgallo/frigatevault:1.0.0`. That is usually enough. If the older
version cannot read the database, stop the app, put the files of that folder back in
`/DATA/AppData/frigatevault/`, delete `frigatevault.db-wal` and `frigatevault.db-shm`,
and start it. Events archived after the update will be missing from the list until
you use **Recover what is missing**; their videos are not deleted.

## Settings

Everything is changed from the panel and saved in `config.json` inside `/config`.
Environment variables are **only read on first start**, so restarting never undoes
a change made in the panel.

| Variable | Purpose | Default |
|---|---|---|
| `FV_SMB_HOST`, `_SHARE`, `_USER`, `_PASS` | Frigate's share | — |
| `FV_SMB_AUTH` | `negotiate` or `ntlm` | `negotiate` |
| `FV_FRIGATE_ROOT` | Folder inside the share | `frigate` |
| `FV_FRIGATE_DB` | `share/path` of Frigate's database, if it is not found on its own | found |
| `FV_MQTT_HOST`, `_PORT`, `_USER`, `_PASS`, `_TOPIC` | Frigate's broker | same host |
| `FV_LANG` | `en`, `es` or `pt`: panel, alerts and entity names | `en` |
| `FV_EXCLUDE_CAMERAS` | Cameras without video, comma separated | none |
| `FV_KEEP_SNAPSHOTS`, `FV_KEEP_CLEAN` | Event snapshot / clean copy (Frigate ≤ 0.17) | `1` / `0` |
| `FV_PRE_PADDING`, `FV_POST_PADDING` | Seconds before and after | `5` / `5` |
| `FV_SETTLE_DELAY` | Seconds to wait before cutting | `30` |
| `FV_NAS_DAYS`, `FV_DROPBOX_DAYS` | Retention | `90` / `7` |
| `FV_MAX_GIB` | Space cap | `3072` |
| `FV_FAIL_*` | Warning/problem thresholds, see the README | |
| `FV_UPDATE_CHECK` | Ask GitHub once a day for new versions | `1` |
| `FV_HA_ENABLED` | Publish Home Assistant entities | `1` |
| `FV_PASSWORD` | Panel password, only if none is set; stored hashed | none |
| `PUID`, `PGID` | Owner of the archived files | `999` / `1000` |

Set a password: the panel serves your camera footage. Use one of its own, not the one
of the NAS.

### Passwords

The variables are only read on the first start. From then on the app uses its own
`config.json`, in the `/config` folder, readable only by its owner. The panel password
is stored hashed there; the SMB and MQTT ones are not, because the app needs them to
connect.

Anyone who can open the app's settings in ZimaOS can read the variables. Once the app
is running you can delete `FV_SMB_PASS`, `FV_MQTT_PASS` and `FV_PASSWORD` from there.
If `config.json` is ever lost, put them back before starting it: without `FV_PASSWORD`
the panel would open with no password.

To change any of them later, use *Settings* in the panel (since 1.1.0). If you forgot
the panel password, delete the `password_hash` value in `config.json`, set
`FV_PASSWORD` and restart.

## Troubleshooting

```bash
sudo docker logs --tail 100 frigatevault
```

- **The panel does not open and the app keeps restarting**: `FV_SMB_HOST` is empty.
  Fill it in, in the app's settings.
- **It never reaches `ok`**: the reason next to the status says which side fails.
  For MQTT, check the username and password, in *Settings* → *Connections*. For Frigate's folder, check that
  `media` is enabled in the Samba app.
- **"The archive disk is not the usual one"**: the archive folder is there, but it
  is not on the disk FrigateVault knows. The big disk is probably not mounted. Mount
  it and restart FrigateVault. Nothing is written or deleted in the meantime, and
  events wait. If you replaced the disk on purpose, confirm it in the panel.
- **State is `warning`**: a few videos could not be synced. The *Overview* tab
  lists them with the reason.
- **"no recording available" on many events**: Frigate had already purged those
  segments, or the settle delay is too short.
- **"Unable to negotiate common mechanism"**: Kerberos was negotiated where only
  NTLM exists. The client falls back on its own; `FV_SMB_AUTH=ntlm` forces it.
- **The queue keeps growing**: tighten the filters or raise `--workers`.
- **`mkdir /root/.docker: read-only file system`** when running Docker by hand: the
  ZimaOS root filesystem is read-only. Run
  `export DOCKER_CONFIG=/DATA/AppData/.docker` first; the installer already does.
- **`permission denied` on the Docker socket**: use `sudo`.

## Uninstall

Remove it from the ZimaOS screen, without deleting the app's data if it offers to.
If you built it on the NAS, use this instead:

```bash
cd /DATA/FrigateVault && sudo ./install-zimaos.sh down
```

Your videos stay in the archive folder, and the configuration in `/DATA/AppData/frigatevault`.
Delete them by hand if you no longer want them.
