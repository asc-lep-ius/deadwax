# syntax=docker/dockerfile:1
#
# deadwax's image, in three targets built from this one file (and, at the end,
# the source of the copyleft packages they install):
#
#   base        the playlist core, sync, request and acquire
#   books       base plus narrate: the [narrate] extra and its converters
#   books-cuda  books, asking the NVIDIA runtime for the GPU
#
#   docker build --target base -t deadwax:latest .
#   docker build --target books -t deadwax:books .
#
# Every target runs as a non-root user and is meant to run with a read-only
# root filesystem (compose.yaml does both): the only writable places are the
# volumes and the tmpfs mounts for /tmp and HOME. Nothing under secrets/,
# cookies/ or manifests/ is ever copied in -- .dockerignore is an allowlist.

FROM ghcr.io/astral-sh/uv:0.12.13 AS uv
# The CLI only, at the sidecar's version: `request --pair` and `doctor` read the
# sidecar's daemon through its socket, mounted into the request container.
FROM tailscale/tailscale:v1.104.7 AS tailscale

# Named literally in both stages rather than through an ARG, which Dependabot
# cannot read, so the base image's updates reach the PR queue.
FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/deadwax
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY shortcuts ./shortcuts
RUN uv sync --frozen --no-dev --no-editable

FROM build AS build-books
RUN uv sync --frozen --no-dev --no-editable --extra narrate

FROM python:3.12-slim-bookworm AS base
# No target ships yt-dlp, yt-dlp-ejs, spotDL or deno (#159). The entrypoint
# installs them into the home's cache/tools/ at a service's first start, at the
# versions and hashes docker/tools.lock pins, then yt-dlp's latest release over
# its pin unless DEADWAX_UPDATE_YTDLP=0; uv stays in the image to do it. The release workflow adds the source, revision and
# version labels and copies this description to the published index (#136).
LABEL org.opencontainers.image.title="deadwax" \
      org.opencontainers.image.description="deadwax, a playlist archive and manifest layer: playlists kept as ordered lists of recording identities, rendered, synced and narrated. The optional acquire backend's tools are not in the image: when a profile needs them, the entrypoint installs yt-dlp, with deno and yt-dlp-ejs as yt-dlp needs for YouTube, and spotDL at first start, at the versions docker/tools.lock pins, then yt-dlp's latest release unless DEADWAX_UPDATE_YTDLP=0." \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
# fpcalc (libchromaprint-tools) fingerprints what acquire lands; qrencode draws
# the pairing link; git commits the manifests; ffmpeg remuxes, never re-encodes.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg git libchromaprint-tools qrencode \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscale
COPY --from=build /opt/deadwax /opt/deadwax
COPY docker/entrypoint.sh /usr/local/bin/deadwax-entrypoint
COPY docker/tools.lock /usr/local/share/deadwax/tools.lock
# The mount points are owned by the image's user, so a named volume created on
# them starts writable; compose's bind mounts are the host's own directories.
RUN groupadd --gid 10001 deadwax \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /home/deadwax \
        --shell /usr/sbin/nologin deadwax \
    && mkdir -p /data/home /data/music /data/books /home/deadwax \
    && chown 10001:10001 /data/home /data/music /data/books /home/deadwax
# The home's cache/tools/bin is on PATH first, so `docker compose exec` finds
# what the entrypoint installed there too.
ENV DEADWAX_HOME=/data/home \
    DEADWAX_LIBRARY_ROOT=/data/music/library \
    DEADWAX_ARCHIVE_ROOT=/data/music/library-archive \
    DEADWAX_UPDATE_YTDLP=1 \
    DEADWAX_TOOLS_LOCK=/usr/local/share/deadwax/tools.lock \
    HOME=/home/deadwax \
    PATH=/data/home/cache/tools/bin:/opt/deadwax/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1
WORKDIR /data/home
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/deadwax-entrypoint"]
CMD ["deadwax", "--help"]

FROM base AS books
USER root
# narrate's converters, each invoked as a process; a missing one holds a book.
# QT_QPA_PLATFORM lets Calibre's ebook-convert run with no display.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        calibre ocrmypdf pandoc tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build-books /opt/deadwax /opt/deadwax
ENV DEADWAX_AUDIOBOOK_ROOT=/data/books/audiobooks \
    DEADWAX_AUDIOBOOK_INBOX=/data/books/inbox \
    DEADWAX_AUDIOBOOK_SOURCES=/data/books/sources \
    QT_QPA_PLATFORM=offscreen
USER 10001:10001

# The corresponding source of every copyleft package base and books install
# (#154): the Debian source packages at the exact versions in the image, fetched
# from the archive the image was installed from, in the same build so the
# versions cannot drift, with those of the Haskell libraries linked into pandoc;
# and the pinned upstream source of the copyleft code compiled into a wheel
# (docker/upstream-sources.tsv). books-cuda installs nothing books does not. A
# published image is accompanied by the `sources` image, from the same place;
# CI builds only `source-index`, which resolves every file and downloads none,
# and docker/check-sources.sh holds each image's copyleft packages against it.
#
#   docker build --target sources -t deadwax:sources .
FROM books AS source-resolve
# A build stage, never run: apt-get source needs root, and nothing ships it.
# hadolint ignore=DL3002
USER root
COPY docker/copyleft.py docker/source-bundle.sh docker/upstream-sources.tsv /opt/source-bundle/
COPY --from=base /var/lib/dpkg /opt/source-bundle/base-dpkg
RUN sh /opt/source-bundle/source-bundle.sh resolve /sources /opt/source-bundle/base-dpkg

FROM source-resolve AS source-fetch
RUN sh /opt/source-bundle/source-bundle.sh fetch /sources

FROM scratch AS source-index
COPY --from=source-resolve /sources/SOURCES /SOURCES

FROM scratch AS sources
COPY --from=source-fetch /sources /

# The CUDA 12 runtime the pinned sherpa-onnx build loads is the nvidia-* wheels
# of the [narrate] extra, which narrate/cuda.py preloads; a CUDA base image
# would put a second, unpinned copy of the same libraries on the loader's path
# (cuDNN past 9.1 fails on Pascal). What the host adds is the driver, through
# the NVIDIA Container Toolkit, which these two variables ask for.
FROM books AS books-cuda
ENV NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility
