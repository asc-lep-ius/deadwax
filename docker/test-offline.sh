#!/bin/sh
# An offline first start waits rather than restarting in a loop (#159).
#
#   docker/test-offline.sh [image]        # default deadwax:latest
#
# Starts `deadwax acquire --watch` as compose does, on a fresh home holding a
# secrets/.env and a manifest but no installed downloader, with no network at
# all, and checks that after two of the entrypoint's one-minute rounds the
# container is still running, has never restarted, and has said each round
# which tool it could not install. Run by CI's image job; needs only a Docker
# daemon, and the container cannot reach anything.

set -eu

IMAGE="${1:-deadwax:latest}"
RUN="dw-offline-$$"
HOME_VOLUME="$RUN-home"
WAITING_LINE="trying again in a minute"
WAIT_SECONDS=150

fail() {
    printf 'test-offline: FAIL: %s\n' "$*" >&2
    docker logs "$RUN" >&2 2>&1 || true
    exit 1
}

cleanup() {
    docker rm -f "$RUN" >/dev/null 2>&1 || true
    docker volume rm "$HOME_VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker volume create "$HOME_VOLUME" >/dev/null
docker run --rm --network none -v "$HOME_VOLUME:/data/home" --entrypoint sh "$IMAGE" -c '
mkdir -p /data/home/secrets /data/home/manifests
: >/data/home/secrets/.env
printf "{}\n" >/data/home/manifests/offline.json
'

docker run -d --name "$RUN" --network none --init --read-only \
    --tmpfs /tmp:mode=1777 --tmpfs /home/deadwax:uid=10001,gid=10001,mode=0700 \
    --restart unless-stopped -v "$HOME_VOLUME:/data/home" \
    "$IMAGE" deadwax acquire --watch >/dev/null

waited=0
until [ "$(docker logs "$RUN" 2>&1 | grep -c "$WAITING_LINE" || true)" -ge 2 ]; do
    waited=$((waited + 1))
    [ "$waited" -le "$WAIT_SECONDS" ] || fail "no second '$WAITING_LINE' in ${WAIT_SECONDS}s"
    sleep 1
done

[ "$(docker inspect -f '{{.State.Running}}' "$RUN")" = true ] || fail "not running"
[ "$(docker inspect -f '{{.RestartCount}}' "$RUN")" -eq 0 ] || fail "restarted"
for tool in yt-dlp deno spotdl; do
    docker logs "$RUN" 2>&1 | grep -q "could not install $tool: " || fail "never named $tool"
done

printf 'test-offline: ok: waited two rounds offline, naming each tool, never restarted\n'
