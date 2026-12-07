# Features

This page goes through every feature: what it does, what to know before you
use it, and how to set it up and change it. Each section ends with a link to
the feature's full page. The [quickstart](https://github.com/asc-lep-ius/deadwax#quickstart)
sets up the common ones in order.

Every `deadwax …` command on this page runs in the compose stack as
`docker compose run --rm sync deadwax …`, the way the quickstart writes them,
with two exceptions: `narrate`'s commands run in the books service, as
`docker compose exec narrate deadwax narrate …` (`narrate-cuda` with an NVIDIA
card), and `snapshot --authorize` runs on a computer with a browser.

## Turning features on and off {#switches}

Two settings decide what runs, and they have to agree:

- **`deadwax.toml`** in your home (`data/home`) has one switch per feature under
  `[features]`, `true` or `false`. `deadwax init` writes it from your answers,
  and running `init` again changes it. A command whose feature is off refuses
  to run and names the line to change.
- **`COMPOSE_PROFILES`** in `.env` lists which optional services
  `docker compose up -d` starts: `download`, `phone`, `radio`, and `books` or
  `books-cuda`.

In a new install `init` ticks `phone`, `download`, `lyrics` and `radio`;
`books`, `versions`, `spotify-api` and `deezer` start off. At its features
prompt, type the full list you want, separated by commas: what you type replaces
the ticked list. A switch is only permission: nothing runs until its service is
started or you run its command. A service whose switch is off waits and says so
in its log, rather than restarting over and over. The [setup
guide](../setup.md#switches) has every switch and its default.

## What it costs the server {#resources}

Measured on a fresh install following the quickstart, on a virtual machine
with 6 CPU threads and 6 GB of memory. The disk per song and radio's time come
from a library of 14,000 songs.
Memory is what each service holds while it waits, then its peak while it
works.

| Feature | Disk | Memory | CPU and time |
|---|---|---|---|
| Core: Navidrome, Tailscale, `sync` | 1.6 GB of images; a few MB per 100 playlists | about 130 MB once Navidrome holds songs, 80 MB of it Navidrome's with 14,000 | almost none; a Spotify import is looked up at one song a second |
| Download (`acquire`) | 300 MB of tools, then about 4.5 MB per song | about 60 MB; up to 350 MB per song | most of one core for a moment per song; at most about 150 songs an hour |
| Phone (`request`) | nothing | about 25 MB | almost none |
| Lyrics | a few KB per song, inside the file | none of its own | one song a second |
| Radio (`radio`) | under 1 MB | about 20 MB | about 15 seconds each morning |
| Books (`narrate`) | 7.5 GB more for the books image, 384 MB for the English voice and about 520 MB with German, about 29 MB per hour of narration | about 200 MB; 1.6 GB while a book is read | four CPU threads, or the graphics card, fully while a book is read |
| Version checks | about 15 MB of cache | none of its own | one fingerprint per file, read once |

A library of 1,000 songs is about 4.5 GB, and 14,000 songs about 60 GB. Every
feature together is about 10 GB before the music. On the virtual machine's CPU a
book was read about 9 times faster than it plays (85 minutes of stories in under 10 minutes); a GTX 1070 reads one 10 to
30 times faster.

## Playlists {#playlists}

**Always on.** This is the core of deadwax, and the other features build on it.

**On the server:** 1.6 GB of images for deadwax, Navidrome and Tailscale, and
about 130 MB of memory between them once Navidrome holds songs. The playlists
take a few MB per hundred. `deadwax resolve` looks songs up at one a second, so
1,000 Spotify songs take about 17 minutes the first time and seconds after
that.

**What it does.** Each playlist is saved as a file in `data/home/manifests/`,
listing its songs in order. `data/home` is a git repository of your own, and
every change is a commit, so nothing is ever lost and every change can be
undone. The `sync` service puts each playlist in Navidrome and saves the
changes you make in your player back to the file.

**Getting playlists in:**

- a public or unlisted YouTube playlist, by its link;
- your Spotify playlists, exported with [Exportify](https://exportify.app/);
- a YouTube playlist link shared from the phone, with the [phone](#phone)
  feature;
- a playlist you create in Tempus or another player. It starts out empty unless
  your library already has the songs you add to it.

**Good to know:**

- A YouTube video title such as `Kessel Unit - Night Shift (Official Video)` is
  split into the artist and the title. A title that does not split is kept
  whole, with the channel's name as the artist.
- Spotify's own playlists, such as its daily mixes, are not yours to export:
  copy their songs into a playlist of your own first.
- An import never overwrites a playlist that already exists under the same
  name.
- Delete a playlist in your player and deadwax moves its file to
  `manifests/archive/` rather than deleting it.
- To delete a song for good, add it to a playlist called **Delete**. It leaves
  every playlist, its file moves to an archive beside the library, and it is
  never downloaded again.
- Playlists named `radio-…` belong to [radio](#radio) and are never saved as
  playlists of your own.

**Change it.** `deadwax render` writes each playlist as an `.m3u8` file into
the library's `Playlists/` folder, for players that are not connected to
Navidrome. `deadwax sync --push-all` rebuilds every playlist in Navidrome from
the files.

Full pages: [Getting your playlists in](../playlists.md),
[Deleting a song](../sync/deleting.md).

## Download {#download}

**Switch `download`, service `acquire`.**

**On the server:** 300 MB for the download tools, installed on the first
start, then about 4.5 MB of disk per song. About 60 MB of memory while it
waits, and up to 350 MB and most of one CPU core for the moment each song is
processed. At most about 150 songs an
hour: 3,000 songs take about a day, 10,000 about three.

**What it does.** Downloads every song your playlists name that is not in your
library yet, one at a time. A Spotify song is matched to an upload on YouTube
Music by its title, artists and length; a YouTube song is downloaded from its
own video. Each song is tagged, gets cover art, genres and lyrics, and is added
to its playlist once Navidrome has scanned it.

**Good to know:**

- It downloads from your own internet connection, slowly on purpose, so that
  YouTube does not block your address. A large playlist takes days.
- When YouTube refuses, it **pauses** and waits for you instead of retrying.
  Nothing lifts the pause but you, with `deadwax acquire --resume`, and only
  after six hours unless you add `--force`.
- It sends YouTube no cookies, and it must not run behind a VPN: VPN addresses
  are the first YouTube blocks.
- The audio is kept exactly as YouTube serves it, never converted, so nothing
  is lost.
- A song with no good match is listed in `unmatched.csv` with the reason.

**Change it:**

- `selection.txt` in your home lists the playlists to download; without it,
  every playlist is downloaded.
- `overrides.csv` pins a song to a YouTube video you choose, for a song that
  matched the wrong upload or none.
- `genres.csv` corrects which broad style a genre belongs to.

Full pages: [Download](download.md), [YouTube and your IP](../youtube.md).

## Phone {#phone}

**Switch `phone`, service `request`.**

**On the server:** about 25 MB of memory and no disk to speak of.

**What it does.** A **Deadwax** shortcut on your Android phone, in the
[HTTP Shortcuts](https://http-shortcuts.rmy.ch/) app. Search for a song by name,
or share a YouTube video or playlist link to it, pick a playlist, and the song
is added and downloaded. A YouTube playlist link becomes a new playlist.

**Good to know:**

- It is reached only over your tailnet, and it answers only you: other
  people's devices on your tailnet are refused.
- Song search uses MusicBrainz, which forgives typos and half-remembered
  titles. Deezer's search can be asked first: see [Deezer search](#deezer).
- While downloads are paused, a shared link is not read, and the phone says
  why.
- A pairing QR code works once, for ten minutes.

**Set it up.** `docker compose exec request deadwax request --pair`, then scan
the QR code. A phone that is *tagged* in your Tailscale policy, rather than
signed in as you, needs one more setting: see [Who you
are](../phone/index.md#identity).

**Change it.** `deadwax request --new-token` makes a new token, which stops
every shortcut paired before it; pair again afterwards.

Full pages: [Phone](../phone/index.md), [The phone's shortcut](../phone/shortcut.md).

## Lyrics {#lyrics}

**Switch `lyrics`.** No service of its own: downloads and `deadwax lyrics` use it.

**On the server:** a few kilobytes per song, written into the song's file, and
one request to LRCLIB as each song lands.

**What it does.** Asks [LRCLIB](https://lrclib.net), a free lyrics service, for
each song's lyrics, timed where possible, and writes them into the file, where
Navidrome and Tempus show them.

**Good to know:**

- Each song downloaded gets its lyrics as it lands.
- Timed lyrics are matched to your file's own length, so they stay in time
  with your copy of the song.
- A song LRCLIB does not know is asked about again only when you run
  `deadwax lyrics` again.

Full page: [Lyrics](lyrics.md).

## Radio {#radio}

**Switch `radio`, service `radio`.**

**On the server:** about 20 MB of memory, under 1 MB of disk, and about 15
seconds of CPU each morning for a library of 14,000 songs.

**What it does.** Every morning it builds playlists from what you have been
listening to. It finds the few styles you have played most lately and fills one
playlist for each, named after the style, such as `radio-acid techno` or
`radio-doom metal`. The style you play most right now gets `radio-now-`, as in
`radio-now-techno`. It mixes songs you play with songs from your playlists that
sound alike, and adds
`radio-rediscover`, songs from your playlists you have not played lately. Type
`radio-` in your player to find them.

**Good to know:**

- It needs a few days of listening before it has enough to go on.
- Only plays on the account deadwax signs in to Navidrome with count.
- It only picks songs your playlists name and your library has.
- Radio playlists are private unless you [share them](radio.md#share), and
  they are never saved as playlists of your own: each morning's build replaces
  them.
- A song's style comes from its genres, which each song gets as it is
  downloaded.

**Change it.** `RADIO_HOUR` in `data/home/secrets/.env` sets the hour the radio
day starts (5 unless set), in the time zone `TZ` in `.env` names. To see what
it would build without building it, run `deadwax radio`.

Full page: [Radio](radio.md).

## Books {#books}

**Switch `books`, service `narrate` (or `narrate-cuda` with an NVIDIA card).**

**On the server:** the books image is 7.7 GB, about 7.5 GB more than the core
image, the same with or without an NVIDIA card. The first start downloads it,
which takes about ten minutes on a 100 Mbit/s line. It is published for x86
(amd64) only: on an ARM server the first start builds it instead, which takes
about ten minutes and needs about 20 GB free, and `docker builder prune -a` then
gives back about 12 GB. The English voice is
384 MB and the German one brings the two to about 520 MB, downloaded with the
first book that needs each. An hour of narration is about 29 MB. While a book is
read, narration uses 1.6 GB of memory and four CPU threads fully, or the
graphics card; it holds about 200 MB while it waits. Four threads of a recent
desktop CPU read a book about 9 times faster than it plays, and a GTX 1070 with
8 GB 10 to 30 times.

**What it does.** Copy a book into `data/books/inbox` and it is read aloud by a
voice that runs on your own machine, into an audiobook library Navidrome
serves beside your music. EPUB, PDF, MOBI, AZW3, DOCX, ODT, HTML, Markdown and
plain text are read; a scanned PDF is read with text recognition. An audiobook
you already have is moved into the library as it is.

**Good to know:**

- The first part is about five minutes long and is ready soon after the book
  lands, so you can start listening while the rest is read.
- English books are read with one voice, German books with another, and one
  voice reads the whole book.
- A book that cannot be read yet, for example because a converter is missing,
  is **held**, not thrown away. `docker compose exec narrate deadwax narrate
  --list` says why.
- It needs a Navidrome library named `Audiobooks` at `/audiobooks`, added in
  Navidrome's settings.

Full page: [Books](../books.md).

## Version checks {#versions}

**Switch `versions`.** Off in a new install. No service of its own.

**On the server:** about 15 MB of cache, and one fingerprint read per file, once.

**What it does.** Finds files in your library that are a live, acoustic or
session recording where your playlist names the studio one, and replaces them
with the right recording. It recognises the audio by its fingerprint first, and
asks YouTube only about what that cannot settle.

**Set it up.** Add `versions` at `init`'s features prompt. `init` then asks for
an AcoustID key, which [AcoustID](https://acoustid.org/new-application) gives
out free.

**Run it.** `deadwax acquire --check-versions --all` lists the wrong cuts in
`versions.csv`; `deadwax acquire --replace-versions --all` shows what it would
swap, and adding `--download` swaps them.

Full page: [Version checks](versions.md).

## Deezer search {#deezer}

**Switch `deezer`.** Off unless you turn it on.

**On the server:** nothing: one search on Deezer per phone search, and nothing
kept.

**What it does.** Asks Deezer's search first when you search for a song on the
phone. It is even more forgiving of a badly typed name than MusicBrainz alone.
deadwax keeps nothing Deezer returns.

**Good to know.** Deezer's developer terms reserve its API to developers Deezer
has approved. Read [those terms](https://developers.deezer.com/termsofuse)
before you turn it on.

**Set it up.** Once you have read and accept the terms, add `deezer` at
`init`'s features prompt.

Full page: [Deezer search](deezer.md).

## Spotify Web API {#spotify-api}

**Switch `spotify-api`.** Off in a new install, and most installs never need
it.

**On the server:** nothing beyond the core.

**What it does.** Reads your Spotify playlists straight from Spotify, with a
developer app you register yourself, instead of from an Exportify file. Both
ways give the same playlists. It is kept working but gets no new features.

**Set it up.** Register an app in Spotify's developer dashboard. Type `api`
where `init` asks for the Exportify zip: it switches the feature on and asks
for the app's client id and secret. Then run `deadwax snapshot --authorize` on
a computer with a browser, and paste the refresh token it prints into
`secrets/.env`. The full page has each step.

Full page: [Spotify Web API](spotify-api.md).
