#!/bin/sh
# Installs FrigateVault on ZimaOS.
#
# Run it ON the NAS. The image is built there, so there is no need to
# cross-compile from a laptop.
#
#   ./install-zimaos.sh            build and start
#   ./install-zimaos.sh build      build only
#   ./install-zimaos.sh logs       follow the log
#   ./install-zimaos.sh stop       stop the container (without removing it)
#   ./install-zimaos.sh start      start it again
#   ./install-zimaos.sh restart    restart it
#   ./install-zimaos.sh pause      freeze it (keeps the queue, uses no CPU)
#   ./install-zimaos.sh unpause    unfreeze it
#   ./install-zimaos.sh status     show how it is doing
#   ./install-zimaos.sh down       remove it (data and archive are kept)
#   ./install-zimaos.sh publish    push the image to the local registry, which is
#                                  where ZimaOS installs it from
#   ./install-zimaos.sh update     build, publish and RECREATE the container that
#                                  ZimaOS manages. Use this to run new code once
#                                  the app was installed from the UI
set -e

CONFIG_DIR=${CONFIG_DIR:-/DATA/AppData/frigatevault}
ACTION=${1:-up}

# ZimaOS has a read-only root, so Docker cannot create ~/.docker and fails with
# "read-only file system". Give it somewhere writable.
export DOCKER_CONFIG="${DOCKER_CONFIG:-/DATA/AppData/.docker}"
mkdir -p "$DOCKER_CONFIG" 2>/dev/null || true

# This script always runs what it builds, not the published image.
export FV_IMAGE=frigatevault:latest

compose() {
    if docker compose version >/dev/null 2>&1; then
        docker compose "$@"
    else
        docker-compose "$@"
    fi
}

# Value of a variable in .env, the same file Docker Compose reads.
from_env() {
    sed -n "s/^$1=//p" .env | tail -1 | tr -d "\"'\r"
}

# True if a path would end up on the system disk. That is what happens when the
# big disk is not mounted: the folder is created underneath, on the small eMMC,
# and everything seems to work until it fills up.
on_system_disk() {
    dir=$1
    while [ ! -d "$dir" ]; do dir=$(dirname "$dir"); done
    dev=$(stat -c %d "$dir")
    for sys in / /DATA; do
        [ -d "$sys" ] && [ "$(stat -c %d "$sys")" = "$dev" ] && return 0
    done
    return 1
}

REGISTRY=${REGISTRY:-localhost:5000}

publish_image() {
    # CasaOS always pulls, even with `pull_policy: never`, so installing from its
    # UI needs the image in a registry. This one runs on the NAS itself and only
    # listens on 127.0.0.1.
    if ! docker ps --format '{{.Names}}' | grep -q '^fv-registry$'; then
        echo "==> starting the local registry"
        docker run -d --name fv-registry --restart unless-stopped \
            -p 127.0.0.1:5000:5000 \
            -v /DATA/AppData/fv-registry:/var/lib/registry registry:2 >/dev/null
        sleep 5
    fi
    docker tag frigatevault:latest "$REGISTRY/frigatevault:latest"
    docker push "$REGISTRY/frigatevault:latest" | tail -1
    echo "image published as $REGISTRY/frigatevault:latest"
}

