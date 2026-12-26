# Installing on a ZimaBoard

Step by step, for a ZimaBoard or any other NAS with ZimaOS. It was written and
tested on a ZimaBoard 2 with ZimaOS 1.8. CasaOS and other Docker hosts should work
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

## 2. Prepare the ZimaBoard

1. Turn on SSH: *Settings → Developer Mode → SSH Access*.
2. Connect with your ZimaOS user:
   ```bash
   ssh <user>@<nas-ip>
   ```
3. Find where the big disk is mounted:
   ```bash
   df -h | grep /media
   ```
   With a RAID called `NAS-Storage` it is `/media/NAS-Storage`. The archive goes
   there. **`/DATA` is not the big disk**: it lives on the small internal storage,
   and only the configuration and the database go there.

## 3. Download and configure

```bash
sudo git clone https://github.com/charliejgallo/FrigateVault.git /DATA/FrigateVault
```

```bash
cd /DATA/FrigateVault && sudo cp .env.example .env && sudo chmod 600 .env
```

```bash
sudo vi .env
```

What you need to fill in:

| Variable | What to put |
|---|---|
| `FV_SMB_HOST` | IP address of the Home Assistant server |
| `FV_SMB_USER`, `FV_SMB_PASS` | Username and password of the Samba app |
| `FV_MQTT_USER`, `FV_MQTT_PASS` | The MQTT user from step 1 |
| `FV_ARCHIVE_HOST_DIR` | A folder on the big disk, such as `/media/NAS-Storage/Frigate/archive` |
| `FV_PASSWORD` | Password for the panel |
| `FV_LANG` | `en`, `es` or `pt` |
| `FV_NAS_DAYS`, `FV_MAX_GIB` | How long to keep videos, and how much space they may take |
| `TZ` | Your time zone, such as `Europe/Madrid` |

These values are used on the first start only. After that, everything is changed
from the panel.

## 4. Install

```bash
sudo ./install-zimaos.sh
```

It builds the image on the ZimaBoard itself, which takes a few minutes the first
time because it downloads ffmpeg. At the end it shows the address of the panel:
`http://<nas-ip>:8723`.

It stops if the archive folder would end up on the system disk. That means the big
disk is not mounted or the path is wrong.

## 5. Check that it works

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

## 6. Add it to the ZimaOS home screen (optional)

CasaOS always pulls images, even with `pull_policy: never`, so the image has to be
in a registry. The installer runs one on the NAS that only listens on `127.0.0.1`.

1. Remove the container started by the installer, which holds the same name and
   port. Data lives in the volumes and is kept:
   ```bash
   sudo ./install-zimaos.sh down
   ```
2. Publish the image:
   ```bash
   sudo ./install-zimaos.sh publish
   ```
3. Copy `casaos-app.example.yml` to `casaos-app.yml` and replace the placeholders.
   CasaOS does not read `.env`, so the credentials and the archive path go in the
   file. Git ignores it: **do not commit it**.
4. In ZimaOS, press **+** next to *Apps*, choose **Install a customized app** and
   paste the file.

## 7. Copy to Dropbox (optional)

Create your own free app at
[dropbox.com/developers/apps](https://www.dropbox.com/developers/apps): *Create
app* → *Scoped access* → **App folder**. Under *Permissions* enable
`files.content.write` and `files.content.read`. Then paste the **App key** in the
panel's Dropbox tab. No secret is needed: it uses PKCE.

## Update

`docker restart` does **not** run new code: it restarts the container with the
image it already had. It has to be recreated, and when the app was installed from
the ZimaOS screen the compose file that counts is the one CasaOS keeps under
`/var/lib/casaos/apps/`. This does everything:

```bash
cd /DATA/FrigateVault && sudo git pull
```

```bash
sudo ./install-zimaos.sh update
```

Database migrations run on start. Back up `/DATA/AppData/frigatevault/` first if
you want a way back.

An app installed from the ZimaOS screen keeps its own compose file, so new options
such as the log size cap have to be added there by hand.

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
| `FV_HA_ENABLED` | Publish Home Assistant entities | `1` |
| `FV_PASSWORD` | Panel password, only if none is set; stored hashed | none |
| `PUID`, `PGID` | Owner of the archived files | `999` / `1000` |

Set a password: the panel serves your camera footage.

## Troubleshooting

```bash
cd /DATA/FrigateVault && sudo ./install-zimaos.sh logs
```

- **It never reaches `ok`**: the reason next to the status says which side fails.
  For MQTT, check the username and password. For Frigate's folder, check that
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

```bash
cd /DATA/FrigateVault && sudo ./install-zimaos.sh down
```

If you installed it from the ZimaOS screen, remove it from there, without deleting
the app's data if it offers to. Your videos stay
in the archive folder, and the configuration in `/DATA/AppData/frigatevault`.
Delete them by hand if you no longer want them.
