# Installing on ZimaOS

## Before you start

You need, from the Home Assistant server:

- **SMB credentials** for the share that holds `/media/frigate` (the Samba add-on
  publishes it as `media`).
- **The MQTT user and password** of Frigate's broker.

Dropbox is optional and is authorized later from the panel.

## ZimaOS quirks

**`/DATA` is not the big disk.** It lives on the small system eMMC. Configuration
and database go there; the video archive must go to the data volume, for example
`/media/NAS-Storage`.

**The root filesystem is read-only.** Docker fails with
`mkdir /root/.docker: read-only file system`. The installer sets a writable
`DOCKER_CONFIG`; if you run Docker by hand, export it yourself.

**The Docker socket is root-only**, even though `docker --version` works. Use
`sudo`.

## Install

Copy the project to the NAS and build it there:

```bash
scp -r FrigateVault/ your-nas:/DATA/
```

```bash
cd /DATA/FrigateVault && cp .env.example .env
```

Fill in `.env`, then:

```bash
sudo ./install-zimaos.sh
```

The first build takes a few minutes because it downloads ffmpeg. The panel ends up
at `http://<nas-ip>:8723`.

Open the **Simulator** before leaving it running: it tells you how many days your
space cap will last with the filters you have.

## Add it to the ZimaOS home screen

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
   CasaOS does not read `.env`, so the credentials go in the file. Git ignores it:
   **do not commit it**.
4. In ZimaOS, press **+** next to *Apps*, choose **Install a customized app** and
   paste the file.

## Update

`docker restart` does **not** run new code: it restarts the container with the
image it already had. It has to be recreated, and when the app was installed from
the ZimaOS screen the compose file that counts is the one CasaOS keeps under
`/var/lib/casaos/apps/`. This does everything:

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

## Dropbox

Create your own free app at
[dropbox.com/developers/apps](https://www.dropbox.com/developers/apps): *Create
app* → *Scoped access* → **App folder**. Under *Permissions* enable
`files.content.write` and `files.content.read`. Then paste the **App key** in the
panel's Dropbox tab. No secret is needed: it uses PKCE.

## Troubleshooting

```bash
sudo ./install-zimaos.sh logs
```

- **State is `advertencia`**: a few videos could not be synced. The *Resumen* tab
  lists them with the reason.
- **"sin grabación disponible" on many events**: Frigate had already purged those
  segments, or the settle delay is too short.
- **"Unable to negotiate common mechanism"**: Kerberos was negotiated where only
  NTLM exists. The client falls back on its own; `FV_SMB_AUTH=ntlm` forces it.
- **The queue keeps growing**: tighten the filters or raise `--workers`.
