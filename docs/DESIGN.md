# Design notes

Why FrigateVault works the way it does. Figures were measured on one real
installation (Frigate as a Home Assistant add-on, a ZimaOS NAS, six cameras), so
take them as an example, not a promise.

## Three assumptions that turned out false

**`clips/` has no video.** Current Frigate versions only keep snapshots there.
Event video is cut on demand from `recordings/`, so "copy the clips" is not a
possible design.

**Frigate's API may not be reachable.** As an add-on, it can be available only
through Home Assistant's ingress. It is not a dependency here.

**`inotify` does not work over CIFS.** The local kernel gets no events from a
remote server, so there is no folder to watch.

Hence: **MQTT to find out, SMB to read, ffmpeg to assemble.**

## Cutting an event

1. Wait for the `end` phase, plus a settle delay. Frigate writes its segments when
   it closes them, so cutting right away always loses the tail.
2. Take `[start − pre, end + post]` and find the overlapping segments in
   `recordings/<YYYY-MM-DD>/<HH>/<camera>/<MM.SS>.mp4`. **Those paths are in UTC.**
   Using local time would extract another moment of the day without any error.
3. Download them, join them with `ffmpeg -c copy`, write to `.part`, rename.

Segment length is measured, not assumed: some cameras alternate 8 and 12 s instead
of a clean 10. The typical length is the median for that camera and hour, and only
what exceeds it by half counts as a gap.

**Damaged segments.** When Frigate stops abruptly it leaves empty or truncated
files. One of them used to sink the whole join. ffmpeg can also do something worse:
if the bad piece is not the first, it skips it and exits successfully, leaving a
short video that looks complete. Bad segments are now dropped and recorded as a
gap. If none is usable, the video is declared lost at once: there is nothing to
retry.

**SMB in userspace** needs no mount and no `CAP_SYS_ADMIN`. It was also far faster:
0.03 s to list a directory that took minutes over a mounted share. Files are opened
in shared mode; the default is exclusive, and overlapping events need the same
segments, so workers were locking each other out.

## Retention

Two policies compete and whichever hits first wins: age, and a space cap. Past the
cap, the oldest files go until usage drops to 95 %, so a full archive lives between
95 and 100 % of the cap. That is normal operation, not an alarm. The disk itself
filling up is.

- **Closed deletion.** Only registered files, by exact path.
- **Tombstones.** The row survives deletion, so nothing is copied again and the
  history still adds up.
- **Dropbox keeps less than the NAS.** This rule removes the only way to lose the
  last copy by purging.
- **Age counts from the event**, not from the copy.

## Queues

The work queue is in memory and dies with every restart, so events are recorded in
the database and a sweep picks up whatever is unfinished. An event that does not
fit in the queue is recorded too, instead of being dropped.

The sweep once re-queued events that were still being processed. Three copies of
one event could then burn three attempts at the same time. There is now a set of
events in flight.

Dropbox has its own queue, newest first: if there is a backlog, what matters most
off-site is what just happened. A `429` pauses the whole batch, and the number of
parallel uploads adapts to how often Dropbox complains.

### Deleting from Dropbox

Expired files used to be deleted one request at a time, about 1.5 per second, and
at most 500 per hour. With a few thousand files expiring every day that barely
kept up, and a backlog of 25,000 built up unnoticed. Nothing was uploaded while
it deleted, either.

Now they go in batches of up to 1,000 (`files/delete_batch`). Dropbox runs each
batch in the background at 4 to 6 files per second, so a batch takes minutes. The
first version waited for it, which held uploads back and gave up too early. Now the
batch is requested, uploads carry on, and its progress is checked every few
seconds, until nothing is expired. Dropbox reports a result per file: only what it
confirms, or says is already gone, is marked as deleted.

## Recovering what was missed

MQTT does not repeat what happened while nobody was listening, and even a restart of
a few seconds can miss an event: comparing 14 days of Frigate with the archive found
9 missing out of 67,761, all next to a restart.

Frigate has them in its SQLite database, several gigabytes in a Samba share. It is
not downloaded: a small SQLite VFS (`apsw`) reads only the pages a query needs, over
SMB, in 64 KiB blocks. Listing 14 days took 23 s and about 100 MB out of 5.8 GB. It
is opened as immutable, so Frigate is never locked or written to. The price is not
seeing the last few minutes, still in Frigate's write-ahead log.

