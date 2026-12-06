# Navidrome fixtures

**Synthesised, not recorded**, apart from the two files marked otherwise.
No Navidrome credentials existed on the machine when the sync was written, and
the sync must never create, change or delete a playlist on the live server
while it is being built, so nothing here came from an authenticated call.

Each synthesised file is shaped after:

- the OpenSubsonic spec for `getPlaylists`, `getPlaylist`, `createPlaylist`,
  `search3` and the `Child` song object, including the OpenSubsonic additions
  `isrc` (an array), `musicBrainzId`, `artists` and `displayAlbumArtist`;
- Navidrome 0.64's source for the field values it fills in: base62 IDs since
  0.64.0, the made-up `Artist/Album/NN - Title` path Subsonic reports unless a
  player has *Report Real Path* on, `readonly` on another account's or an
  auto-imported playlist, and the native API's `/auth/login` reply and
  `/api/song` listing (a JSON array of media files with library-relative
  paths).

A synthesised file carries a top-level `_synthesised` key saying so. The parser
ignores keys it does not know, which is also what it must do with a real reply.

Recorded, unauthenticated, from Navidrome 0.64.0 (1072e9f7) on the owner's server on
2026-10-06, and carrying a `_recorded` key:

- `getOpenSubsonicExtensions.json` — the server advertises `formPost`, which is
  why every call is a POST with the credentials in the body.
- `error_missing_parameter.json` — the error envelope, as the server really
  sends it.

Replace the synthesised ones with recordings of the read-only calls
(`getPlaylists`, `getPlaylist`, `search3`, `getSong`) once credentials exist,
trimmed the way `tests/fixtures/spotify/` is.

What the fake answers beyond these files -- scans, libraries, plays, a
playlist's `changed` -- is held to a throwaway Navidrome 0.64.2 by the parity
cases in `tests/parity/`, which say by finding what they pin and what they do
not. Nothing there is recorded into this directory: the cases run against the
server each time `PARITY_CMD` does.
