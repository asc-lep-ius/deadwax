# Version checks

A song can exist as several recordings: the studio take, and live, acoustic or
session cuts of it. Your playlist names one of them. `acquire` already refuses
an upload that says it is a live cut when your playlist names the studio one,
but a file can still turn out to be the wrong cut. The `versions`
[switch](../setup.md#switches) finds those files and replaces them with the
right recording.

For example: `doom-sundays` has Ironveil's "Black Static", and the file in your
library came from an upload called "Black Static (Live at Hellfest)". The check
lists that file, and the replace step downloads the studio recording in its
place.

## Turn it on

The switch is off in a new install.

1. Get an AcoustID key. [AcoustID](https://acoustid.org/new-application) gives
   one out free when you register an application.
2. Run `init` again and type `versions` with the other features you want at its
   features prompt. It asks for the key and saves it as `ACOUSTID_API_KEY` in
   `data/home/secrets/.env`.

    ```bash
    docker compose run --rm sync deadwax init
    ```

It also needs the [`download`](download.md) switch, which every `acquire` run
needs, and fpcalc, which is in the image.

## Find the wrong cuts

```bash
docker compose run --rm sync deadwax acquire --check-versions --all
```

This checks every file your playlists name and lists the wrong cuts in
`data/home/versions.csv`. It sends YouTube nothing. `--all` checks every
playlist, not just the ones in `selection.txt`.

It asks [AcoustID](https://acoustid.org) which recording each file's audio is.
A live cut is recognised as the live recording, never as the studio one. This
settles most files.

For the files AcoustID cannot settle, add `--download` to look up what each
upload called itself on YouTube:

```bash
docker compose run --rm sync deadwax acquire --check-versions --all --download --limit 250
```

That does send YouTube traffic, so it goes slowly: one lookup every 15 seconds,
at most `--limit` per run, and it stops at the first refusal. Run it again on
later nights until it has checked everything; a whole library takes a few
nights. Every answer is kept in `data/home/cache/versions.sqlite`, so nothing
is asked twice.

Some files are never checked: a song you pinned in `overrides.csv`, a song
downloaded from the video its playlist named, and a song whose own title or
album in the playlist names a live or session cut, since that is the cut it
asked for.

## Replace them

First see what would be replaced:

```bash
docker compose run --rm sync deadwax acquire --replace-versions --all
```

Then replace them:

```bash
docker compose run --rm sync deadwax acquire --replace-versions --all --download
```

The studio recording is downloaded fresh, never made from the old file, and
nothing is re-encoded. A new file of the same type is written over the old
file's path, so the song never leaves a playlist and Navidrome keeps its plays
and stars. A file with no acceptable replacement is left alone.

**To keep a file the check listed**, delete its row from `versions.csv` just
before you replace. Every check rewrites the file, so a row you deleted earlier
comes back.

With `--download`, everything on [YouTube and your IP](../youtube.md) applies:
the run refuses while downloads are paused, and is refused while the `acquire`
service is downloading, since only one run talks to YouTube at a time.

## Turn it off {#off}

Set `versions = false` under `[features]` in `deadwax.toml`. `acquire` then
refuses `--check-versions` and `--replace-versions`, and downloads go on as
before.