Events are matched by id, not by date, so there is no need to know when the outage
was. What is missing is recorded as pending, and the regular sweep fetches it after
anything new. Purged events are still on record, so they do not come back.

## The right folder on the wrong disk

If the NAS starts without the big disk mounted, Docker creates the missing folder on
the system disk. Everything seems to work, until that disk fills up. Worse, every
archived file looks deleted: the purge would close their records and the Dropbox
queue would be skipped.

The disk carries a file with an id, and the database remembers it. Before writing,
uploading or purging, the two must match. The first time, with no id yet, the disk is
only accepted if some of the latest files are really there.

## An outage is not a failure

The incident behind the current model: the Frigate server went down while one event
was being archived. Its five attempts were spent in about six minutes, the server
came back eight hours later, and the video was already written off.

A failed attempt now asks a question first: *is the share, or the NAS, down right
now?* If so, the event waits and keeps its attempts. Only an error with everything
else working counts against the video. SMB errors are classified by their NT status
for the same reason: "the share is gone" and "access denied to this file" are
different things.

Dropbox works the same way. Network errors, server errors, a full account and
missing authorization pause the queue; only a rejected file spends its attempts.

## Three states, not two

That one lost video kept the Home Assistant sensor on "problem" for over two
months. Meanwhile there were two real outages, of 63 and 42 hours. The alert engine
noticed them, but the sensor had its own separate rule that did not include them,
and it was already on anyway.

Two fixes followed:

- **One function decides** (`health.py`), and Home Assistant, the alerts and the
  panel all read from it. It queries nothing: facts go in, a verdict comes out, so
  tests can stage any failure.
- **A warning level** for isolated losses, with configurable thresholds for when
  they stop being isolated.

Details that matter:

- Losses are counted per **event**: a video and its snapshot failing together are
  one loss.
- Retrying by hand does not reset the date of the first failure. Otherwise three
  retries would look like a burst.
- "Reviewed" is not "synced". It silences the warning and nothing else.
- An event with no recording is normal: Frigate discards many. It only counts as
  lost if an earlier attempt had failed, which means the footage did exist.
- "Nothing archived for hours" is read from the database, not from a counter, so a
  restart cannot hide it.
- Warnings are announced once. Problems are repeated every six hours, and both are
  announced again when they clear.

## Updates

FrigateVault does not update itself. Replacing its own container would need the
Docker socket, which is full control of the NAS, for a service that otherwise runs
without privileges.

ZimaOS already does it for the apps linked to one of its stores, by the `id` and
`repo_id` of their `x-casaos` block. Since the store format
changed, a store is a set of static files with an `index.json`, built from `Apps/` with
the official action and published on GitHub Pages by the `store` workflow. The older
format, a zip of the repository, is only read by older versions: ZimaOS 1.8 still
accepts it on its command line, into a list that its app store does not show.

ZimaOS undoes an update when the download fails, but not when the new version starts
badly. That is why the database is copied before a new version first opens it. The
copy is named after the version that arrives, not the date: if that version crashes
in a loop, the first copy, the good one, is never overwritten.

**To release a version**, change `frigatevault/version.py`, add its section to
`CHANGELOG.md`, commit, and push a tag such as `v1.2.0`. The workflow runs the tests,
publishes the image, creates the release and, last, changes the version in
`Apps/FrigateVault/docker-compose.yml` and publishes the store. In any other order ZimaOS could offer an image
that does not exist yet.

## Smaller lessons

- **A broad `missing_ok` turns a network failure into missing videos.** "Does not
  exist" and "could not ask" must be different types.
- **A fixed MQTT `client_id` is a trap**: two instances evict each other forever,
  with no visible error.
- **Do not work inside the MQTT callback.** It blocks reception, and SQLite
  connections belong to the thread that opened them.
- **The same code can authenticate on macOS and fail in a container**: Debian ships
  Kerberos libraries, so negotiation picks GSSAPI against a Samba that only speaks
  NTLM.
- **Never `chown -R` a large archive on start.**
- **Silence proves nothing.** Event rates vary enormously by hour, so liveness
  comes from connections and from the last archived event, not from traffic.
- **Frigate 0.18 dropped the annotated `.jpg`.** Only `-clean.webp` remains, and it
  is archived as the event's snapshot.
