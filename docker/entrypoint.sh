#!/bin/sh
# deadwax's container entrypoint (#129, #159).
#
# 1. Refuses to run as root: the image's root filesystem is read-only, and every
#    file deadwax writes on a bind mount must belong to the host user Navidrome
#    reads as (PUID/PGID in compose's .env).
# 2. For a long-running service -- a `deadwax ... --watch` or `--serve` -- waits
#    rather than exits until the home is set up: no secrets/.env, and for
#    `acquire --watch` no manifest either. Each would otherwise refuse, exit and
#    be restarted by `restart: unless-stopped`, in a loop. It waits the same
#    way while deadwax.toml switches the service's feature off, since a compose
#    profile and a [features] switch are two places that can disagree.
# 3. Then installs the downloaders the command runs, which the image does not
#    ship (#159): yt-dlp with yt-dlp-ejs, and deno, which yt-dlp's documentation
#    lists as its requirements, for acquire and request --serve; spotDL for
#    acquire; yt-dlp alone for `snapshot --from-youtube`. Each is installed at
#    the version and hashes docker/tools.lock pins, into the home's
#    cache/tools/, a volume, and reused from there on every later start, with
#    no network. A hash mismatch refuses the install. A service that cannot
#    install a tool it has no earlier good install of waits, logging once a
#    minute what and why, rather than exit and be restarted in a loop; a
#    one-off command exits 69 instead. DEADWAX_INSTALL_TOOLS=0 installs
#    nothing, leaving PATH's own. A tool it could not install leaves
#    cache/tools/failed/<command>.<tool>, the time and the line it logged, for
#    doctor to tell "not yet" from "could not" (#178); that command's start
#    that installs the tool removes it.
# 4. With DEADWAX_UPDATE_YTDLP=1, a service then installs the latest yt-dlp
#    over the pinned one, since YouTube breaks yt-dlp often. A failed upgrade
#    logs and goes on with the yt-dlp already there.
#
# Anything else -- `deadwax init`, `deadwax doctor`, `sh` -- runs at once.

set -eu

INIT_COMMAND="docker compose run --rm sync deadwax init"
WAIT_SECONDS=60
# The interpreter the installed tools run under.
PYTHON="${DEADWAX_TOOLS_PYTHON:-/usr/local/bin/python3}"
# The interpreter deadwax is installed under, which reads deadwax.toml.
DEADWAX_PYTHON="${DEADWAX_PYTHON:-/opt/deadwax/bin/python}"
# The versions and hashes of every tool installed below (docker/tools.lock).
LOCK="${DEADWAX_TOOLS_LOCK:-/usr/local/share/deadwax/tools.lock}"

home="${DEADWAX_HOME:-/data/home}"
tools="$home/cache/tools"
pinned="$tools/pinned"
failed="$tools/failed"
# The deadwax command this start runs (acquire, request, snapshot), which
# names its records under $failed.
service="${2:-}"

log() {
    printf 'deadwax-entrypoint: %s\n' "$*" >&2
}

long_running() {
    [ "${1:-}" = deadwax ] || return 1
    for argument in "$@"; do
        case "$argument" in
            --watch | --serve) return 0 ;;
        esac
    done
    return 1
}

watches_downloads() {
    [ "${1:-}" = deadwax ] && [ "${2:-}" = acquire ] || return 1
    for argument in "$@"; do
        [ "$argument" = --watch ] && return 0
    done
    return 1
}

feature_of() {
    # The deadwax.toml switch a long-running service needs; sync is the core.
    case "${2:-}" in
        acquire) echo download ;;
        request) echo phone ;;
        narrate) echo books ;;
        radio) echo radio ;;
    esac
}

switched_off() {
    # Why the feature is off, or nothing: deadwax's own parser decides, so a
    # file it refuses is a reason to wait as much as a switch set to false.
    "$DEADWAX_PYTHON" -c '
import sys
from deadwax import features
try:
    switches = features.load(features.config_path())
except features.FeatureError as exc:
    print(exc)
else:
    if not switches.enabled(sys.argv[1]):
        print(switches.refusal(sys.argv[2], [sys.argv[1]]))
' "$1" "$2" 2>&1
}

wait_for_feature() {
    feature="$(feature_of "$@")"
    [ -n "$feature" ] || return 0
    while reason="$(switched_off "$feature" "$2")" && [ -n "$reason" ]; do
        log "$reason. Or drop '$feature' from COMPOSE_PROFILES in compose's .env. Waiting."
        rest
    done
}

