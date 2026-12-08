# Radio

Every morning, radio builds a few playlists from what you have been listening
to lately. Type `radio-` in your player to find them.

The `radio` [switch](../setup.md#switches) is **on by default**, and the
`radio` service runs it. The [quickstart](https://github.com/asc-lep-ius/deadwax#4-daily-radio)
starts it with:

```bash
docker compose up -d radio
```

## What you get

Up to five playlists, rebuilt each morning:

- **`radio-now-<style>`**, such as `radio-now-techno`: the style you have
  played most in the last day.
- **`radio-<style>`**, such as `radio-acid techno` or `radio-doom metal`: up to
  three more styles you have played most over the last month, recent weeks
  counting most.
- **`radio-rediscover`**: songs from your playlists you have not played
  lately that sound like what you play now.

Each holds up to 50 songs. A style playlist mixes songs you have played in that
style, unplayed songs by the same artists, and unplayed songs by other artists
that sound alike. No artist gets more than four songs in one playlist, and no
song is in two radio playlists at once.

**Good to know:**

- **It only picks songs you already have**: songs one of your playlists names
  and your library holds. It never fetches a song, and never picks one you
  deleted through the Delete playlist.
- **It changes from day to day** because your plays move and because a song
  one of the last three days' radio gave is left out, unless there are too few
  others. There is no random choice: the same plays give the same playlists.
- **Songs you played in the last day are left out**, so you hear something
  else.
- **A playlist needs at least 20 songs.** A style without enough songs gets no
  playlist, so some mornings you have fewer than five.
- **Radio playlists are private** unless you [share them](#share), even where
  Navidrome makes new playlists public, so a guest never sees your listening.
- **Edits are overwritten.** Each morning's build replaces the songs. To keep a
  song, add it to one of your own playlists.

## What it needs

- **A few days of listening.** Radio reads the plays `sync --watch` records as
  you listen in Tempus or any player signed in to Navidrome. Only plays on the
  account deadwax signs in with count, and only plays of songs your playlists
  name.
- **Genres.** A song's style comes from its genres. Each song gets them as it
  downloads. For songs that did not come through `acquire`, or any it could
  not find genres for, fetch them once:

  ```bash
  docker compose run --rm sync deadwax resolve --genres
  ```

  It goes at one request a second, so on a large library the first run takes
  hours. Run it while `acquire` is not downloading.

- **Navidrome's address, user and password**, which `deadwax init` already
  set. The playlists are made under that account.

## See what it would build

```bash
docker compose run --rm sync deadwax radio
```

This prints the playlists it would build today and changes nothing. For each
one it shows the style, how many plays and listening sessions it is built
from, when you last played it and the genres most of its plays carry, then
each song with its artists and title and which of the three kinds of song it
is. A last line says how many plays the month held, how many fit no style, and
how many songs have no genre at all, so a thin result explains itself.

What it prints is your listening history. It goes to your terminal and
nowhere else.

When there is nothing to build, it says why and exits without an error:

- no plays have been recorded yet, or the record is empty: listen for a few
  days;
- there are no genres yet: run `deadwax resolve --genres`;
- your listening fits no style clearly enough to name one.

## Build it now {#once}

```bash
docker compose run --rm sync deadwax radio --once
```

This prints what the dry run prints, then builds the playlists in Navidrome,
saying for each whether it was created or refilled and how many songs it
holds. Build again on the same day with nothing played since and you get the
same playlists.

## Every morning {#watch}

The `radio` service runs `deadwax radio --watch`. It builds the playlists when
it starts, unless today's are already built, and then again each morning at
05:00, or the hour you [set](#change-it). Its first log line names the hour
and the time zone it builds in, and each day it says whether the day was
built and when the next build is due.

If a build fails, for example because Navidrome is down, the watch tries again
every 30 minutes until the day is built. A build that stopped partway counts
as not built, so you never get some of today's playlists beside some of
yesterday's.

The radio service starts with a plain `docker compose up -d` when `radio` is in
`COMPOSE_PROFILES` in `.env`, as it is unless you removed it.

## Change it

- **The hour.** Set `RADIO_HOUR` in `data/home/secrets/.env` to a whole hour
  from 0 to 23. It is 5 unless set. Then restart the service:

  ```bash
  docker compose restart radio
  ```

  A radio day starts at that hour, so with the default a build at 02:00 still
  belongs to the day before.

- **The time zone.** The hour is in the `TZ` set in `.env`, such as
  `Europe/Berlin`. Left at `UTC`, radio is rebuilt at 05:00 UTC. The hour
  follows daylight-saving changes on the clock.

## Share your radio {#share}

Set `RADIO_PUBLIC=yes` in `data/home/secrets/.env`. From the next build,
every radio playlist is public, so every account on your Navidrome can see and
play it, and each is named with your login after it, such as
`radio-rediscover (alice)`, so a guest tells yours from their own.

Set it back to `no`, or remove the line, and the next build makes them private
again with their plain names, even on a morning with nothing new to build. The
watch reads the setting before each build, so no restart is needed; to see it
at once, run `docker compose run --rm sync deadwax radio --once`.

Only `yes` and `no` are accepted: anything else, `true` or `Yes` included, is
refused, naming the value. The watch's log and `deadwax doctor` say which it
is.

## The sync leaves radio playlists alone {#the-sync}

A radio playlist is a view of your listening, not a playlist you made, so
`sync --watch` never saves one to `manifests/`, never commits it and never
renders it. It recognises one by the `deadwax-radio:` marker in its comment,
or by a name starting with `radio-`, in upper or lower case. A radio playlist
that goes missing or is deleted never worries the sync.

The cost: a playlist you name `radio-…` yourself is never saved as yours
either. Give it another name to have it saved. The sync's log names each
playlist it leaves out for its name, once.

## When something goes wrong {#trouble}

- **Nothing to build.** When there are no plays, no genres or no style to
  name, `--once` and the watch change no songs on the server: yesterday's radio
  playlists stay as they were, and the log says so. Only `RADIO_PUBLIC` is
  still applied to them, so a playlist you stopped sharing does not stay
  public. When some plays are of
  songs with no genre, it counts them and names `deadwax resolve --genres`.
- **A setting is wrong.** A missing `NAVIDROME_URL`, `NAVIDROME_USER` or
  `NAVIDROME_PASSWORD`, a `RADIO_HOUR` that is not a whole hour from 0 to
  23, or a `RADIO_PUBLIC` that is neither `yes` nor `no`, is refused before
  anything is asked, naming what is wrong. One saved while the watch runs
  fails that morning's build, which is tried again every 30 minutes until the
  value is fixed.
- **Two playlists with one slot's marker.** A copy of a radio playlist, such as
  one carried over by a restore, is left untouched, public or not; the log
  names it and says whether it is public. Delete it in Navidrome.
- **"A build is running".** Only one build runs at a time. A second
  `--once` says so, changes nothing and exits with an error.
- **A leftover `radio-` playlist.** A build that stopped between creating a
  playlist and marking it as radio's leaves that playlist on the server. The
  next build names it and says to delete it in Navidrome if you do not want
  it; radio never deletes a playlist without its marker.
- **A file it cannot read.** A record of plays or a `banned.csv` that cannot
  be read is refused, naming the file, and left as it is: a ban that cannot be
  read is no ban, so nothing is built past it.

`--once` exits 0 when the build finished or there was nothing to build, and 1
when a setting is wrong, another build is running or Navidrome failed.

## Turn it off {#off}

Set `radio = false` under `[features]` in `deadwax.toml`, or run
`deadwax init` again and leave `radio` out. `deadwax radio` then refuses,
naming the line to change. Remove `radio` from `COMPOSE_PROFILES` in `.env`, then
stop and remove the container:

```bash
docker compose stop radio && docker compose rm -f radio
```

A radio service left running with the switch off waits and logs which switch
to turn on or which profile to drop, rather than restarting over and over.

## How it works {#how-it-works}

Everything is counted back from your newest play, never from the clock, so
the same plays give the same playlists whatever hour you run it. The clock only
says which radio day it is.

**Styles.** Radio looks at the 30 days of plays up to your newest one, leaving
out songs you banned and songs no playlist names. It cuts them into sessions
wherever two plays are more than 15 minutes apart. Every genre a song has
counts, from your Spotify exports and from MusicBrainz; a genre few of your
songs carry says more than one most of them carry. Sessions that sound alike
are grouped into one style, named after the genre on most of its plays. A
style is named only when it has at least 10 plays and that genre is on at
least 30% of them; anything else is *mixed* and gets no playlist.

**Which styles get a playlist.** A style's strength counts every play, each
worth half as much for every week before your newest play. The *now*
playlist goes to the style with the most plays in the last 24 hours (a tie to
the one played most recently, then the stronger). The three `radio-<style>`
playlists go to the three strongest other styles. A slot nothing fills stays
empty, and its old playlist is deleted.

**The songs of a style playlist.** A song can be picked when a playlist names
it, your library has it, you have not banned it and you did not play it in
the last 24 hours. Up to 50 are taken from three kinds, in this order:

| Kind | Up to | Which songs | Best first |
|---|---|---|---|
| familiar | 15 | songs played in the style's sessions | the most played, recent plays counting more |
| same artists | 10 | songs not played in the last 90 days, by an artist on a song played in the style | the closest in sound |
| other artists | 25 | songs not played in the last 90 days, by none of those artists, and close enough in sound | the closest in sound |

"Close in sound" means how alike a song's genres are to the style's, from 0
to 1; a song with no genre scores 0, and other artists need at least 0.2. Two
artist names that differ only in case, spacing or accents are one artist. At
most two familiar songs, and two unplayed songs, share a first artist. A kind
that falls short passes its places to other artists, then same artists, then
familiar. The songs play in turn from the three kinds, and a song that would
follow one by the same artist is moved later.

**Rediscover.** Every named style takes a turn, the strongest first, even
those without a playlist of their own: each gives its closest-sounding song
not played in the last 90 days that no other radio playlist took, scoring at least 0.2. The
turns go round until 50 songs are picked or no style has one left, with at
most two songs per first artist.

**Rotation.** A song any radio playlist got in the last three radio days is
left out. Only when everything else falls short do those songs come back, the
oldest day's first.

**What it keeps.** `cache/radio/state.json` holds each radio playlist's
Navidrome ID and, for today and the three days before, which songs each
playlist got (as identity keys, never titles or artists) and whether the build
finished. Deleting it costs one day's rotation and nothing else. Each radio
playlist's comment ends in a marker, `deadwax-radio:<slot>`, which is how the
next build finds it even if you rename it. A build holds `cache/radio/.lock`
while it runs. Nothing is written to `manifests/`, nothing is committed, no
`.m3u8` is rendered and the record of plays is left as it was. A genre name
in a playlist's name has slashes and control characters taken out and is cut
to 60 characters.
