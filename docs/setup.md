# The recommended setup

The [quickstart](https://github.com/asc-lep-ius/deadwax#quickstart) walks the
common path. This page is the full reference behind it: every setting and
folder, and the cases the quickstart leaves out, such as a tailnet with an
access policy, replacing the Tailscale key, or answering `init` from a file.

## What the setup is made of

| Piece | What it does |
|---|---|
| A server | Any always-on Linux machine with Docker and room for your music. deadwax's services run on it for as long as it is up. |
| [Navidrome](https://www.navidrome.org) | The music server. It holds your library and plays it to your phone. deadwax puts your playlists in it and reads your edits back over its OpenSubsonic API. |
| [Tempus](https://github.com/eddyizm/tempus) | The Android player these pages describe. Any OpenSubsonic app works. A playlist you edit in it is saved by deadwax. |
| [Tailscale](https://tailscale.com) | A private network between your own devices. It is the only way in: nothing is opened to the internet, and it tells deadwax which device is asking. |
| [HTTP Shortcuts](https://http-shortcuts.rmy.ch/) | An Android app that runs a small script from the home screen or the share menu. It is the phone's side of [adding songs and playlists](phone/index.md). |

These pages assume an Android phone; [iPhone](iphone.md) covers the other.
deadwax also runs without Docker, anywhere Python and git do, but every command
here is written for the compose setup.

## The compose stack

`compose.yaml` runs everything: Navidrome, a Tailscale container that puts
Navidrome and the phone service on your tailnet, and one container for each
deadwax service. **No container opens a port on the server.** Your tailnet is
the only way in.

Once it runs, Navidrome is at `https://deadwax.<your tailnet>.ts.net/` and the
phone service at `https://deadwax.<your tailnet>.ts.net:8443/`.

### Before the first start

In the [Tailscale admin console](https://login.tailscale.com/admin):

1. On the **DNS** page, turn on **MagicDNS** and **HTTPS Certificates**.
2. Under **Settings → Keys**, choose **Generate auth key** and copy the key.

**Which key to make.** On a new tailnet, the key as Tailscale offers it is
right. If your tailnet has an access policy that uses tags, give the key a tag
the phone may reach: the server tag such a policy already uses, `tag:server`
say. An untagged key makes a node owned by you, and the policy may let nothing
reach it.

With a tagged key, `init` cannot suggest your login, so you type it:

- If your phone is signed in to Tailscale as a user, type the login that
  `tailscale whois <the phone's tailnet address>` shows.
- If your phone is tagged too, it has no login: see
  [Who you are](phone/index.md#identity).

### Fill in `.env`

```bash
cp .env.example .env && chmod 600 .env
```

| Setting | What to put |
|---|---|
| `TS_AUTHKEY` | The Tailscale auth key. |
| `PUID`, `PGID` | What `id -u` and `id -g` print. Every container, Navidrome too, runs as this user. |
| `TZ` | Your time zone, such as `Europe/Berlin`. Every container keeps its clock in it, and the radio is rebuilt at 05:00 in it. Left at `UTC`, that is 05:00 UTC. |
| `COMPOSE_PROFILES` | Which optional services run: see [The profiles](#the-profiles). It comes set to `phone,download,radio`. |
| `DEADWAX_HOME_PATH`, `MUSIC_PATH`, `BOOKS_PATH`, `NAVIDROME_DATA_PATH`, `TAILSCALE_STATE_PATH` | Where the folders are. Leave them as they are to keep everything under `data/`. |

`.env` holds only these. deadwax's own settings, such as the Navidrome login
and the phone's token, go in `secrets/.env` in the home, which `init` writes.

### The folders

Make every folder before the first start, the book folders too, even if you
never use books. If Docker has to make a folder, root owns it, and no container
can write to it.

```bash
mkdir -p data/home data/music/library data/navidrome data/tailscale \
         data/books/audiobooks data/books/inbox data/books/sources
```

| Folder | Holds |
|---|---|
| `data/home` | The deadwax home: your playlists as a git repository, the caches, and `secrets/.env`. |
| `data/music` | `library/`, the music Navidrome serves, and beside it the archive of songs you deleted. |
| `data/books` | The audiobook library, the inbox you copy books into, and the kept originals. |
| `data/navidrome` | Navidrome's database. |
| `data/tailscale` | The Tailscale container's identity, so a restart is the same device. |

The deadwax checkout ignores `data/`. If you put the folders somewhere else,
keep them out of any other git checkout: the home becomes a git repository of
its own.

### The profiles

| Profile | Starts |
|---|---|
| (always) | `tailscale`, `navidrome`, and `sync`, which runs `deadwax sync --watch` and keeps your playlists and Navidrome in step |
| `phone` | `request`, which runs `deadwax request --serve` for the phone: see [Phone](phone/index.md) |
| `download` | `acquire`, which runs `deadwax acquire --watch` and downloads your songs: see [Download](features/download.md) |
| `radio` | `radio`, which runs `deadwax radio --watch` and rebuilds the radio playlists once a day: see [Radio](features/radio.md) |
| `books` or `books-cuda` | `narrate`, which runs `deadwax narrate --watch`; `books-cuda` starts `narrate-cuda`, for an NVIDIA graphics card: see [Books](books.md) |

`COMPOSE_PROFILES` lists the profiles a plain `docker compose up -d` starts. It
has to agree with the [switches](#switches) in `deadwax.toml`. A container whose
switch is off does not crash and restart: it waits, and its log says which
switch to turn on or which profile to drop.

### First start

Start the core:

```bash
docker compose up -d tailscale navidrome sync
```

Open `https://deadwax.<your tailnet>.ts.net/` and create Navidrome's admin
account on the page it shows. Then run [`init`](#init).

Until `init` has written `secrets/.env`, every deadwax container waits and
logs the `init` command once a minute. `acquire` also waits until you have
imported a playlist.

If another device on your tailnet is already called `deadwax`, yours is called
`deadwax-1`, and its address is `https://deadwax-1.<your tailnet>.ts.net/`.

The images contain none of the tools that fetch audio. The first time
`acquire` or `request` starts, it installs them into `cache/tools/` in the
home, at the versions `docker/tools.lock` pins. That start takes a minute
longer and needs the network; later starts reuse them, and fetch the latest
yt-dlp, since YouTube changes often. [Download](features/download.md) has the
details, and [YouTube and your IP](youtube.md) says how deadwax treats YouTube:
read both before you start `acquire`.

### Replacing the auth key {#auth-key}

The Tailscale container keeps its identity in `data/tailscale/`, so once it
has started, a new key in `.env` alone changes nothing. To replace the key:

1. Remove the container:

    ```bash
    docker compose rm -sf tailscale
    ```

2. Delete the old node in the Tailscale admin console, or it keeps the name
   `deadwax`.
3. Empty `data/tailscale/`, or wherever `TAILSCALE_STATE_PATH` points. The
   container writes it as root, so this may need `sudo`.
4. Put the new key in `.env`.
5. Start everything again:

    ```bash
    docker compose up -d
    ```

## deadwax init {#init}

```bash
docker compose run --rm sync deadwax init
```

`init` asks a few questions and writes deadwax's settings for you. It suggests
an answer wherever it can; press enter to take it. It asks, in this order:

1. **Which features to run.** These are the [switches](#switches). Type the
   full list you want, separated by commas; what you type replaces the ticked
   list.
2. **Where the music library is.** In the compose setup, press enter to take
   `/data/music/library`.
3. **Navidrome's address, user and password.** The address is
   `http://navidrome:4533`. `init` logs in at once; if Navidrome refuses, it
   says so and asks again.
4. **A contact for MusicBrainz**, an email address or a web address.
   MusicBrainz asks every program that uses it for one.
5. **Whether you have Spotify playlists to bring over.** See
   [Getting your playlists in](playlists.md#exportify).
6. **With the phone on:** the Tailscale login your phone is signed in with,
   then, only for a tagged phone, its capability. It also makes the phone's
   token. See [Who you are](phone/index.md#identity).
7. **With books on:** the audiobook library and inbox folders. In the compose
   setup, press enter at both: the books service already knows where they are.
8. **With versions or the Spotify Web API on:** the keys they need. See
   [Version checks](features/versions.md) and
   [Spotify Web API](features/spotify-api.md).

Then it makes the home a git repository, writes `secrets/.env` (mode 600) and
`deadwax.toml`, and commits `deadwax.toml`. If you named a Spotify export, it
imports it. Last, it runs [`deadwax doctor`](troubleshooting.md) and lists what
is left to do. Passwords and tokens are never shown on screen.

**Running it again is safe.** Each question shows the current value, and enter
keeps it: only what you type changes, and the rest of `secrets/.env`, comments
included, stays as it was. A setting that is still empty stays empty on enter;
type `+` to take the suggestion instead.

**Stopping halfway.** Ctrl-D or Ctrl-C keeps what you have answered so far.
Run `init` again to finish.

**A home with other files in it.** `init` makes the home a git repository only
if it is empty, apart from `cache/`, `secrets/`, `exports/` and
`deadwax.toml`. A home that holds anything else and is not already a git
repository is refused before any question is asked.

### Answers from a file {#answers}

For scripted installs and CI, `init` can take every answer from a TOML file
and ask nothing. The file holds the Navidrome password, so keep it beside
`secrets/.env`, at `data/home/secrets/answers.toml`, mode 600; `init` warns
when other users can read it. Then run:

```bash
docker compose run --rm sync deadwax init --answers secrets/answers.toml
```

The file names each answer by its setting, plus two keys of its own:
`features`, the list of switches, and `spotify`, which is an Exportify zip's
path or its name in `exports/`, `false` for none, or `"api"` for the Spotify
Web API.

```toml
features = ["phone", "download", "lyrics", "radio"]
spotify = false
DEADWAX_LIBRARY_ROOT = "/data/music/library"
NAVIDROME_URL = "http://navidrome:4533"
NAVIDROME_USER = "admin"
NAVIDROME_PASSWORD = "..."
MUSICBRAINZ_CONTACT = "you@example.org"
```

An answer the file leaves out is kept from `secrets/.env`, or takes `init`'s
suggestion where it has one, such as a new phone token. Any other missing
answer, a refused one, or a key `init` does not ask fails the run. Each one is
named, and nothing is written.

**A tagged phone** has no login to give (see
[Who you are](phone/index.md#identity)). Give an empty login and the
capability your tailnet grants the phone:

```toml
REQUEST_OWNER_LOGIN = ""
REQUEST_OWNER_CAPABILITY = "example.com/cap/deadwax-request"
```

The empty login means "set nothing": a login `secrets/.env` already holds is
kept, and none is suggested. The capability is shaped like
`example.com/cap/<name>`, and must be the same name as in your tailnet grant and
in the `AcceptAppCaps` list of `docker/serve.json`. A file that gives the phone
neither still writes, and the `doctor` report at the end says what is missing.

**Books in the compose setup.** The books service sets its own audiobook
folders, so tick `books` and leave both folders empty, as pressing enter does
when `init` asks. With the rest of the answers above:

```toml
features = ["phone", "download", "lyrics", "radio", "books"]
DEADWAX_AUDIOBOOK_ROOT = ""
DEADWAX_AUDIOBOOK_INBOX = ""
```

The empty folders are for the compose setup only. Outside it, nothing sets
them for you, so give both folders: left empty, no book is narrated, and the
`doctor` report at the end names both as missing. As with the login, an empty
folder keeps one `secrets/.env` already holds. In the compose setup, a folder
under `/data/books` is refused: `init` runs in the `sync` container, which
cannot see those folders.

These three, the login and the two book folders, are the only settings that may
be an empty string. Leaving a book folder out of the file still fails the run.

## The switches {#switches}

`deadwax.toml` in the home says which optional features this install runs.
After `init` with the suggested answers, it holds these switches:

```toml
[features]
phone       = true    # add songs and playlists from the phone
download    = true    # download the songs your playlists name
spotify-api = false   # read Spotify playlists through the Spotify Web API
books       = false   # read books aloud into an audiobook library
versions    = false   # find and replace live and acoustic cuts
deezer      = false   # ask Deezer's search first on the phone
lyrics      = true    # each song's lyrics, from LRCLIB
radio       = true    # daily radio playlists from what you listen to
```

To change them, run `init` again, or edit the file. `init` commits the file;
your own edits are yours to commit.

**Good to know:**

- Your playlists themselves have no switch and are always on: importing,
  `resolve`, `render`, `library` and `sync`.
- A switch the file leaves out is on, except `deezer`, which is off unless the
  file turns it on.
- A command whose feature is off refuses before it does anything, and names
  the line to change.
- A switch deadwax does not know, or a value other than `true` or `false`,
  stops every command. A typo should never quietly leave a feature on or off.
- A switch only allows a feature. Nothing runs until you start its service or
  run its command.

Each switch has its own page, saying what it does, what it needs and how to
turn it off: [Phone](phone/index.md), [Download](features/download.md),
[Spotify Web API](features/spotify-api.md), [Books](books.md),
[Version checks](features/versions.md), [Deezer search](features/deezer.md),
[Lyrics](features/lyrics.md) and [Radio](features/radio.md).

## Next

[Bring your playlists in](playlists.md).