has_manifest() {
    for manifest in "$home"/manifests/*.json; do
        [ -f "$manifest" ] && return 0
    done
    return 1
}

rest() {
    # In the background, so a stop signal ends the wait at once.
    sleep "$WAIT_SECONDS" &
    wait $!
}

wait_for_init() {
    while [ ! -f "$home/secrets/.env" ]; do
        log "$home/secrets/.env does not exist yet: run '$INIT_COMMAND'. Waiting."
        rest
    done
}

wait_for_manifest() {
    while ! has_manifest; do
        log "no manifest in $home/manifests yet: import a playlist with" \
            "'docker compose run --rm sync deadwax snapshot --from-youtube <url> --commit' or" \
            "'... --from-csv <exportify.zip> --commit'. Waiting."
        rest
    done
}

lock_section() {
    # The lines of tools.lock's [$1] section.
    [ -f "$LOCK" ] || return 0
    awk -v open="[$1]" '$0 == open { on = 1; next } /^\[/ { on = 0 } on' "$LOCK"
}

dist_version() {
    # The version of distribution $2 a dist-info directory in $1 names, read
    # without running anything.
    for info in "$1"/"$2"-*.dist-info; do
        [ -d "$info" ] || continue
        info="${info##*/"$2"-}"
        printf '%s\n' "${info%.dist-info}"
        return 0
    done
    printf 'unknown\n'
}

target_of() {
    # Where bin/$1 leads -- a wrapper's PYTHONPATH, a link's target -- or nothing.
    if [ -L "$tools/bin/$1" ]; then
        readlink "$tools/bin/$1"
    elif [ -f "$tools/bin/$1" ]; then
        sed -n 's/^PYTHONPATH="\(.*\)" exec .*/\1/p' "$tools/bin/$1"
    fi
}

usable() {
    # bin/$1 runs, and what it leads to is still there: an earlier good install.
    target="$(target_of "$1")"
    [ -n "$target" ] && [ -e "$target" ] && [ -x "$tools/bin/$1" ]
}

in_use_version() {
    target="$(target_of "$1")"
    case "$1" in
        yt-dlp) dist_version "$target" yt_dlp ;;
        spotdl) dist_version "$target" spotdl ;;
        deno)
            target="${target%/deno}"
            target="${target##*/deno-}"
            printf '%s\n' "${target%%-*}"
            ;;
    esac
}

point() {
    # bin/$1 at $2: a wrapper running Python module $3 from it, or a link to it.
    new="$tools/bin/.$1.new"
    rm -f "$new"
    if [ -n "${3:-}" ]; then
        printf '#!/bin/sh\nPYTHONPATH="%s" exec %s -m %s "$@"\n' "$2" "$PYTHON" "$3" \
            >"$new" && chmod 755 "$new" || return 1
    else
        ln -s "$2" "$new" || return 1
    fi
    mv -f "$new" "$tools/bin/$1" || return 1
    if [ ! -x "$tools/bin/$1" ]; then
        # A home on a noexec mount: PATH would find the program and fail on it.
        rm -f "$tools/bin/$1"
        failure="$tools cannot hold a program (a noexec mount?)"
        return 1
    fi
}

summary() {
    # uv's first lines, on one line, without its box drawing.
    head -n 8 "$1" | sed 's/^[[:space:]×╰─▶]*//' | grep -v '^$' | tr '\n' ' ' | sed 's/ *$//'
}

new_staging() {
    staging="$(mktemp -d "$tools/.staging.XXXXXX")" && return 0
    failure="cannot write $tools"
    return 1
}

settle() {
    # The finished staging directory becomes $dir, the pinned install.
    : >"$staging/.complete" && mkdir -p "$pinned" && rm -rf "$dir" && mv "$staging" "$dir" \
        && return 0
    failure="cannot move $staging to $dir"
    return 1
}

install_python() {
    # Tool $1, Python distribution $2, at the versions and hashes tools.lock
    # pins, into its own directory under pinned/; reused when already there.
    lock_section "$1" >"$tools/.section" || return 1
    if [ ! -s "$tools/.section" ]; then
        failure="$LOCK has no [$1] section"
        return 1
    fi
    dir="$pinned/$1-$(sha256sum <"$tools/.section" | cut -c 1-16)"
    kept="$kept $dir"
    if [ -f "$dir/.complete" ]; then
        rm -f "$tools/.section"
        log "using $1 $(dist_version "$dir" "$2"), installed in $dir by an earlier start"
        return 0
    fi
    new_staging || return 1
    mv "$tools/.section" "$staging.txt" || return 1
    # One retry: a service tries again every minute anyway, and uv's default
    # three would stretch an offline start's minute to several.
    if ! UV_HTTP_RETRIES=1 uv pip install --quiet --python "$PYTHON" --target "$staging" \
        --require-hashes -r "$staging.txt" >"$staging.log" 2>&1; then
        failure="$(summary "$staging.log")"
        rm -rf "$staging" "$staging.txt" "$staging.log"
        return 1
    fi
    rm -f "$staging.txt" "$staging.log"
    settle || return 1
    log "installed $1 $(dist_version "$dir" "$2") in $dir"
}

