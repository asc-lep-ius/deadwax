# deadwax

**A playlist that outlives the player.**

<!-- Demo: a short recording goes here. Until it exists, this is a placeholder. -->
> *Demo coming soon.*

deadwax keeps your playlists on your own server, as a list of songs rather
than a list of files. Import a playlist from YouTube or Spotify, and deadwax
downloads its songs into your own music library, puts the playlist in
[Navidrome](https://www.navidrome.org), and keeps it in step with the edits
you make in your player. Because a playlist is a list of recordings, it
survives files being moved, re-tagged or replaced.

From your phone you can add a song to any playlist by searching for it or by
sharing a YouTube link. deadwax can also build a daily radio from what you
listen to, fetch lyrics, and read books aloud into an audiobook library.

Everything runs on your own machine and is reached over your private
[Tailscale](https://tailscale.com) network. Nothing is published to the
internet.

## Quickstart

Stage 0 gets the server, the network and the phone ready. The five stages
after it each leave you with something that works on its own, so you can stop
after any of them and carry on later.

0. [Before you start](#0-before-you-start)
1. [Your playlists in Navidrome](#1-your-playlists-in-navidrome)
2. [Download the songs](#2-download-the-songs)
3. [Add songs from your phone](#3-add-songs-from-your-phone)
4. [Daily radio](#4-daily-radio)
5. [Books read aloud](#5-books-read-aloud)

### 0. Before you start

You need three things: a server, a Tailscale network, and an Android phone with
two apps.

**A server.** Any always-on Linux machine with room for your music: a home
server, a mini PC or an old laptop. deadwax is tested on Debian 13. Install
[Docker Engine](https://docs.docker.com/engine/install/) (it comes with Docker
Compose) and git. The server itself does not need Tailscale: deadwax runs its
own Tailscale container.

**A Tailscale network.** [Tailscale](https://tailscale.com) connects your phone
and your server privately, wherever you are, without opening anything to the
internet. It is free for personal use.

1. Sign up at [login.tailscale.com](https://login.tailscale.com/start) with a
   Google, Microsoft, GitHub or Apple account. That creates your network, which
   Tailscale calls a *tailnet*.
2. In the admin console, open the **DNS** page. Check that **MagicDNS** is on,
   and turn on **HTTPS Certificates**. Note your tailnet's name, shown on the
   same page: it looks like `tail1234ab.ts.net`.
3. Open **Settings → Keys** and choose **Generate auth key**. Leave every option
   as it is and copy the key. You need it in stage 1, and it is shown only once.

**An Android phone with two apps:**

- **Tailscale**, from [Google Play](https://play.google.com/store/apps/details?id=com.tailscale.ipn).
  Sign in with the same account as above.
- **Tempus**, the music player deadwax is built and tested with. Install the
  `app-tempus` APK from its [GitHub releases](https://github.com/eddyizm/tempus/releases),
  which has Android Auto and Chromecast; without those, the
  [F-Droid](https://f-droid.org/packages/com.eddyizm.degoogled.tempus) build
  works too.

Stage 3 adds one more app, HTTP Shortcuts.

Each stage starts with what it costs the server, measured on a virtual machine
with 6 CPU threads and 6 GB of memory;
[Every feature](https://asc-lep-ius.github.io/deadwax/features/) has the full
table.

### 1. Your playlists in Navidrome

> **Server:** 1.6 GB of disk for the images, which the first start downloads in
> about two minutes on a 100 Mbit/s line. About 130 MB of memory once Navidrome
> holds songs, almost no CPU. A Spotify import
> is looked up at one song a second: 1,000 songs take about 17 minutes.

**Get deadwax and fill in its settings.**

```bash
git clone https://github.com/asc-lep-ius/deadwax.git && cd deadwax
cp .env.example .env && chmod 600 .env
```

Open `.env` and set:

- `TS_AUTHKEY`: the auth key from stage 0.
- `PUID` and `PGID`: the numbers `id -u` and `id -g` print.
- `TZ`: your time zone, such as `Europe/Berlin`.

A new tailnet needs nothing more. If yours already has an access policy that
uses tags, see the [setup guide](https://asc-lep-ius.github.io/deadwax/setup/)
for which key to make.

**Make the folders and start the core.**

```bash
mkdir -p data/home data/music/library data/navidrome data/tailscale \
         data/books/audiobooks data/books/inbox data/books/sources
docker compose up -d tailscale navidrome sync
```

The first start downloads the deadwax image this release published, signed by
its release workflow, which takes a minute or two. The `sync` service runs `deadwax sync --watch`, which keeps your playlists and
Navidrome in step from now on.

The server now shows up in the Tailscale admin console's **Machines** page as
`deadwax`. Open its **⋯** menu and choose **Disable key expiry**, or Tailscale
signs it out after a few months.

**Create your Navidrome account.** Navidrome is the music server: it holds your
library and plays it to Tempus. On the phone, with Tailscale on, open
`https://deadwax.tail1234ab.ts.net/` in the browser, with your own tailnet's
name in place of `tail1234ab.ts.net`. Create the admin account Navidrome asks
for, and keep its password: deadwax and Tempus both sign in with it.

**Answer deadwax's questions.**

```bash
docker compose run --rm sync deadwax init
```

`init` asks a few questions and suggests an answer wherever it can:

- **Which features to run.** `phone`, `download`, `lyrics` and `radio` are
  ticked: press enter to keep them. To have books read aloud later as well,
  type `phone,download,lyrics,radio,books` instead, and press enter at the two
  audiobook folder questions that follow. A feature does nothing until its
  service is started, so ticking one for a later stage costs nothing.
- **Navidrome's address, user and password.** The address is
  `http://navidrome:4533`; the user and password are the account you just made.
- **A contact for MusicBrainz.** Your email address. MusicBrainz, the music
  database deadwax looks songs up in, asks every program for one.
- **Whether you have Spotify playlists to bring over.** Answer `n` for now:
  the next step imports them.

It ends by checking the setup and listing what is left.

**Bring in a playlist.** From YouTube, give the link of a public or unlisted
playlist:

```bash
docker compose run --rm sync deadwax snapshot --from-youtube "https://www.youtube.com/playlist?list=..." --commit
```

From Spotify, export your playlists with [Exportify](https://exportify.app/)
(sign in, then **Export All**). Copy the zip it saves into `data/home/exports/`
on the server, with `scp` if you exported on another computer, and import it:

```bash
mkdir -p data/home/exports
docker compose run --rm sync deadwax snapshot --from-csv exports/<the zip> --commit
docker compose run --rm sync deadwax resolve
```

`deadwax resolve` looks each Spotify song up on MusicBrainz, about one a second,
which is as fast as MusicBrainz allows. A YouTube playlist does not need it.

**Sign in to Tempus.** Open Tempus on the phone and tap **Open server editor**:

- **Server name:** `deadwax`, or anything you like.
- **User name** and **Password:** your Navidrome account.
- **Public URL:** `https://deadwax.tail1234ab.ts.net`, with your tailnet's name.
- Leave **Plaintext password** and the other options off.

Tap **Create**, then **Go to login**.

**What you have now:** each playlist is saved in `data/home`, and shortly after
it shows up under **Playlists** in Tempus. Its songs appear as they reach your
library, which is what stage 2 does. Edit a playlist in Tempus (add, remove,
reorder or rename songs) and deadwax saves the change.

### 2. Download the songs

> **Server:** about 4.5 MB of disk per song (1,000 songs is about 4.5 GB) and
> 300 MB for the download tools. About 60 MB of memory while it waits, up to
> 350 MB and most of one CPU core for the moment each song is processed. At
> most about 150 songs an hour: 3,000 songs take about a day. Lyrics add a few
> kilobytes per song.

```bash
docker compose up -d acquire
```

The `acquire` service runs `deadwax acquire --watch`. On its first start it
installs its download tools, which takes a minute. Then it downloads every song
your playlists name, one at a time and at a calm pace, so that YouTube does not
block your home's address. Each song is tagged and gets its cover art, and
appears in its playlist a few minutes after it lands. Follow along with
`docker compose logs -f acquire`.

Each song also gets its lyrics, from [LRCLIB](https://lrclib.net), a free lyrics
service. They are written into the file, so Tempus shows them while the song
plays, timed line by line where LRCLIB has timings. This is deadwax's `lyrics`
feature, on unless you untick it in `init`.

If YouTube refuses a download, `acquire` pauses and waits for you rather than
trying again and again. [YouTube and your
IP](https://asc-lep-ius.github.io/deadwax/youtube/) says what to do then. A
large playlist can take days to download; that is expected.

**What you have now:** your playlists fill up with tagged songs, cover art and
lyrics, and any playlist you import later is downloaded on its own.

### 3. Add songs from your phone

> **Server:** about 25 MB of memory, and nothing else.

Install **HTTP Shortcuts** on the phone, from
[Google Play](https://play.google.com/store/apps/details?id=ch.rmy.android.http_shortcuts)
or [F-Droid](https://f-droid.org/en/packages/ch.rmy.android.http_shortcuts/).
It runs the small script that talks to deadwax. Then start the phone service
and pair:

```bash
docker compose up -d request
docker compose exec request deadwax request --pair
```

The `request` service runs `deadwax request --serve`. `--pair` shows a QR code:
scan it with the phone within ten minutes, and HTTP Shortcuts opens and adds a
shortcut called **Deadwax**. Put it on your home screen.

Tap it to search for a song by name, or share a YouTube video or playlist link
to it from the YouTube app or a browser. Pick a playlist, and the song is added
and downloaded.

If your phone is *tagged* in Tailscale rather than signed in as you, read
[Phone](https://asc-lep-ius.github.io/deadwax/phone/) first.

**What you have now:** a song you hear about goes straight from your phone into
a playlist.

### 4. Daily radio

> **Server:** about 20 MB of memory, and about 15 seconds of CPU each morning.

Radio makes playlists from what you have been listening to: one for each of the
few styles you have played most lately, named after the style, such as
`radio-acid techno` or `radio-doom metal`, and `radio-rediscover` for songs in
your playlists you have not played lately that sound like what you play now.
Start it with:

```bash
docker compose up -d radio
```

The `radio` service runs `deadwax radio --watch` and rebuilds the radio
playlists every morning at 05:00 in your `TZ`. It needs a few days of listening
in Tempus before it has enough to go on; to see what it would build today, run
`docker compose run --rm sync deadwax radio`.

**What you have now:** fresh radio playlists every morning.

### 5. Books read aloud

> **Server:** the books image is 7.5 GB more disk, the same with or without an
> NVIDIA card, and the first start downloads it in about ten minutes on a
> 100 Mbit/s line. The books images are published for x86 (amd64) only: on an
> ARM server the first start builds the image instead, which takes about ten
> minutes and **needs about 20 GB free** while it runs. The English voice is
> 384 MB, about 520 MB with the German one. While a book is read it uses 1.6 GB of
> memory and four CPU threads fully, or the graphics card; 200 MB while it
> waits. On four threads of a recent desktop CPU a book is read about 9 times
> faster than it plays, on a GTX 1070 10 to 30 times. An hour of narration takes
> about 29 MB.

deadwax can read a book aloud (EPUB, PDF and most other ebook formats) with a
voice that runs on your own machine, into an audiobook library Navidrome serves
beside the music. This stage is by far the largest download, and is much
faster with an NVIDIA graphics card.

1. In Navidrome's settings, add a library named `Audiobooks` at the folder
   `/audiobooks`.
2. If you did not add `books` in stage 1, run
   `docker compose run --rm sync deadwax init` again. At the features prompt
   type every feature you want, such as `phone,download,lyrics,radio,books`:
   what you type replaces the ticked list. Press enter at every other question,
   the audiobook folders included: the books service already knows where they
   are.
3. Start it. On a machine with an NVIDIA card, use `narrate-cuda` instead of
   `narrate`:

    ```bash
    docker compose up -d narrate
    ```

4. Copy a book into `data/books/inbox`.

The `narrate` service runs `deadwax narrate --watch`. The first part of a book
is ready a few minutes after the file lands, and the rest follow while you
listen.

**What you have now:** everything.

### Keep it running

`COMPOSE_PROFILES` in `.env` lists the services a plain `docker compose up -d`
starts, after an update for example. It comes set to `phone,download,radio`.
Make it match the services you started: `download` for `acquire`, `phone` for
`request`, `radio`, and `books` or `books-cuda` for the books, separated by
commas. If you stopped after stage 1, empty it.

### When something is wrong

```bash
docker compose run --rm sync deadwax doctor
```

`deadwax doctor` checks every part of the setup and says what is wrong and how
to fix it. Run it after any stage.
[Troubleshooting](https://asc-lep-ius.github.io/deadwax/troubleshooting/)
covers the rest.

## Every feature in detail

[Features](https://asc-lep-ius.github.io/deadwax/features/) says what each
feature does, what to know before you use it, and how to set it up and change
it. The [documentation](https://asc-lep-ius.github.io/deadwax/) has everything
else.

## Your responsibility

deadwax is a tool for managing your own playlists and your own library. You
are responsible for what you fetch with it, for how you use it, and for
complying with the terms of every service you point it at and the law where
you live. The project's sources policy is in
[CONTRIBUTING](CONTRIBUTING.md#sources-policy).

## More

- [Documentation](https://asc-lep-ius.github.io/deadwax/)
- [Contributing](CONTRIBUTING.md)
- [Licence: GPL-3.0-or-later](LICENSE), and [NOTICE](NOTICE) for every
  third-party component deadwax runs or installs, and where each comes from
