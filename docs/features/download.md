# Download

The `download` [switch](../setup.md#switches) runs the `acquire` service. It
downloads the songs your playlists name into your own music library, one at a
time, and tags each one. Everything else in deadwax, from your playlists to the
sync with Navidrome, works the same with it off: you just have only the songs
your library already holds.

Read [YouTube and your IP](../youtube.md) before you turn it on. It says how
fast `acquire` goes, why it pauses, and what it never does.

## Turn it on

1. Check that `download = true` is under `[features]` in
   `data/home/deadwax.toml`. `deadwax init` ticks it in a new install.
2. Check that `download` is in `COMPOSE_PROFILES` in `.env`.
3. Start the service, and follow along in its log:

    ```bash
    docker compose up -d acquire
    docker compose logs -f acquire
    ```

The first start takes a minute longer: see [The first start](#first-start).

## What it does

The `acquire` service runs `deadwax acquire --watch`. It notices when a playlist
changes, whether you imported it, added a song from the phone or edited it in
your player, and downloads every song that is not in your library yet:

- A song from a Spotify import is matched to an upload on YouTube Music by its
  title, artists and length.
- A song from a YouTube playlist or link is downloaded from its own video.
- A song picked from a search on the phone is looked for on YouTube Music by
  its title, artists and length.

Songs you asked for from the phone go first.

Each song is finished before the next one starts. It gets its tags, its cover
art, its genres from MusicBrainz and, with the `lyrics` switch on, its
[lyrics](lyrics.md#landing). Then its playlist is updated and Navidrome is asked
to scan it, so it shows up in Tempus a few minutes after it lands.

**Nothing is re-encoded.** The audio YouTube serves is copied into the file as
it is, so no quality is lost.

A large import downloads on its own, run after run, at the pace
[YouTube and your IP](../youtube.md#pacing) describes: at most about 150 songs
an hour.

## When a song is missing or wrong

`acquire` refuses an upload rather than download the wrong song:

- one whose length is more than five seconds off the length your playlist
  gives;
- one that says it is a live, acoustic or session cut, when your playlist names
  the studio recording.

A song with no acceptable upload is listed in `data/home/unmatched.csv`, with
the reason. The service does not search for it again.

**Pick the upload yourself.** Find the right video on YouTube, and write its
id into the `youtube_id` column of that song's row in `unmatched.csv`. The next
run moves your choice into `overrides.csv` and downloads that video. To run one
now:

```bash
docker compose run --rm sync deadwax acquire --download
```

`overrides.csv` is a decision, so commit it in `data/home`. Your pick is used
for that recording in every playlist that has it, and in any library rebuilt
from your playlists later.

To search again for the songs an earlier run did not find, for example when
someone may have uploaded one since, add `--retry-unmatched` to a run by hand.

**Download only some playlists.** List them in `data/home/selection.txt`, one
name per line; `#` starts a comment. Without the file, every playlist is
downloaded. A playlist left out loses nothing: its songs are just not
downloaded until you add it. `selection.txt.example` shows the shape.

## Genres

Every song gets genres as it lands, and the `genre` tag shows them in Navidrome
and Tempus. [Radio](radio.md) picks its styles from them.

The tag holds at most four values: first the song's broad **family**, then the
genres chosen for it. The families are electronic, hip hop, rock, metal, punk,
pop, r&b, jazz, blues, country, folk, reggae, latin and classical. A genre that
is the family itself, such as "heavy metal" for metal, is written once. A song
whose genres belong to no family gets the genres alone.

### Keep your Exportify exports

Spotify's export files carry the genres Spotify gave each song's artists, and
deadwax uses those ahead of MusicBrainz's. Keep the files in
`data/home/exports/` and run:

```bash
docker compose run --rm sync deadwax resolve --genres
```

It reads every export in `exports/`, at any depth and inside zips, then asks
MusicBrainz about every song not answered yet, one request a second. On a
large library the first run takes hours. Spotify itself is never asked, so an
export you delete before this has read it is gone for good.
`--genre-exports <path>` reads the exports from somewhere else.

### Where the genres come from

For each song deadwax takes the first of these that has anything, and never
mixes them:

1. your Exportify exports;
2. MusicBrainz: the recording's genres with two votes or more, then its
   artists';
3. the genres of the same artist's other songs in your playlists;
4. the artist MusicBrainz finds by the song's first artist's name;
5. MusicBrainz's answers with fewer votes.

Steps 3 and 4 are how a song added from a YouTube link, which MusicBrainz has
no recording for, still gets the genres of the rest of that artist's music.
They cannot tell two artists of the same name apart, nor a YouTube channel from
an artist with the same name.

`deadwax resolve --genres` ends by saying how many songs each step answered,
how many got nothing, and which genres have no family, most songs first.

### Give a genre a family: `genres.csv`

A genre the run lists as having no family, or one filed under the wrong family,
is fixed in `data/home/genres.csv`:

```csv
genre,parent
warehouse techno,techno
drone doom,doom metal
```

- Line 1 must be the header `genre,parent`. Blank lines and lines starting with
  `#` are skipped.
- The parent can be a family, any genre deadwax knows, or another row's genre.
- A row replaces whatever parent deadwax gives that genre.
- Case, hyphens, spacing and a trailing " music" do not matter.

Commit the file: like `overrides.csv`, it is a decision. A change counts from
the next run. `genres.csv.example` shows the shape.

A file with a wrong header, a row that is not a genre and a parent, or rows
that are each other's parents stops `resolve --genres` and `library` before
they do anything, naming the lines. Songs that land meanwhile are tagged
without genres, and the log names each one.

### Write genres into the files you have

```bash
docker compose run --rm sync deadwax library --write
```

writes the chosen genres into every file in the library that has none, and
says how many came from each source. Without `--write` it only says what it
would do.

A file that already has a genre is left alone. When `library --write` says some
of the genre tags deadwax wrote would now change, for example after you edit
`genres.csv`, add `--refresh-genres`:

```bash
docker compose run --rm sync deadwax library --write --refresh-genres
```

It rewrites only tags deadwax wrote itself and nobody has changed since. A
genre set by another program, or one you changed by hand, is never touched, and
a file where it cannot tell whose the tag is is counted as "cannot tell" and
left alone.

Each rewrite is logged with its old and new values, and appended to
`data/home/cache/library/genre-refreshes.jsonl` before the file is saved, which
is how you put a mistaken one back. Only the tags change, never the audio. A
second refresh writes nothing, and the `acquire` service never refreshes on its
own.

## What it needs

| Need | Where |
|---|---|
| `DEADWAX_LIBRARY_ROOT` | the music library; the compose stack sets it |
| `NAVIDROME_URL`, `NAVIDROME_USER`, `NAVIDROME_PASSWORD` | `init` asks for them, so each song can be scanned as it lands |
| yt-dlp, spotDL and deno | installed by the container at its first start |
| ffmpeg and fpcalc | in the image |
| the `download` profile | in `COMPOSE_PROFILES` in `.env` |

### The first start {#first-start}

The images ship none of the tools that fetch audio. The first time `acquire`
starts, it installs yt-dlp (with yt-dlp-ejs), spotDL and deno into
`data/home/cache/tools/`, at the versions and hashes `docker/tools.lock` pins.
yt-dlp's documentation lists deno and yt-dlp-ejs as its requirements. This
needs the network and takes about a minute. Every later start reuses them, and
updates yt-dlp to its latest release, since YouTube changes often.

`docker compose logs acquire` names each version installed, or says once a
minute what could not be installed and why.

- To keep the pinned yt-dlp, set `DEADWAX_UPDATE_YTDLP=0` in `.env`.
- To install nothing, for an image you built with the tools in it, set
  `DEADWAX_INSTALL_TOOLS=0` under the service's `environment:` in
  `compose.yaml` or an override file.

`deadwax doctor` warns when yt-dlp is more than 30 days old.

### Outside a container

Install the tools yourself and put them on `PATH`. deno is the exception:
`spotdl --download-deno` puts it in `~/.config/spotdl/`, and deadwax finds it
there:

```bash
uv tool install "yt-dlp[default]"   # with yt-dlp-ejs, which yt-dlp lists as a requirement
uv tool install spotdl
spotdl --download-deno
```

## Run it by hand

Without `--download`, a run is a rehearsal: it says what it would download and
sends YouTube nothing.

```bash
docker compose run --rm sync deadwax acquire               # what would be downloaded
docker compose run --rm sync deadwax acquire --download    # download it
```

Only one run talks to YouTube at a time: a run by hand while the service is
downloading is refused rather than doubling the pace. While downloads are
[paused](../youtube.md#pause), a run by hand refuses too. `deadwax doctor` says
when downloads are paused, and why.

## Turn it off {#off}

1. Set `download = false` under `[features]` in `deadwax.toml`.
2. Remove `download` from `COMPOSE_PROFILES` in `.env`.
3. Stop and remove the container. Removing the profile does not stop one that
   is already running:

    ```bash
    docker compose stop acquire && docker compose rm -f acquire
    ```

Your playlists stay exactly as they are, and keep syncing with the songs your
library already has. `deadwax acquire` refuses until the switch is on again.

## How it works

- The service looks for playlist changes once a minute, and waits until the
  playlists have stayed still for half a minute, so five songs added from the
  phone in quick succession are one run. It also does one run when it starts.
- A run downloads at most 50 songs. While songs are still waiting, the next run
  starts at once. A run that leaves the backlog no smaller than the run before
  it ends the drain until the next playlist change: some songs never settle,
  such as one whose upload is gone, and would otherwise be asked about forever.
- A song with no MusicBrainz recording has its first artist looked up by name.
  Where several artists share the name, up to three of your songs by them are
  searched for to tell which one is meant; a name that stays unclear is not
  asked about again for 30 days. Nothing found by name ever goes into a
  playlist.
- When MusicBrainz fails five times in a row, the genre step rests for an hour
  and songs land without genres. Later landings catch up to 200 of them. After
  a restart, `resolve --genres` and then `library --write` catch up the rest;
  the log names each song.
- deadwax copies the genres it writes into a `deadwax_genres` field in the same
  file. That is how it tells its own genre tags from anyone else's.