install_deno() {
    # deno's release archive for this machine, checked against tools.lock's
    # sha256 before anything is unpacked from it.
    row="$(lock_section deno | awk -v machine="$(uname -m)" '$1 == machine')"
    if [ -z "$row" ]; then
        failure="$LOCK pins no deno for $(uname -m)"
        return 1
    fi
    # shellcheck disable=SC2086 # the row's four fields, split on purpose
    set -- $row
    version="$2"
    dir="$pinned/deno-$version-$(printf '%s' "$3" | cut -c 1-16)"
    kept="$kept $dir"
    if [ -x "$dir/deno" ] && [ -f "$dir/.complete" ]; then
        log "using deno $version, installed in $dir by an earlier start"
        return 0
    fi
    new_staging || return 1
    if ! "$PYTHON" -I -c "$FETCH_DENO" "$4" "$3" "$staging/deno" >"$staging.log" 2>&1; then
        failure="$(tail -n 1 "$staging.log")"
        rm -rf "$staging" "$staging.log"
        return 1
    fi
    rm -f "$staging.log"
    settle || return 1
    log "installed deno $version in $dir"
}

# Run by the image's Python, which needs nothing but the standard library.
FETCH_DENO='
import hashlib, os, sys, tempfile, urllib.request, zipfile
url, expected, destination = sys.argv[1:]
digest = hashlib.sha256()
with tempfile.TemporaryFile() as archive:
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                archive.write(chunk)
    except OSError as exc:
        sys.exit(f"cannot fetch {url}: {exc}")
    if digest.hexdigest() != expected:
        sys.exit(f"sha256 mismatch: {url} is {digest.hexdigest()}, tools.lock says {expected}")
    archive.seek(0)
    with zipfile.ZipFile(archive) as bundle, bundle.open("deno") as member:
        with open(destination, "wb") as out:
            while chunk := member.read(1 << 20):
                out.write(chunk)
os.chmod(destination, 0o755)
'

note_failure() {
    # $failed/<service>.$1: when, and the line just logged. Best effort: a
    # record that cannot be written changes nothing about the start.
    record="$failed/$service.$1"
    if mkdir -p "$failed" 2>/dev/null \
        && printf '%s\n%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "could not install $1: $2" \
            >"$record.new" 2>/dev/null \
        && mv -f "$record.new" "$record" 2>/dev/null; then
        return 0
    fi
    rm -f "$record.new" 2>/dev/null || :
}

ensure_tool() {
    failure=""
    case "$1" in
        yt-dlp)
            install_python yt-dlp yt_dlp || return 1
            # An upgrade an earlier start made stays in use, by a one-off
            # command too, until a service's start makes its own.
            if [ "${DEADWAX_UPDATE_YTDLP:-1}" = 1 ]; then
                case "$(target_of yt-dlp)" in
                    "$tools"/yt-dlp-*) usable yt-dlp && return 0 ;;
                esac
            fi
            point yt-dlp "$dir" yt_dlp
            ;;
        spotdl) install_python spotdl spotdl && point spotdl "$dir" spotdl ;;
        deno) install_deno && point deno "$dir/deno" ;;
        *)
            failure="no such tool"
            return 1
            ;;
    esac
}

