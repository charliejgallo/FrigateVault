# FrigateVault

Long-term archive for [Frigate](https://frigate.video) events, built to run as a
ZimaOS / CasaOS app on a home NAS (any Docker host works).

Frigate can usually keep a couple of weeks of footage before its disk fills up.
FrigateVault hears about every event over MQTT, cuts its video out of Frigate's
recordings over SMB, stores it on the NAS for as long as you choose, and keeps an
optional second copy on Dropbox.

![Event browser with filters by camera, label and time of day](docs/images/events.jpg)

- **No Frigate API, no mounts, no privileges.** MQTT to find out, SMB in
  userspace to read, ffmpeg to cut without re-encoding.
- **Read-only on the source.** It never writes to or deletes from Frigate.
- **Retention by age and by space**, whichever comes first, with a simulator that
  prices any set of filters using your own history.
- **Web panel** with an event browser and player, and **20 Home Assistant
  entities** through MQTT Discovery.
- **Recovers what it missed**: compares Frigate's database with the archive and
  fetches the events that happened while the NAS was off.
- **Tells a lost video from a broken system** (see [Health](#health)).
- **English, Spanish and Portuguese** (see [Languages](#languages)).

> **Made for one particular setup:** Home Assistant and Frigate on one machine,
> recording to its local `media` folder, and the NAS on another. It replaces having
> Frigate record straight to a NAS share, which broke whenever the Frigate server
> started before the NAS. [Is this for you?](docs/INSTALL.md#first-is-this-for-you)

It has been running in one house since September 2026, archiving a few thousand
events a day.

> The cameras and events in these pictures are made up: they come from
> [`tools/demo.py`](tools/demo.py). Code comments, logs and the command line are in
> Spanish.

## Screenshots

| | |
|---|---|
| ![Overview: videos not synced, activity, usage and Dropbox](docs/images/overview.jpg) | ![Player with frame stepping, speed, zoom and stars](docs/images/player.jpg) |
| **Overview** — health, activity, usage and what is waiting | **Player** — frame by frame, up to 4×, zoom, stars, direct links |
| ![Retention simulator](docs/images/simulator.jpg) | <img src="docs/images/mobile.jpg" width="260" alt="The panel on a phone in dark mode"> |
| **Simulator** — what a set of filters costs, from your own history | **On a phone** — light or dark, following the system |

## How it works

```
MQTT frigate/events ("end")                SMB, read-only
            │                                     │
            ▼                                     ▼
      ┌───────────┐    passes filters?    ┌────────────────┐
      │ listener  │─────────────────────▶ │   assembler    │
      └───────────┘                       │    (ffmpeg)    │
                                          └────────────────┘
                                                  │
                                                  ▼
                                         NAS archive ──▶ Dropbox
```

The reasoning and the measurements behind it are in
[docs/DESIGN.md](docs/DESIGN.md).

## Install on ZimaOS

Add this source in the ZimaOS app store, and install FrigateVault
with the custom install, to fill in the SMB and MQTT credentials:

```
https://charliejgallo.github.io/FrigateVault/index.json
```

The panel shows when there is a new
[release](https://github.com/charliejgallo/FrigateVault/releases). It can also be built on the NAS with `install-zimaos.sh`, and other
Docker hosts can use `docker-compose.yml`, which pulls
`ghcr.io/charliejgallo/frigatevault`.

The panel is at `http://<nas-ip>:8723`. The step-by-step guide for a
ZimaBoard, starting with what to prepare in Home Assistant, is in
[docs/INSTALL.md](docs/INSTALL.md).

## Health

One lost video out of thousands is not the same as the archive being down, so
there are three states:

| State | Meaning | `binary_sensor.frigatevault_problem` |
|---|---|---|
| `ok` | Everything works | off |
| `warning` | A few videos ran out of retries; the rest works | off |
| `problem` | Something that affects everything, or too many lost videos | **on** |

**Always a problem**, after a grace period so a short blip does not count:

- MQTT, Frigate itself, its recordings share or the NAS down for 5 minutes;
  Dropbox unreachable for 15
- Dropbox needs authorization, or is full
- Less than 5 % of the NAS disk free, or the purge cannot delete
- The Dropbox queue holds over 200 files and is larger than an hour ago
- The archiving queue overflowed within the last hour
- Nothing archived for 3 hours, even though nothing reported an error

**Lost videos become a problem** when any of these is reached. They can be changed
in the panel, or with environment variables on first start:

| Threshold | Default | Variable |
|---|---|---|
| Failed videos not yet reviewed | 10 | `FV_FAIL_MANY` |
| Share of the last 24 h of events | 1 % | `FV_FAIL_PERCENT` |
| …but never for fewer than | 3 | `FV_FAIL_PERCENT_MIN` |
| Failures in a row | 3 | `FV_FAIL_BURST` |
| …within this many minutes | 60 | `FV_FAIL_BURST_MINUTES` |

A video gets five attempts with a growing wait between them. After that it leaves
the queue, so it cannot block the others, and goes to a list with its name or id,
camera, date, destination, attempts and last error. From the panel it can be:

- **retried** — it stays on the list until it really syncs;
- **marked as reviewed** — this clears the warning, but the video still counts as
  not synced.

The warning also clears by itself if the video syncs later. The list is stored in
the database and survives restarts. A video Dropbox rejected keeps its NAS copy:
the purge will not touch it until someone reviews it.

Outages do not use up attempts. If Frigate's share or the NAS is down, events wait
for as long as it takes.

## Home Assistant

Entities appear on their own through MQTT Discovery. The ones worth putting on a
dashboard or in an automation:

| Entity | What it is |
|---|---|
| `sensor.frigatevault_state` | `ok`, `warning`, `problem` or `starting` |
| `sensor.frigatevault_reason` | The reason, in a short sentence |
| `sensor.frigatevault_unsynced_videos` | Videos not synced, reviewed or not |
| `binary_sensor.frigatevault_problem` | On only for real problems |
| `binary_sensor.frigatevault_mqtt` | Connection with Frigate |
| `update.frigatevault_version` | Whether there is a new version |

If the MQTT broker itself is down, FrigateVault cannot reach Home Assistant
either: its entities become `unavailable`. Alert on that too.

Alerts are also published as JSON on `frigatevault/alert`.

These are the names of an installation that started in English or Portuguese. One
that started in Spanish has `sensor.frigatevault_estado`, `_motivo`,
`_sin_sincronizar` and `binary_sensor.frigatevault_problema`.

## Languages

New installations start in English. Set `FV_LANG` to `es` or `pt` before the first
start, or change it later under **Settings → Language**. It is one setting for the
whole installation: panel, alerts and Home Assistant.

Changing it later keeps every entity id, so dashboards do not break. It does change
the displayed names and the text of the state and reason sensors: an automation
that compares `sensor.frigatevault_state` with `problem` needs updating. Prefer
`binary_sensor.frigatevault_problem`, which is `on` or `off` in every language.

To add a language, copy [`frigatevault/web/i18n/en.json`](frigatevault/web/i18n/en.json)
to a file named after its code and translate the values. It appears in the panel on
its own, and the tests report anything missing.

## What protects the archive

Only the purge deletes files, and only those **registered in its database, by
exact path**. There are no directory sweeps and no patterns. Every path is
resolved and checked to be inside the archive first, directories are only removed
with `rmdir`, and nothing is purged while the disk is not responding.

A small file marks the archive disk. If the NAS starts without that disk mounted,
the folder would still exist, empty, on the system disk: FrigateVault notices the
mark is missing, writes and deletes nothing, and reports a problem.

Starred events are never purged. Dropbox must always keep less than the NAS, so
the NAS can never delete something that only existed in the cloud.

## Command line

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.example.json config.local.json && chmod 600 config.local.json
```

```bash
.venv/bin/python -m frigatevault.cli check            # connectivity and settings
.venv/bin/python -m frigatevault.cli serve            # panel + archiving
.venv/bin/python -m frigatevault.cli watch --dry-run  # what it would do
.venv/bin/python -m frigatevault.cli forecast         # which limit hits first
.venv/bin/python -m frigatevault.cli purge            # simulates; --apply deletes
.venv/bin/python -m frigatevault.cli reconcile        # disk against database
.venv/bin/python -m frigatevault.cli dropbox status
```

## Demo

The real panel on made-up data, without Frigate, a NAS or Dropbox. It needs ffmpeg
and `rsvg-convert`:

```bash
.venv/bin/python tools/demo.py
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

They need ffmpeg. `test_integration_smb.py` talks to a real server and skips
itself without `config.local.json`.

## Layout

| File | What it does |
|---|---|
| `paths.py` | Epochs, UTC windows and segment selection. The most delicate module |
| `smb.py` | SMB client in userspace; tells an outage from a bad file |
| `assembler.py` | Cuts with ffmpeg, skipping damaged segments |
| `mqtt.py` | Listens to `frigate/events` and `frigate/available` |
| `pipeline.py` | One event, from start to finish |
| `service.py` | Queues, workers and periodic loops |
| `db.py` | SQLite state, including the list of failed videos |
| `monitor.py` | Probes for the share and the NAS |
| `health.py` | The only place that decides ok / warning / problem |
| `alerts.py` | When to announce, remind and resolve |
| `ha.py` | Home Assistant entities |
| `retention.py` | Purge by age and space, forecast, reconciliation |
| `simulator.py` | Prices a set of filters with your own history |
| `cloud.py`, `cloud_sync.py` | What a cloud service must offer, and the upload queue and retention |
| `dropbox.py` | The Dropbox client: PKCE authorization, uploads and deletion |
| `recovery.py`, `frigate_db.py` | Finds missed events in Frigate's database |
| `disk_mark.py` | Checks that the archive is on its own disk |
| `updates.py`, `version.py` | Looks for a new release once a day |
| `backup.py` | Copies the database before a new version opens it |
| `i18n.py`, `web/i18n/` | Languages |
| `browse.py`, `media.py` | Event browser and thumbnails |
| `api.py`, `web/` | Panel |

## License

[PolyForm Noncommercial 1.0.0](LICENSE): free for any non-commercial use,
including personal projects, study and research. Commercial use needs a separate
license from the author.

Dependencies are installed separately and keep their own licenses: MIT, BSD,
Apache-2.0, MPL-2.0 (certifi), PSF-2.0 and any OSI license (apsw); paho-mqtt is used under its BSD option.
ffmpeg (LGPL/GPL) runs as a separate program and is not part of this repository.
Anyone distributing a built Docker image must also meet the licenses of what is
inside it, ffmpeg's in particular.

FrigateVault is an independent project, not affiliated with Frigate, Home
Assistant or Dropbox.
