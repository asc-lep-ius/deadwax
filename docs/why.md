# Why deadwax

*The runout groove: where the matrix number is etched into the record itself,
not into a catalogue that can be lost.*

A playlist in a streaming app, or in a music server's database, is a list of
that service's own IDs. Move to another player, rebuild the server, or replace
a file with a better copy, and the list points at nothing. deadwax keeps your
playlist as something none of those changes touch: an ordered list of
**recordings**.

```
a Spotify song ──► ISRC ──► MusicBrainz recording   ← this is the playlist
a YouTube video ─► derived key ──┘                    (one namespace)
                                    │
                                    ├─► a file in your library   (replaceable)
                                    └─► .m3u8, Navidrome, a player not written yet
                                                                  (built from it)
```

## Two tiers of identity, one namespace

Most commercially released recordings have an ISRC, a code the music industry
gives each recording. A remix a producer put out on one YouTube channel and
nowhere else has none, and never will. Both belong in the same library, so
deadwax names a recording in one of two ways:

| Tier | Key | Where it comes from |
|---|---|---|
| 1 | the ISRC | the music industry |
| 2 | `DW` and 14 hex digits | the song's normalised title, artists and rounded length |

**The key is worked out, never stored.** deadwax computes it from the
playlist's row each time, so there is no stored copy to fall out of date, and a
filename can never disagree with the recording it names.

**The key comes from the recording, never from where it was found.** A YouTube
video's id changes when the video is uploaded again, and a key that changed
with it would break the playlist. The video id is kept beside the song as a
note of where it came from; it is never the song's identity.

Details only go so far. "Ash Cathedral" by Grave Lantern from one source and a
video titled "grave lantern - ash cathedrall" from another may well be the same
recording, yet their keys differ. That is a question for the audio: deadwax can
fingerprint the files it holds, and it *reports* what it finds rather than
acting on it. Nothing is deleted on a fingerprint's say-so.

## The playlist file is the source of truth

Each playlist is one JSON file, `manifests/<playlist>.json`, in a git
repository of your own. Its history is the playlist's history, for free. Four
commands write a playlist file, and each changes only its own part:

| Command | May change |
|---|---|
| `snapshot` | writes a whole new playlist, from Spotify or a YouTube playlist |
| `resolve` | the MusicBrainz recording IDs, and nothing else |
| `sync` | songs added, removed and reordered in your player, and the playlist's name |
| `request` | adds a song picked or shared on the phone, or a new playlist from a YouTube playlist link |

Everything else only reads.

## Everything else is built from it

An `.m3u8` playlist file is written fresh from the playlist and the library.
It is never edited by hand and never read back. Point it at Navidrome today,
and at a player that does not exist yet in ten years, and your playlists come
along unchanged. Navidrome's own playlists are sent by `sync` over the
OpenSubsonic API, and your edits come back the same way, never from a written
file.

A server's IDs never enter a playlist file. A server can renumber everything
it has handed out in a single upgrade, so an ID is a fact about one server on
one day, not about your playlist. deadwax finds its playlists on the server by
a `deadwax:<name>` marker in each playlist's comment, and matches each song
back to its recording.

## What deadwax is not

deadwax is not a player, a tagger or a music server: Navidrome serves the
library, and any OpenSubsonic app plays it. deadwax is the part none of them
have: the layer that remembers what a playlist was, in identities that outlive
every one of those tools. Downloading songs is an optional feature, the
`download` switch, and everything else works without it. A download that is
blocked or switched off never costs you a playlist.
