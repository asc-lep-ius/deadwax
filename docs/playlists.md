# Getting your playlists in

A playlist reaches deadwax in one of three ways: from Spotify, from a YouTube
playlist link, or as a new playlist you make in your player. Each one is saved
as a file in the home, `manifests/<playlist>.json`, and committed to the home's
git repository: one commit per import, so every playlist in one Spotify export
lands in the same commit. The `sync` service then puts the playlist in
Navidrome.

## Your Spotify playlists, through Exportify {#exportify}

[Exportify](https://exportify.app/) saves your own Spotify playlists as a
file: each song's title, artists, length and ISRC (the recording's industry
code). deadwax imports that file. You need no Spotify developer account and no
password, and the import itself sends nothing over the network.

1. Open Exportify, sign in with your Spotify account and choose **Export All**.
   It saves one zip holding every playlist you have.
2. Put the zip in the home's `exports/` folder. If you exported on another
   computer, copy it to the server with `scp` first.

    ```bash
    mkdir -p data/home/exports && cp <the zip> data/home/exports/
    ```

3. Import it:

    ```bash
    docker compose run --rm sync deadwax snapshot --from-csv exports/<the zip> --commit
    ```

If the zip is already in `data/home/exports/` when you run
[`deadwax init`](setup.md#init), answer yes when it asks about Spotify and give
the zip's name: `init` imports it for you.

Before it imports anything, `snapshot` prints a forecast: how many playlists
and songs there are, how many of the songs are already in your library, and
roughly how long the rest take to download.

**Good to know:**

- `--from-csv` takes the zip, a single `.csv` file, or a folder of them.
- A playlist that already exists under the same name is skipped, never
  overwritten.
- Spotify's own playlists, such as its daily mixes, are not yours to export.
  Copy their songs into a playlist of your own first.
- If you would rather read your playlists straight from Spotify with a
  developer app of your own, that is the `spotify-api`
  [switch](setup.md#switches): see [Spotify Web API](features/spotify-api.md).
  Both ways give the same playlists.

### Then: look the songs up {#then-resolve}

After a Spotify import, look each song up on MusicBrainz, the open music
database deadwax uses to identify recordings:

```bash
docker compose run --rm sync deadwax resolve
```

It finds each song by its ISRC and saves the MusicBrainz recording it belongs
to, in one more commit. MusicBrainz allows one request a second, so 1,000
songs take about 17 minutes the first time.

Every answer is kept in `cache/mb.sqlite`, so the next run asks only about new
songs. An ISRC MusicBrainz did not know is asked about again after 30 days, in
case it has been added since. A YouTube import has no ISRCs and does not need
`resolve` (see [Why deadwax](why.md#two-tiers-of-identity-one-namespace)).

## A YouTube playlist {#youtube}

A public or unlisted YouTube playlist becomes a new playlist with one command:

```bash
docker compose run --rm sync deadwax snapshot --from-youtube "https://www.youtube.com/playlist?list=PL..." --commit
```

From the phone, paste the link at the shortcut's playlist question, or share it
from the YouTube app to the shortcut, and confirm the import. See
[Phone](phone/index.md#sharing).

**What it reads.** The playlist's listing, once: each video's title, channel
and length. No audio, and no sign-in. The first YouTube import installs yt-dlp
into the home's `cache/tools/`, so it needs the network. A playlist that needs
signing in is refused whole, and nothing is written.

**How a video becomes a song.** A video title is split into an artist and a
title where it can be: `Kessel Unit - Night Shift (Official Video)` becomes
"Night Shift" by Kessel Unit. A title that does not split is kept whole, with
the channel's name as the artist, and the import's summary lists it. An honest
"unknown" is better than a wrong artist.

A video that was deleted or made private keeps its place in the playlist, with
whatever details survived.

## A new playlist made in your player {#tempus}

Create a playlist in Tempus, or in any other OpenSubsonic app signed in to your
Navidrome, and add songs from your library to it. Within a minute the `sync`
service adopts it as one of yours: it saves it as a new file, in a
commit such as `chore(manifests): adopt doom-sundays from navidrome`, and from
then on keeps it in step like any other.

**Not adopted:**

- A playlist something else fills: a smart playlist, a read-only one, or one a
  Navidrome plugin makes.
- A radio playlist, and any playlist whose name starts with `radio-`, in any
  case, even one you named yourself. Give it another name to have it adopted.
  The `sync` log names each playlist it leaves out for its name, once.

## What happens next

- **In Navidrome:** the `sync` service creates each new playlist with the songs
  your library already has, and fills it in as more arrive.
- **In your library:** with the [download](features/download.md) feature on,
  the `acquire` service downloads the songs your playlists name that are not in
  the library yet, at its own pace. When YouTube refuses, it stops and waits for
  you: see [YouTube and your IP](youtube.md).
- **In any other player:** `deadwax render` writes each playlist as an `.m3u8`
  file into the library's `Playlists/` folder, from the playlist and the library
  alone, for any player that opens one.

From then on, the edits you make in your player are saved to the playlist's
file: songs added, removed or moved, and the playlist renamed. A playlist you
delete in the app is moved to `manifests/archive/` once `sync` has found it
gone two rounds in a row.
