# Changelog

The section of each version is published as its release notes.

## 1.2.0

- The upload queue no longer depends on Dropbox, as groundwork for other cloud services.
  Nothing changes for existing installations: same settings, same Home Assistant entities.
- Reviewed videos can be removed from the list of videos not synced. They still count
  as not synced in the database, but are no longer shown.
- The error of a reviewed video is folded.
- The hours under the charts line up with their bars.

## 1.1.0

- The usernames and passwords of Frigate's folder and of MQTT can be changed from the
  panel, under *Settings*. They are tried before being saved, and need no restart.
- The password of the panel can be changed there too.

## 1.0.1

- The Health table says whether the version is up to date, and when that was checked.

## 1.0.0

First numbered version. It has been archiving one house since September 2026.

- Archives every Frigate event to the NAS, with an optional copy on Dropbox.
- Retention by age and by space, with a simulator that prices your filters.
- Web panel with event browser and player, in English, Spanish and Portuguese.
- Home Assistant entities through MQTT Discovery.
- Recovers the events that happened while the NAS was off, from Frigate's database.
- Stops writing if the archive disk is not mounted, instead of filling the system disk.
- Can be installed and updated as a ZimaOS app store. The panel and Home Assistant
  show when there is a new version.
- Backs up its database before the first start of each version.
