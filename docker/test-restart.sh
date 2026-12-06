#!/bin/sh
# A killed acquire container stays quiet after its restart (#129, #127).
#
#   docker/test-restart.sh [image]        # default deadwax:latest
#
# Sets up a home holding one manifest and a pause marker, starts
# `deadwax acquire --watch` as compose does -- tini, read-only root, restart
# unless-stopped -- kills the watch with SIGKILL, and checks that the restarted
# container comes back paused: the marker is still there, the restart count is
# one rather than climbing, and no yt-dlp or spotDL process is running. The
# container has no network at all, so the check itself cannot reach YouTube,
# and every start reuses the downloaders a first start installed (#159).
# Run by CI's image job; needs only a Docker daemon.

set -eu

IMAGE="${1:-deadwax:latest}"
RUN="dw-restart-$$"
HOME_VOLUME="$RUN-home"
MUSIC_VOLUME="$RUN-music"
PAUSED_LINE="paused since"
WAIT_SECONDS=90

fail() {
    printf 'test-restart: FAIL: %s\n' "$*" >&2
    docker logs "$RUN" >&2 2>&1 || true
    exit 1
}

cleanup() {
    docker rm -f "$RUN" >/dev/null 2>&1 || true
    docker volume rm "$HOME_VOLUME" "$MUSIC_VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

count_paused() {
    docker logs "$RUN" 2>&1 | grep -c "$PAUSED_LINE" || true
}

wait_for_paused() {
    waited=0
    until [ "$(count_paused)" -ge "$1" ]; do
        waited=$((waited + 1))
        [ "$waited" -le "$WAIT_SECONDS" ] || fail "no '$PAUSED_LINE' line number $1 in ${WAIT_SECONDS}s"
        sleep 1
    done
}

tools_seen() {
    # Every process's command line in the container, looking for a downloader.
    # The brackets keep the patterns from matching this command's own line.
    docker exec "$RUN" sh -c 'cat /proc/[0-9]*/cmdline 2>/dev/null | tr "\0" " "' \
        | grep -Eo 'yt-dl[p]|yt_dl[p]|spotd[l]' || true
}

docker volume create "$HOME_VOLUME" >/dev/null
docker volume create "$MUSIC_VOLUME" >/dev/null

docker run --rm --network none \
    -v "$HOME_VOLUME:/data/home" -v "$MUSIC_VOLUME:/data/music" \
    --entrypoint sh "$IMAGE" -c '
set -eu
cd /data/home
git init -q -b main .
git config user.name restart-test
git config user.email restart-test@example.invalid
git config deadwax.branch main
mkdir -p secrets manifests cache/acquire /data/music/library
printf "%s\n" NAVIDROME_URL=http://navidrome.invalid:4533 NAVIDROME_USER=test \
    NAVIDROME_PASSWORD=test MUSICBRAINZ_CONTACT=restart-test@example.invalid \
    >secrets/.env
chmod 600 secrets/.env
printf "%s\n" "cache/" "secrets/" >.gitignore
# One song never attempted, so a watch that ignored the pause would start a
# download; with no network that fails harmlessly, and the check sees it.
cat >manifests/restart.json <<MANIFEST
{"schema_version": 4, "source": "youtube", "playlist": {"name": "restart"},
 "tracks": [{"position": 0, "title": "Restart Test", "artists": ["deadwax"],
             "duration_ms": 200000, "youtube_id": "MusicVideo1"}]}
MANIFEST
git add .gitignore manifests/restart.json
git commit -q -m "test: one manifest"
printf "{\"reason\": \"restart test\", \"at\": \"2026-11-21T00:00:00+00:00\", \"head\": null}\n" \
    >cache/acquire/paused.json
'

# The downloaders are installed once, with the network, as a first start
# would (#159): a dry run, which asks YouTube nothing. The watch below then has
# no network at all, so it starts only on what cache/tools/ already holds.
docker run --rm --read-only --tmpfs /tmp:mode=1777 \
    --tmpfs /home/deadwax:uid=10001,gid=10001,mode=0700 -e DEADWAX_UPDATE_YTDLP=0 \
    -v "$HOME_VOLUME:/data/home" -v "$MUSIC_VOLUME:/data/music" \
    "$IMAGE" deadwax acquire >/dev/null 2>&1 || true
for tool in yt-dlp deno spotdl; do
    docker run --rm --network none -v "$HOME_VOLUME:/data/home" --entrypoint sh "$IMAGE" \
        -c "$tool --version" >/dev/null || fail "the first start did not install $tool"
done

docker run -d --name "$RUN" --network none --init --read-only \
    --tmpfs /tmp:mode=1777 --tmpfs /home/deadwax:uid=10001,gid=10001,mode=0700 \
    --restart unless-stopped -e DEADWAX_UPDATE_YTDLP=0 \
    -v "$HOME_VOLUME:/data/home" -v "$MUSIC_VOLUME:/data/music" \
    "$IMAGE" deadwax acquire --watch --interval 1 >/dev/null

wait_for_paused 1
# SIGKILL the watch, not tini: a crash, which unless-stopped restarts.
docker exec "$RUN" sh -c '
for process in /proc/[0-9]*; do
    if tr "\0" " " <"$process/cmdline" | grep -q "bin/deadwax acquir[e]"; then
        kill -9 "${process#/proc/}"
    fi
done
' || true

waited=0
until [ "$(docker inspect -f '{{.RestartCount}}' "$RUN")" -ge 1 ]; do
    waited=$((waited + 1))
    [ "$waited" -le "$WAIT_SECONDS" ] || fail "the killed container was not restarted"
    sleep 1
done
wait_for_paused 2
# A few more looks at the one-second interval, to be sure it stays down.
sleep 5

[ "$(docker inspect -f '{{.State.Running}}' "$RUN")" = true ] || fail "not running after restart"
[ "$(docker inspect -f '{{.RestartCount}}' "$RUN")" -eq 1 ] || fail "restarting in a loop"
docker exec "$RUN" test -f /data/home/cache/acquire/paused.json || fail "the marker is gone"
seen="$(tools_seen)"
[ -z "$seen" ] || fail "a downloader is running: $seen"

printf 'test-restart: ok: killed, restarted once, still paused, nothing downloading\n'
