# Navidrome parity

The cases in `test_parity_navidrome.py` run twice: against
`tests/fake_navidrome.py`, in every `pytest`, and against a real Navidrome
0.64.2 that `throwaway_navidrome.py` starts in Docker for the run and removes
after it, under `PARITY_CMD` in `.claude/gates.sh`. A fake that accepts what
the server refuses, or fills in a field the server leaves out, fails its side.

```bash
uv run --frozen pytest tests/parity -q -m 'not narrate_engines'   # both sides: PARITY_CMD
uv run --frozen pytest tests/parity -q                            # the fake side alone
```

The real side needs Docker and the image already on the box, pinned by
digest. It is never pulled by the suite: `docker pull` the image named in
`throwaway_navidrome.py` once, by hand.

## The server it talks to

A throwaway instance holding a small made-up library: three songs by an
artist who does not exist, 400 filler files so a full scan lasts long enough
to send a second scan into, and an empty audiobook library the cases write
parts into. Its accounts are the fake's, with the fake's made-up passwords.
Nothing in it came from the owner's server, and no fixture is recorded from it
(operator, 2026-12-03, #111's Decision).

It has **no route out**: its Docker network is `--internal`, and Last.fm,
Spotify, Deezer, ListenBrainz, the insights collector and the update check are
off as well (`ND_ENABLEEXTERNALSERVICES=false`, among the settings in
`ENVIRONMENT`). An internal network cannot publish a port, so the suite talks
to the container's address on that bridge, which only this host routes to.
The last case reads the container's log and fails on any line that reads as a
call out.

## What it pins

| Finding | Pinned |
|---|---|
| #111 | `getMusicFolders`: every library to an admin, by name and number; only the music library to a new account that is no admin |
| #111 | a targeted `startScan` finds a part in a folder whose parent is new as well |
| #111 | a targeted `startScan` of a folder nothing is in is accepted, and finds nothing |
| #111 | the refusals, code and words: an account that is no admin (50), with a target or without; a target with no colon (0); a library id that is not a number (0); a library id the server lacks (70) |
| #102, #103 | `getScanStatus`: `scanning` while a scan runs; `count` is every library's songs together; `lastScan` moves when a scan ends, not when it starts, and not on a refusal |
| #103 | a `startScan` sent during a scan is answered and not queued: no second scan runs after the first |
| #45 | a song nobody played carries neither `played` nor `playCount` (left out, not zero) |
| #45 | a submitted play moves both, in `search3` and in `getPlaylist`, for the account that played alone; "now playing" moves neither; a play submitted late counts and leaves `played` at the latest |
| #298 | `search3` scoped by `musicFolderId` lists that library's songs alone, page after page past the first, and none of the music library's; a library id the server lacks, or one the account was not given, is refused with 70 and the server's words |
| #34 | a playlist's `changed` moves on `createPlaylist` with its id (a save in Tempus) and on `updatePlaylist`, and not on a read |
| #282, #267 | `updatePlaylist` with `public=true` lists the playlist, under the `name` it sets, in another account's `getPlaylists` and opens it to their `getPlaylist`; `public=false` takes it out of both, `getPlaylist` refusing with 70; `getPlaylists` leaves `public` out when it is false (#36) |

## What it does not pin

| Finding | Unpinned |
|---|---|
| #33 | `search3` with an empty query and its paging, beyond listing a small library; `/api/song` paging and any page-size cap; the real-path shape; whether `getPlaylist` leaves out an entry whose file is missing |
| #34 | that a reorder through Navidrome's native API leaves `changed` where it is |
| #36 | a playlist's flags (`readonly`, `validUntil`, smart and file-synced ones, another account's), and what create, rename and delete do beyond what the cases above use |
| #36 | seen while building this suite and not yet held: 0.64.2's `getPlaylists` leaves out `comment` when it is empty, where the fake sends `""` |
| #267 | whether `createPlaylist` makes a new playlist public: the throwaway server keeps Navidrome's default, and the fake the owner's server's (`new_playlists_public`) |
| #111 | what a scan of an author's folder finds in the book folders under it (#116's clean-up rests on it); the fake finds a placed part only by a scan of its own folder or a whole one |
| — | the native API (`/auth/login`, `/api/playlist`, `/api/song`) beyond starting the server; every other double in `tests/` (Spotify, MusicBrainz, spotDL, yt-dlp and the rest stay recordings, see `.claude/gates.sh`) |
