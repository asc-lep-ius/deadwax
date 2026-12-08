#!/bin/sh
# The corresponding source of the images' copyleft packages (#154), run as root
# in the Dockerfile's source stages, which start from the books image.
#
#   source-bundle.sh resolve OUT [ADMINDIR...]
#       Lists the copyleft packages copyleft.py finds in this image, and in each
#       other dpkg database named (base's), and writes OUT/SOURCES: one line per
#       file of each source owed, as <source> <version> <file> <size> <hash>,
#       tab-separated. That is every copyleft Debian package's source package
#       at the exact version installed, and the source packages of the Haskell
#       libraries statically linked into a Haskell executable among them
#       (HASKELL_EXECUTABLES); and, for each wheel copyleft.py lists as
#       `bundle`, the files upstream-sources.tsv pins for its version, also
#       written to OUT/UPSTREAM with their URLs. Every source must resolve, on
#       the Debian archive this image was installed from or in that table; one
#       that does not fails the stage, naming it, so no bundle is made without it.
#
#   source-bundle.sh fetch OUT
#       Downloads every file OUT/SOURCES names: the Debian ones into
#       OUT/debian/, as apt-get source does (checked against the archive's
#       signed Sources index), the pinned upstream ones into OUT/upstream/.
#       Then checks each against the size and hash SOURCES recorded.
#
#   source-bundle.sh static-sources PACKAGE...
#       Prints <source> <version> for each Haskell library source package the
#       named executables link, from the -dev package HASKELL_EXECUTABLES maps
#       them to. Libraries GHC itself provides are left out: they are the
#       compiler's, a System Library in the GPL's terms.
set -eu

here=$(dirname "$0")
tab=$(printf '\t')
APT_CACHE=${APT_CACHE:-apt-cache}
# Debian builds a Haskell executable statically against its libraries' -dev
# packages and records no Built-Using for them; pandoc's are those
# libghc-pandoc-dev depends on.
HASKELL_EXECUTABLES="pandoc=libghc-pandoc-dev"

fail() {
    echo "source-bundle: $*" >&2
    exit 1
}

static_sources() {
    for executable in "$@"; do
        dev=""
        for entry in $HASKELL_EXECUTABLES; do
            [ "${entry%%=*}" = "$executable" ] && dev=${entry#*=}
        done
        [ -n "$dev" ] || fail "$executable is not in HASKELL_EXECUTABLES"
        closure=$($APT_CACHE depends --recurse --no-recommends --no-suggests --no-conflicts \
            --no-breaks --no-replaces --no-enhances "$dev") || fail "apt-cache depends $dev failed"
        packages=$(printf '%s\n' "$closure" | grep -E '^libghc-[^ ]+-dev$' | sort -u) \
            || fail "$dev depends on no Haskell library; apt-cache said: $closure"
        for package in $packages; do
            shown=$($APT_CACHE show --no-all-versions "$package") \
                || fail "apt-cache show $package failed"
            printf '%s\n' "$shown" | awk -v OFS="$tab" -v p="$package" '
                /^Source:/ { source = $2; if ($3 != "") { version = $3; gsub(/[()]/, "", version) } }
                /^Version:/ { binary = $2 }
                END {
                    if (source == "") source = p
                    if (version == "") version = binary
                    print source, version
                }'
        done
    done
}

resolve() {
    out=$1
    shift
    sources_list=/etc/apt/sources.list.d/debian.sources
    sed -i 's/^Types: deb$/Types: deb deb-src/' "$sources_list"
    grep -q '^Types: deb deb-src$' "$sources_list" || fail "could not enable deb-src in $sources_list"
    apt-get update -qq
    mkdir -p "$out"
    work=$(mktemp -d)
    # Each listing to a file of its own, so one that fails stops the stage
    # rather than dropping its rows from a pipe.
    python3 -I "$here/copyleft.py" > "$work/rows" || fail "copyleft.py failed on this image"
    for admindir in "$@"; do
        python3 -I "$here/copyleft.py" --deb-only --admindir "$admindir" >> "$work/rows" \
            || fail "copyleft.py failed on $admindir"
    done
    [ -s "$work/rows" ] || fail "no copyleft package found; the listing failed"
    awk -F "$tab" -v OFS="$tab" '$1 == "deb" { print $4, $5 }' "$work/rows" > "$work/debian"
    executables=$(awk -F "$tab" '$1 == "deb" { print $2 }' "$work/rows" | while read -r package; do
        for entry in $HASKELL_EXECUTABLES; do
            [ "${entry%%=*}" = "$package" ] && echo "$package"
        done
    done | sort -u)
    if [ -n "$executables" ]; then
        # shellcheck disable=SC2086 # one word per executable
        static_sources $executables > "$work/static" || fail "static-sources failed"
        cat "$work/static" >> "$work/debian"
    fi
    sort -u "$work/debian" -o "$work/debian"
    : > "$out/SOURCES"
    missing=0
    while IFS="$tab" read -r source version; do
        if uris=$(apt-get source --print-uris --only-source "$source=$version" 2>&1 </dev/null) \
            && files=$(printf '%s\n' "$uris" | awk -v OFS="$tab" -v s="$source" -v v="$version" \
                "/^'/ { print s, v, \$2, \$3, \$4 }") \
            && [ -n "$files" ]; then
            printf '%s\n' "$files" >> "$out/SOURCES"
        else
            echo "source-bundle: no source for $source $version on the archive:" >&2
            printf '%s\n' "$uris" | sed 's/^/    /' >&2
            missing=$((missing + 1))
        fi
    done < "$work/debian"
    : > "$out/UPSTREAM"
    awk -F "$tab" -v OFS="$tab" '$1 == "python" && $4 == "bundle" { print $2, $3 }' "$work/rows" \
        | sort -u > "$work/bundle"
    while IFS="$tab" read -r name version; do
        pinned=$(awk -F "$tab" -v OFS="$tab" -v n="$name" -v v="$version" \
            '$1 == n && $2 == v { print $1, $2, $3, $4, "SHA256:" $5, $6 }' "$here/upstream-sources.tsv")
        if [ -z "$pinned" ]; then
            echo "source-bundle: no pinned source for $name $version in upstream-sources.tsv" >&2
            missing=$((missing + 1))
            continue
        fi
        printf '%s\n' "$pinned" | cut -f1-5 >> "$out/SOURCES"
        printf '%s\n' "$pinned" | cut -f3,6 >> "$out/UPSTREAM"
    done < "$work/bundle"
    rm -r "$work"
    [ "$missing" -eq 0 ] || fail "$missing source(s) could not be resolved"
    echo "source-bundle: $(cut -f1,2 "$out/SOURCES" | sort -u | wc -l) sources resolved," \
        "$(wc -l < "$out/UPSTREAM") of them pinned upstream files"
}

fetch() {
    out=$1
    mkdir -p "$out/debian" "$out/upstream"
    debian=$(awk -F "$tab" -v OFS="$tab" 'NR == FNR { upstream[$1] = 1; next }
        !($3 in upstream) { print $1, $2 }' "$out/UPSTREAM" "$out/SOURCES" | sort -u)
    printf '%s\n' "$debian" | while IFS="$tab" read -r source version; do
        (cd "$out/debian" && apt-get source -qq --download-only --only-source "$source=$version" </dev/null)
    done
    while IFS="$tab" read -r file url; do
        python3 -I -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
            "$url" "$out/upstream/$file" || fail "could not download $url"
    done < "$out/UPSTREAM"
    while IFS="$tab" read -r source version file size hash; do
        path="$out/debian/$file"
        [ -f "$out/upstream/$file" ] && path="$out/upstream/$file"
        if [ ! -f "$path" ] || [ "$(stat -c %s "$path")" != "$size" ]; then
            fail "$file of $source $version is missing or the wrong size"
        fi
        case $hash in
            SHA256:*) echo "${hash#SHA256:}  $path" | sha256sum -c --quiet - ;;
            *) fail "$file has no SHA256 in the index: $hash" ;;
        esac
    done < "$out/SOURCES"
    cat > "$out/README" <<'EOF'
The corresponding source of the copyleft packages installed in the deadwax
container images, at the exact versions installed. SOURCES lists every file
here as <source> <version> <file> <size> <hash>.

debian/    the Debian source packages (.dsc, original tarballs and Debian
           changes) of every GPL, LGPL or AGPL Debian package in the images,
           and of the Haskell libraries statically linked into pandoc. Unpack
           one with `dpkg-source -x debian/<source>_<version>.dsc`.
upstream/  the source of copyleft code compiled into a Python wheel: the
           sherpa-onnx tag its wheel was built from, and the espeak-ng and
           piper-phonemize archives that tag's cmake/ pins. UPSTREAM names
           where each file came from.

The other copyleft Python packages in the images are pure Python and ship
their source in the image itself; deadwax's own source is its git repository.
See NOTICE, "External tools".
EOF
}

case ${1:-} in
    resolve) shift; resolve "$@" ;;
    fetch) shift; fetch "$@" ;;
    static-sources) shift; static_sources "$@" ;;
    *) echo "usage: source-bundle.sh resolve OUT [ADMINDIR...] | fetch OUT | static-sources PACKAGE..." >&2; exit 64 ;;
esac
