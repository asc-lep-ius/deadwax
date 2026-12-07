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
  and carries the edits you make in the player back into them. It never takes
  a narrated book's part for a song: it leaves audiobook playlists alone, and
  names the part when one blocks a music playlist.
- `request`, a loopback service your phone reaches over Tailscale, to add a
  song to a playlist from a MusicBrainz search or a pasted YouTube link, to
  import a pasted YouTube playlist, and to share a book into the narrate inbox.
  It answers only your phone, signed in to Tailscale as you or tagged with a
  capability you name.
- `narrate`, which turns a book you own into an audiobook in a separate
  library, with local text-to-speech. A book reaches it shared from the phone,
  up to 2 GB unless `REQUEST_UPLOAD_MAX_BYTES` says otherwise, or copied into
  its inbox.
- `lyrics`, behind the `lyrics` switch, on by default, which asks LRCLIB for
  each song's lyrics, keeps the answers on your own disk, and with `--write`
  puts them into your files for Navidrome and other players to show.
- Genres: `resolve --genres` reads the Genres column of your kept Exportify
  exports first, then asks MusicBrainz, one request a second, for the rest,
  and `library --write` tags your files with them.
- `radio`, behind the `radio` switch, on by default, which finds the few vibes
  of your recent listening from what you played and, with `--once` or
  `--watch`, builds a `radio-` playlist in Navidrome for each. With
  `RADIO_PUBLIC=yes`, every account on the server can play them.
- `acquire`, an optional backend behind the `download` switch, which fetches
  your own playlists' rows into your own private library and stops and waits
  for you when a source refuses.
- Container images on GHCR for the core (`latest`), books (`-books`) and books
  with an NVIDIA GPU (`-books-cuda`). No image carries yt-dlp, spotDL or deno:
  the entrypoint installs them at first start when your profiles need them,
  with deno and yt-dlp-ejs because yt-dlp needs them for YouTube, at the
  versions `docker/tools.lock` pins, then yt-dlp's latest release over its pin
  unless `DEADWAX_UPDATE_YTDLP=0`. `compose.yaml` runs the images of its own
  version, signed by the release workflow, and builds one from the clone only
  where none is published for the machine.