# When the app is installed from the ZimaOS UI, the compose file that counts is
# the one CasaOS keeps in /var/lib/casaos/apps, not the one in this directory.
casaos_compose() {
    ls /var/lib/casaos/apps/*/docker-compose.yml 2>/dev/null | while read -r f; do
        grep -lq 'container_name: frigatevault' "$f" 2>/dev/null && echo "$f"
    done | head -1
}

update_app() {
    echo "==> building"
    docker build -t frigatevault:latest . | tail -1
    publish_image
    APP=$(casaos_compose)
    if [ -n "$APP" ]; then
        # `docker restart` is NOT enough: it restarts the container with the image
        # it already had. Running a new image means recreating it.
        echo "==> recreating the container managed by ZimaOS"
        docker compose -f "$APP" up -d --force-recreate | tail -1
    else
        echo "==> recreating (local compose install)"
        compose up -d --force-recreate | tail -1
    fi
    echo "done"
}

case "$ACTION" in
  publish) publish_image; exit 0 ;;
  update)  update_app; exit 0 ;;
  logs)    compose logs -f --tail=100; exit 0 ;;
  down)    compose down; exit 0 ;;
  stop)    docker stop frigatevault; exit 0 ;;
  start)   docker start frigatevault; exit 0 ;;
  restart) docker restart frigatevault; exit 0 ;;
  # `pause` freezes the processes without closing them: handy to free the CPU for
  # a while without losing the in-memory queue.
  pause)   docker pause frigatevault; exit 0 ;;
  unpause) docker unpause frigatevault; exit 0 ;;
  status)
    docker ps -a --filter name=frigatevault \
      --format "status: {{.Status}}\nports : {{.Ports}}"
    docker exec frigatevault python -m frigatevault.healthcheck >/dev/null 2>&1 \
      && echo "health: ok" || echo "health: NOT responding, or MQTT is down"
    exit 0 ;;
esac

echo "==> checking the environment"
command -v docker >/dev/null || { echo "docker is not installed here"; exit 1; }
# On ZimaOS the Docker socket is usually root-only.
if ! docker ps >/dev/null 2>&1; then
    if [ "$(id -u)" != "0" ]; then
        echo "no permission on Docker: run it again with sudo"
        exit 1
    fi
fi

# Credentials live in .env, never in the compose file.
if [ ! -f .env ]; then
    echo
    echo "STOP: the .env file with the credentials is missing."
    echo "  cp .env.example .env   and fill in FV_SMB_HOST, FV_SMB_USER, FV_SMB_PASS,"
    echo "  FV_MQTT_USER and FV_MQTT_PASS."
    exit 2
fi
chmod 600 .env

ARCHIVE_DIR=${ARCHIVE_DIR:-$(from_env FV_ARCHIVE_HOST_DIR)}
ARCHIVE_DIR=${ARCHIVE_DIR:-/media/NAS-Storage/Media/Frigate/archive}
export FV_ARCHIVE_HOST_DIR="$ARCHIVE_DIR"
if on_system_disk "$ARCHIVE_DIR" && [ "${ALLOW_SYSTEM_DISK:-0}" != "1" ]; then
    echo
    echo "STOP: $ARCHIVE_DIR"
    echo "is on the system disk, not on a data disk. Either the disk is not mounted or"
    echo "the path is wrong. Look for the right one with 'df -h' and set"
    echo "FV_ARCHIVE_HOST_DIR in .env. If it is what you want, run this with"
    echo "ALLOW_SYSTEM_DISK=1."
    exit 3
fi

echo "==> preparing folders"
mkdir -p "$CONFIG_DIR" "$ARCHIVE_DIR"
# The container drops to PUID:PGID right after starting and must be able to write.
PUID=${PUID:-$(from_env PUID)}
PGID=${PGID:-$(from_env PGID)}
# No -R: the archive can hold a huge number of files, and being able to create
# inside is all that is needed.
chown "${PUID:-999}:${PGID:-1000}" "$CONFIG_DIR" "$ARCHIVE_DIR" 2>/dev/null || true

echo "==> building the image (the first time is slow: it brings ffmpeg)"
docker build -t frigatevault:latest .

# Always publish after building: otherwise ZimaOS would silently keep installing
# the previous version.
publish_image

[ "$ACTION" = "build" ] && { echo "image ready and published"; exit 0; }

echo "==> starting"
compose up -d

echo "==> waiting for it to answer"
i=0
while [ $i -lt 40 ]; do
    if docker exec frigatevault python -m frigatevault.healthcheck >/dev/null 2>&1; then
        echo
        # ZimaOS has no `hostname -I`; take the IP from the default route.
        IP=$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
        echo "done. Panel at http://${IP:-<nas-ip>}:8723"
        echo "Suggested first step: open the Simulator and see what your settings"
        echo "will cost before leaving it archiving."
        exit 0
    fi
    i=$((i + 1))
    printf '.'
    sleep 3
done

echo
echo "not healthy after two minutes. Log:"
compose logs --tail=40
exit 1
