#!/usr/bin/env bash
# Refuse an image that carries yt-dlp, yt-dlp-ejs, spotDL or deno (#159, #136).
#
#   .github/scripts/check-image-tools.sh deadwax:release-check [image...]
#
# No published image bakes them in: the entrypoint installs them at a service's
# first start. This lists each image's filesystem, as the private CI's image job
# does, and names every tool and the image it was found in. It runs nothing
# inside the image, so it checks a foreign-architecture image as well.

set -euo pipefail

[[ $# -ge 1 ]] || {
	echo "usage: $0 <image> [image...]" >&2
	exit 2
}

# A Python package directory or its dist-info, or an executable of that name.
readonly TOOLS='(^|/)(yt_dlp_ejs|yt_dlp|spotdl)(/|-[^/]*\.dist-info/)|(^|/)(yt-dlp|spotdl|deno)$'

# The docker command, which a test replaces with a fake read by sh.
read -ra docker <<<"${DEADWAX_DOCKER:-docker}"

listing=$(mktemp)
trap 'rm -f -- "$listing"' EXIT
failed=0
for image in "$@"; do
	container=$("${docker[@]}" create "$image" true)
	"${docker[@]}" export "$container" | tar -t >"$listing"
	"${docker[@]}" rm "$container" >/dev/null
	found=$(grep -E "$TOOLS" "$listing" |
		sed -E -e 's#^(.*/)?(yt_dlp_ejs|yt_dlp|spotdl)(/|-[^/]*\.dist-info/).*#\2#' -e 's#^(.*/)?([^/]+)$#\2#' |
		sed -e 's/^yt_dlp_ejs$/yt-dlp-ejs/' -e 's/^yt_dlp$/yt-dlp/' | sort -u || true)
	if [[ -n "$found" ]]; then
		for tool in $found; do
			echo "$image ships $tool; the entrypoint installs it at first start, so no image may carry it" >&2
		done
		failed=1
	else
		echo "$image carries none of yt-dlp, yt-dlp-ejs, spotDL or deno"
	fi
done
exit "$failed"
