# Lyrics

deadwax asks [LRCLIB](https://lrclib.net), a free, volunteer-run lyrics
service, for each song's lyrics and writes them into the song's file. Navidrome
and Tempus then show them while the song plays, timed line by line where LRCLIB
has timings.

The `lyrics` [switch](../setup.md#switches) is **on by default**. It needs no
key and no account, and it has no service of its own: downloads use it, and so
does the `deadwax lyrics` command.

## What you see

- **A song you download** gets its lyrics as it lands, before it shows up in
  its playlist. You do nothing: see [As each song lands](#landing).
- **Songs already in your library** get theirs when you run
  `deadwax lyrics --write`: see [Lyrics for the songs you have](#catch-up).

Timed lyrics are matched to the length of *your* file, so they stay in time
with your copy of the song, not with another cut of it.

## As each song lands {#landing}

The `acquire` service asks about each song it downloads right after tagging
it, so the song carries its lyrics the first time you play it. It asks LRCLIB
at most once a second, apart from its pace towards YouTube.

- A song LRCLIB does not know gets no lyrics. It is asked about again only when
  you run `deadwax lyrics`.
- If the lyrics step fails, the log says so in one line naming the file, and
  the song is still added to its playlist.
- If a `deadwax lyrics` run is stopped (Ctrl-Z) while it is LRCLIB's turn,
  the song waits for it about two minutes, then is added to its playlist
  without lyrics. The log says another lyrics run holds the turn and that the
  song is owed. Songs landing after it, while that run stays stopped, do not
  wait again. Once the run is resumed or ended, `deadwax lyrics --write`
  catches them up.
- A song that lands already carrying a lyric keeps it.
- `deadwax acquire --download`, run by hand, asks for no lyrics. Run
  `deadwax lyrics --write` afterwards.

## Lyrics for the songs you have {#catch-up}

```bash
docker compose run --rm sync deadwax lyrics --write
```

This asks LRCLIB about every song your playlists name that has no fresh
answer yet, then writes the lyrics into the files and asks Navidrome to scan,
so they show up in your player. It goes at one song a second: 1,000 songs take
about 17 minutes, a little more when LRCLIB has to search for a song.

Before it starts it says how many songs it will ask about and roughly how
long that takes. Reading the length of every file comes on top of that, which
can add a few minutes on a large library. At the end one line counts your
songs as timed, plain, instrumental, nothing, or not asked yet.

Other ways to run it:

```bash
docker compose run --rm sync deadwax lyrics              # ask only; write nothing
docker compose run --rm sync deadwax lyrics --limit 200  # at most 200 songs, and 200 files
```

Without `--write`, it only fills its own cache and tells you how many files
`--write` would write. It changes no file in your library and commits nothing.

**Good to know:**

- Asking can run while `acquire` is downloading. The two take turns, so
  LRCLIB still gets one request a second. Do not leave it stopped with Ctrl-Z:
  songs that land meanwhile get no lyrics until the next `--write`.
- Writing cannot. While `acquire` is in a download run (up to 50 songs, back
  to back while a backlog drains), `--write` writes nothing and says a download
  is running. What it asked is kept: run `--write` again once the downloads
  have finished, and it writes without asking again.
- A run that stops partway keeps what it has. Run it again later to go on.
  Never run it in a loop, or from a timer more often than once a day.
- Running `--write` twice in a row writes nothing the second time.

## Fix or remove a lyric {#change}

deadwax only ever touches lyrics it wrote itself. It tells them apart by a
second field it writes beside the lyric, `deadwax_lyrics`.

- **To fix a wrong lyric**, edit it in a tag editor. Once edited it is yours,
  and deadwax never changes it again.
- **To keep a lyric out of a file**, delete the `lyrics` field and keep
  `deadwax_lyrics`. deadwax then leaves the file without lyrics for good.
  Some tag editors drop fields they do not know: if `deadwax_lyrics` goes too,
  the next `--write` puts the lyric back.
- **A lyric you added yourself**, or one another tool wrote, is never
  overwritten.

The log names each file it leaves alone, as `left as the owner's` or
`left as removed`.

## When something goes wrong {#trouble}

**LRCLIB refuses** (it answers 429, 401 or 403). The run stops at once, and
deadwax asks LRCLIB nothing more until a set time: an hour after the first
refusal, doubling with each refusal in a row up to a day, or longer when
LRCLIB says so. A `deadwax lyrics` started before then says when it may ask
and exits with an error. With `--write` it still writes the lyrics it already
has.

**LRCLIB is down or not answering.** Each failed song is logged and nothing is
kept for it. After five failures in a row the run stops; while downloading,
the lyrics step rests for an hour instead, and says so once in the log.

Neither ever pauses downloads. Songs that land in the meantime are added
without lyrics, and nothing asks about them again on its own. Once LRCLIB
answers again, run `deadwax lyrics --write` to fill them in.

A refusal or a failure is never mistaken for "this song has no lyrics".

## Good to know

- **What LRCLIB learns.** Each request carries the song's title, first artist,
  album and length, and a `deadwax/<version>` User-Agent, and nothing about
  you. LRCLIB does learn which songs your address asks about, as MusicBrainz
  already does.
- **The cache stays private.** Answers are kept in `cache/lyrics.sqlite` in
  your home. It holds lyric text you have no licence to share, and it is never
  committed.
- **File types.** Lyrics are written into Opus, Ogg and FLAC files, which is
  everything deadwax downloads. Any other file (`.m4a`, `.mp3`, `.wav`,
  `.webm`) is left as it is, named in the log and counted.
- **Nothing else in the file changes.** A write touches the two lyrics fields
  only: every other tag, the cover art and the audio stay as they were.
- **Only songs a playlist names** are asked about. A file no playlist names is
  skipped and counted.
- **spotDL's own lyrics are off.** A song downloaded through spotDL gets no
  lyrics scraped from Genius, AZLyrics or Musixmatch, so LRCLIB's can go in.

## Turn it off {#off}

Set `lyrics = false` under `[features]` in `deadwax.toml`, or run
`deadwax init` again and leave `lyrics` out. `deadwax lyrics` then refuses,
naming the line to change. The `acquire` service reads the switch when it
starts, so restart it afterwards:

```bash
docker compose restart acquire
```

It then asks for no lyrics, and says so once when it starts.

## How it works {#how-it-works}

**What is asked.** LRCLIB is asked for the song's title, first artist and
album, taken from the playlist that names it (the first by file name where
several do), and the file's own length in whole seconds. A song with no title
or artist, or a file with no readable length or one longer than an hour, is
not asked.

**Matching.** When LRCLIB has no exact match, deadwax searches once by title
and artist. A result counts only when its title and artist are the song's,
ignoring case, and its length is within two seconds of your file's. Among
several, timed lyrics win over plain ones, and plain over an instrumental
mark. When nothing counts, the answer is kept as nothing, so another cut's
timing never reaches your file. Lyrics over 100 KB are kept as nothing too.

**What is kept, and for how long.** Each answer is timed, plain,
instrumental or nothing. Timed lyrics are kept for good. Plain, instrumental
and nothing are asked again after 30 days, so plain lyrics can become timed
ones. Any answer is asked again when the file's length moves more than two
seconds, because the file was replaced by another cut. A lyric is written only
once it was asked at the file's present length.

**What is written.** Two fields, in place: `lyrics`, holding the lyric (as
LRC lines when it is timed), and `deadwax_lyrics`, the SHA-256 of exactly that
text. Whose lyric a file holds is read from the file alone, never from the
cache, so losing the cache can never make deadwax overwrite your edit.

| The file holds | It is | What `--write` does |
|---|---|---|
| no lyric and no `deadwax_lyrics` | never written | writes the kept lyric |
| a `lyrics` whose hash equals `deadwax_lyrics` | deadwax's | replaces it only when it is plain and a timed lyric is now kept |
| a lyric with no `deadwax_lyrics`, or one whose hash differs | yours, or another tool's | nothing, ever |
| `deadwax_lyrics` and no lyric | removed by you | nothing, ever |

A blank `lyrics` counts as none. An `unsyncedlyrics` or `lyrics:<language>`
field with words in it counts as a lyric that is not deadwax's.

**Pacing.** Requests go one at a time, at least a second apart, and none is
retried. `deadwax lyrics` and `acquire` share one pace through
`cache/lyrics.pace`, so together they still send one request a second. A
refusal is kept in the lyrics cache, so a restarted `acquire` and a
`deadwax lyrics` run by hand both wait it out. A longer `Retry-After` from
LRCLIB is honoured up to 30 days. The next song LRCLIB answers clears the
wait.

**One writer at a time.** `--write` holds the library's YouTube lock, the one
every download holds, so a download never saves a file at the moment its
lyric is written. A `deadwax acquire --download` started meanwhile is refused,
and `acquire --watch` tries again at its next look.
