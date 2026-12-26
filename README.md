# FrigateVault

Long-term archive for [Frigate](https://frigate.video) events, built to run as a
ZimaOS / CasaOS app on a home NAS (any Docker host works).

Frigate can usually keep a couple of weeks of footage before its disk fills up.
FrigateVault hears about every event over MQTT, cuts its video out of Frigate's
recordings over SMB, stores it on the NAS for as long as you choose, and keeps an
optional second copy on Dropbox.

- **No Frigate API, no mounts, no privileges.** MQTT to find out, SMB in
  userspace to read, ffmpeg to cut without re-encoding.
- **Read-only on the source.** It never writes to or deletes from Frigate.
- **Retention by age and by space**, whichever comes first, with a simulator that
  prices any set of filters using your own history.
- **Web panel** with an event browser and player, and **19 Home Assistant
  entities** through MQTT Discovery.
- **Tells a lost video from a broken system** (see [Health](#health)).

It has been running in one house since September 2026, archiving a few thousand
events a day.

> The panel, the entity names and the code comments are in Spanish. The
> documentation is in English.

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

```bash
cp .env.example .env         # fill in the SMB and MQTT credentials
sudo ./install-zimaos.sh     # builds the image and starts the container
```

The panel is then at `http://<nas-ip>:8723`. Full guide, including how to add it
to the ZimaOS home screen: [docs/INSTALL.md](docs/INSTALL.md).

## Health

One lost video out of thousands is not the same as the archive being down, so
there are three states:

| State | Meaning | `binary_sensor.frigatevault_problema` |
|---|---|---|
| `ok` | Everything works | off |
| `advertencia` (warning) | A few videos ran out of retries; the rest works | off |
| `problema` (problem) | Something that affects everything, or too many lost videos | **on** |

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
| `sensor.frigatevault_estado` | `ok`, `advertencia`, `problema` or `arrancando` |
| `sensor.frigatevault_motivo` | The reason, in a short sentence |
| `sensor.frigatevault_sin_sincronizar` | Videos not synced, reviewed or not |
| `binary_sensor.frigatevault_problema` | On only for real problems |
| `binary_sensor.frigatevault_mqtt` | Connection with Frigate |

If the MQTT broker itself is down, FrigateVault cannot reach Home Assistant
either: its entities become `unavailable`. Alert on that too.

Alerts are also published as JSON on `frigatevault/alert`.

## What protects the archive

Only the purge deletes files, and only those **registered in its database, by
exact path**. There are no directory sweeps and no patterns. Every path is
resolved and checked to be inside the archive first, directories are only removed
with `rmdir`, and nothing is purged while the disk is not responding.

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
| `dropbox.py`, `dropbox_sync.py` | PKCE authorization, uploads, queue and retention |
| `browse.py`, `media.py` | Event browser and thumbnails |
| `api.py`, `web/` | Panel |
