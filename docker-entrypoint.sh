#!/bin/sh
# Fixes volume ownership and drops root before starting.
#
# ZimaOS volumes arrive owned by root, so a process without privileges could not
# write to them. They are fixed here and root is dropped right away: the service
# needs nothing from it (SMB runs in userspace, no mounts, no CAP_SYS_ADMIN).
set -e

if [ "$(id -u)" = "0" ]; then
    if ! getent group "$PGID" >/dev/null 2>&1; then
        groupadd -g "$PGID" frigatevault 2>/dev/null || true
    fi
    if ! getent passwd "$PUID" >/dev/null 2>&1; then
        useradd -u "$PUID" -g "$PGID" -M -s /sbin/nologin frigatevault 2>/dev/null || true
    fi
    # Top directory only, NEVER recursive: the archive can hold hundreds of
    # thousands of files and a chown -R on every start would take forever.
    # Being able to create inside is enough; existing files keep their owner.
    for d in /config /archive; do
        [ -d "$d" ] || continue
        chown "$PUID:$PGID" "$d" 2>/dev/null || true
    done
    # The database and the tokens are only a handful of files.
    find /config -maxdepth 1 -type f -exec chown "$PUID:$PGID" {} + 2>/dev/null || true
    exec gosu "$PUID:$PGID" "$@"
fi

exec "$@"