prune_pinned() {
    # Keeps what this start pinned, whatever a bin/ entry leads to, and what
    # one led to before this start re-pointed it: another container may be
    # running it now.
    targets="$kept $before"
    for program in "$tools"/bin/*; do
        [ -e "$program" ] || continue
        targets="$targets $(target_of "${program##*/}")"
    done
    for old in "$pinned"/*; do
        [ -d "$old" ] || continue
        case " $targets " in
            *" $old "* | *" $old/deno "*) ;;
            *) rm -rf "$old" ;;
        esac
    done
}

update_ytdlp() {
    # The latest yt-dlp over the pinned one, since YouTube breaks yt-dlp often.
    pinned_version="$(dist_version "$dir" yt_dlp)"
    new_staging || return 1
    if ! uv pip install --quiet --python "$PYTHON" --target "$staging" "yt-dlp[default]" \
        >"$staging.log" 2>&1; then
        failure="$(summary "$staging.log")"
        rm -rf "$staging" "$staging.log"
        return 1
    fi
    rm -f "$staging.log"
    version="$(dist_version "$staging" yt_dlp)"
    target="$tools/yt-dlp-$version"
    previous="$(target_of yt-dlp)"
    if [ -d "$target" ]; then
        rm -rf "$staging"
    else
        mv "$staging" "$target" || return 1
    fi
    point yt-dlp "$target" yt_dlp || return 1
    # Keep the one just replaced too: another container may be running it now.
    for old in "$tools"/yt-dlp-*; do
        [ -d "$old" ] || continue
        [ "$old" = "$target" ] || [ "$old" = "$previous" ] || rm -rf "$old"
    done
    log "installed yt-dlp $version, the latest, in $target (pinned: $pinned_version)"
}

install_tools() {
    # Installs each tool named after the mode ('upgrade' or 'pinned'), one
    # container at a time. Leaves in $missing the ones that failed with no
    # earlier good install to fall back on. Every step is checked by hand: this
    # runs where errexit is off.
    mode="$1"
    shift
    missing=""
    kept=""
    upgrading=0
    [ "$mode" = upgrade ] && [ "${DEADWAX_UPDATE_YTDLP:-1}" = 1 ] && upgrading=1
    if ! mkdir -p "$tools/bin" 2>/dev/null || ! touch "$tools/.lock" 2>/dev/null; then
        for tool in "$@"; do
            log "could not install $tool: cannot write $tools"
            usable "$tool" || missing="$missing $tool"
        done
        return 0
    fi
    # Every service runs this at start, on one volume: one at a time.
    exec 9>>"$tools/.lock"
    if ! flock 9; then
        exec 9>&-
        for tool in "$@"; do
            log "could not install $tool: cannot lock $tools/.lock"
            note_failure "$tool" "cannot lock $tools/.lock"
            usable "$tool" || missing="$missing $tool"
        done
        return 0
    fi
    before=""
    for program in "$tools"/bin/*; do
        [ -e "$program" ] || continue
        before="$before $(target_of "${program##*/}")"
    done
    # Left by a start stopped mid-install; nobody else holds the lock.
    rm -rf "$tools"/.staging.* "$tools/.section"
    ytdlp_pinned=""
    for tool in "$@"; do
        if ensure_tool "$tool"; then
            rm -f "$failed/$service.$tool"
            [ "$tool" = yt-dlp ] && ytdlp_pinned="$dir"
        elif usable "$tool"; then
            log "could not install $tool: $failure. Continuing on $tool" \
                "$(in_use_version "$tool"), installed by an earlier start"
            note_failure "$tool" "$failure"
        else
            log "could not install $tool: $failure"
            note_failure "$tool" "$failure"
            missing="$missing $tool"
        fi
    done
    if [ -z "$missing" ] && [ "$upgrading" = 1 ] && [ -n "$ytdlp_pinned" ]; then
        dir="$ytdlp_pinned"
        if ! update_ytdlp; then
            log "yt-dlp upgrade failed: $failure. Continuing on yt-dlp $(in_use_version yt-dlp)"
        fi
    fi
    prune_pinned
    exec 9>&-
}

needed_tools() {
    # The tools tools.lock pins that this command runs, space-separated.
    [ "${DEADWAX_INSTALL_TOOLS:-1}" = 1 ] && [ "${1:-}" = deadwax ] || return 0
    for argument in "$@"; do
        case "$argument" in
            --help | -h | --resume) return 0 ;;
        esac
    done
    case "${2:-}" in
        acquire) echo "yt-dlp deno spotdl" ;;
        request) long_running "$@" && echo "yt-dlp deno" ;;
        snapshot)
            for argument in "$@"; do
                case "$argument" in
                    --from-youtube | --from-youtube=*) echo yt-dlp ;;
                esac
            done
            ;;
    esac
    return 0
}

if [ "$(id -u)" = 0 ]; then
    log "refusing to run as root. Run as the user that owns the volumes, e.g." \
        "'user: \"\${PUID}:\${PGID}\"' in compose.yaml, or 'docker run --user'."
    exit 64
fi

PATH="$tools/bin:$PATH"
export PATH

tools_needed="$(needed_tools "$@")"

if long_running "$@"; then
    trap 'exit 0' TERM INT
    wait_for_init
    wait_for_feature "$@"
    if watches_downloads "$@"; then
        wait_for_manifest
    fi
    if [ -n "$tools_needed" ]; then
        # shellcheck disable=SC2086 # one word per tool
        while install_tools upgrade $tools_needed; [ -n "$missing" ]; do
            log "cannot start '$*' without$missing; trying again in a minute. Waiting."
            rest
        done
    fi
    trap - TERM INT
elif [ -n "$tools_needed" ]; then
    # shellcheck disable=SC2086 # one word per tool
    install_tools pinned $tools_needed || :
    if [ -n "$missing" ]; then
        log "'$*' cannot run without$missing; run it again once the install above succeeds."
        exit 69
    fi
fi

exec "$@"
