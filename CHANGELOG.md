# Changelog

Every notable change to deadwax is recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

A release tag `vX.Y.Z` must name the version in `pyproject.toml`, and its
section below becomes the release notes.

## [Unreleased]

## [0.1.0] - Unreleased

The first public release.

### Added

- Playlist manifests: each playlist kept as an ordered list of recording
  identities, resolved to MusicBrainz Recording MBIDs, from which every
  rendered playlist and the library layout are rebuilt.
- `snapshot`, which imports your own playlists' metadata from an Exportify
  export or a public playlist link into a manifest.
- `render`, which writes portable `.m3u8` playlists from a manifest and the
  library alone.
- `sync`, which mirrors manifests to an OpenSubsonic server such as Navidrome
  and carries the edits you make in the player back into them.
- `request`, a loopback service your phone reaches over Tailscale, to add a
  song to a playlist from a MusicBrainz search.
- `narrate`, which turns a book you own into an audiobook in a separate
  library, with local text-to-speech.
- `lyrics`, behind the `lyrics` switch, on by default, which asks LRCLIB for
  each song's lyrics, keeps the answers on your own disk, and with `--write`
  puts them into your files for Navidrome and other players to show.
- Genres: `resolve --genres` reads the Genres column of your kept Exportify
  exports first, then asks MusicBrainz, one request a second, for the rest,
  and `library --write` tags your files with them.
- `radio`, behind the `radio` switch, on by default, which finds the few vibes
  of your recent listening from what you played and, with `--once` or
  `--watch`, builds a `radio-` playlist in Navidrome for each.
- `acquire`, an optional backend behind the `download` switch, which fetches
  your own playlists' rows into your own private library and stops and waits
  for you when a source refuses.
- Container images on GHCR for the core (`latest`), books (`-books`) and books
  with an NVIDIA GPU (`-books-cuda`). No image carries yt-dlp, spotDL or deno:
  the entrypoint installs them at first start when your profiles need them,
  with deno and yt-dlp-ejs because yt-dlp needs them for YouTube, at the
  versions `docker/tools.lock` pins, then yt-dlp's latest release over its pin
  unless `DEADWAX_UPDATE_YTDLP=0`.
