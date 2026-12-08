#!/bin/sh
# Fails when a copyleft package in an image has no source (#154).
#
#   check-sources.sh ROWS INDEX
#
# ROWS is what docker/copyleft.py printed inside the image; INDEX is the SOURCES
# file of the bundle the Dockerfile's source-index or sources target builds.
# A Debian package passes when its source package, at the version it was built
# from, has an entry in INDEX; a Python distribution passes when copyleft.py
# found its source in the image itself, or, for a wheel embedding copyleft code
# (`bundle`), when INDEX has its name and version. Every other row fails, by name.
set -eu

if [ $# -ne 2 ]; then
    echo "usage: check-sources.sh ROWS INDEX" >&2
    exit 64
fi
rows=$1
index=$2
for file in "$rows" "$index"; do
    if [ ! -s "$file" ]; then
        echo "check-sources: $file is empty or missing; nothing was checked" >&2
        exit 1
    fi
done

awk -F '\t' '
    NR == FNR { have[$1 "\t" $2] = 1; next }
    $1 == "deb" {
        checked++
        if (!(($4 "\t" $5) in have)) {
            print "no source in the bundle for " $2 " " $3 " (source package " $4 " " $5 ")"
            bad++
        }
        next
    }
    $1 == "python" {
        checked++
        if ($4 == "image") next
        if ($4 == "bundle") {
            if (!(($2 "\t" $3) in have)) {
                print "no source in the bundle for Python " $2 " " $3 " (docker/upstream-sources.tsv)"
                bad++
            }
            next
        }
        print "no source for Python " $2 " " $3 ": it carries compiled code"
        bad++
        next
    }
    { print "unreadable row: " $0; bad++ }
    END {
        if (bad) { print bad " of " checked " copyleft package(s) without source"; exit 1 }
        print checked " copyleft packages, each with its source"
    }
' "$index" "$rows"
