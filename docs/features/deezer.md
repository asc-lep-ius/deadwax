# Deezer search

The `deezer` [switch](../setup.md#switches) makes the phone's song search ask
Deezer first. It is **off** unless you turn it on, and it is the one switch
that stays off when `deadwax.toml` leaves it out.

## Off: MusicBrainz alone

With the switch off, the phone's [song search](../phone/index.md#search) asks
MusicBrainz and nothing else. MusicBrainz already forgives typos, words run
together and half a title.

## On: Deezer first

With it on, a search on the phone asks Deezer's public search first. Deezer
forgives a badly typed name even better. deadwax takes the ISRCs, the
recordings' codes, of Deezer's first ten hits and asks MusicBrainz for those
recordings. The phone then offers them in Deezer's order. When Deezer finds
nothing MusicBrainz has, or is busy, the search asks MusicBrainz alone.

Each search asks Deezer at most once. **deadwax keeps nothing Deezer returns**:
nothing is cached, saved in a playlist or committed. The song added to your
playlist is the MusicBrainz recording, looked up again on its own.

It needs no key, no account and no setting in `secrets/.env`.

## Before you turn it on

Deezer's [developer terms](https://developers.deezer.com/termsofuse) reserve its
API to developers Deezer has approved (section I). That is why the switch is
off. Read the terms first: whether to turn it on is your decision.

## Turn it on

Either run `init` again and type `deezer` with the other features you want at
its features prompt, or set `deezer = true` under `[features]` in
`data/home/deadwax.toml` yourself. Then restart the phone service, which reads
the switch when it starts:

```bash
docker compose restart request
```

Its log then says that search asks Deezer first.

## Turn it off {#off}

Set `deezer = false`, or remove the line, and restart the phone service with
`docker compose restart request`. Search goes back to MusicBrainz alone, and
there is nothing to clean up, since nothing from Deezer was kept.
