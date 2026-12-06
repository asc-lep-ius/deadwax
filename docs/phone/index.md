# Phone

Your player only sees the songs already in your library. The phone feature
adds the ones you do not have yet: tap the **Deadwax** shortcut on your home
screen, search for a song by name or share a YouTube link to it, and pick a
playlist. The song is added to that playlist and downloaded. Share a YouTube
playlist link instead, and it becomes a new playlist.

The phone talks to the `request` service, which runs
`deadwax request --serve`. Read [Security](../security.md) before you change
anything about how it is reached.

## What you need

- The `phone` [switch](../setup.md#switches) on in `deadwax.toml`, and `phone`
  in `COMPOSE_PROFILES` in `.env`. `deadwax init` ticks it in a new install.
- Tailscale on the phone, with **MagicDNS** and **HTTPS Certificates** on for
  your tailnet. The stack's Tailscale container puts the phone service at
  `https://deadwax.<your tailnet>.ts.net:8443/`. If another machine on your
  tailnet already had the name `deadwax`, it is
  `https://deadwax-1.<your tailnet>.ts.net:8443/`.
- [HTTP Shortcuts](https://http-shortcuts.rmy.ch/) on the phone. It is an
  Android app; for an iPhone, see [iPhone](../iphone.md).
- A MusicBrainz contact, which `init` asks for.
- Who the owner is, and a token. `init` asks for the owner's login, then a
  tagged phone's capability, and makes the token. [Who you are](#identity)
  says what to answer.

## Pair the phone {#pairing}

Start the service and make a pairing code:

```bash
docker compose up -d request
docker compose exec request deadwax request --pair
```

It shows a QR code. Scan it with the phone: HTTP Shortcuts opens and adds a
shortcut called **Deadwax**, with your server's address and token already in
it, so you type nothing on the phone. Put the shortcut on your home screen as a
widget.

A pairing code works once, and only for ten minutes. Making a new one cancels
the one before.

Below the QR code is the same address as text. Open it in the phone's browser
instead and it downloads the shortcut as a file: import that from HTTP
Shortcuts' **Import/Export** menu, then delete the downloaded file, because it
holds the token. To set the shortcut up by hand, see
[The phone's shortcut](shortcut.md#by-hand).

## Add a song {#search}

1. Tap the shortcut.
2. Type a letter or two of a playlist's name and pick the playlist.
3. Type a song's name. The search uses **MusicBrainz**, and forgives typos,
   words run together and half a title. It offers up to ten recordings, the
   studio version of a well-known song first.
4. Pick one. It is added to the playlist and saved as one commit, naming the
   song and who asked for it.

The shortcut then asks for another song for the same playlist. Leave the answer
blank to stop.

A song already in the playlist is not added twice. A song another playlist
already has is copied from there, so it is not downloaded a second time.

Deezer's search can be asked before MusicBrainz, and is even more forgiving. It
is the `deezer` switch, off unless you turn it on, because Deezer's developer
terms reserve its API to developers Deezer has approved. See
[Deezer search](../features/deezer.md).

## Share a link {#sharing}

- **A YouTube video.** Share it from the YouTube app to the shortcut, or paste
  its link where the shortcut asks for a song. deadwax reads that one video's
  title, channel and length, without cookies, and offers it as the only match.
  The shortcut asks which playlist, and adds it.
- **A YouTube playlist.** Share it, or paste its link where the shortcut asks
  for a playlist. The shortcut asks "Import *title* by *uploader* (*n*
  videos)?". Say yes, and deadwax makes a new playlist from it exactly as
  [`snapshot --from-youtube`](../playlists.md#youtube) would, then asks for
  songs to add to it. The playlist shows up in Navidrome shortly after. A
  playlist you imported before is kept as it is. One whose name another
  playlist already has is refused rather than overwritten.

Anything else you share, such as plain text, is searched for as a song name. A
YouTube mix, Liked videos and Watch Later are not playlists that can be
imported.

### While downloads are paused

When YouTube refuses a download, downloads pause until you lift the pause (see
[YouTube and your IP](../youtube.md#pause)). Until then, a link you paste or
share is not read: the phone tells you downloads are paused, why, and that
`deadwax acquire --resume` lifts the pause, and nothing is added or imported.
This keeps your home's address away from YouTube while it is refusing you.

A link deadwax read in the ten minutes before the pause still works, because
using it asks YouTube nothing. A download that is merely running does not hold
a link back.

## What happens next

A song you add is an ordinary song in the playlist from then on. With the
`download` feature on, `acquire` downloads songs from the phone before anything
else. Once Navidrome has scanned the new file, the song appears in the playlist
within a few minutes.

Added the wrong song? Once it has arrived, remove it from the playlist in your
player.

## Who you are {#identity}

The phone service answers its owner and nobody else on your tailnet. It
recognises you in one of two ways, each a setting in `secrets/.env` in your home
(`data/home/secrets/.env`). It will not start with neither.

**A phone signed in to Tailscale as you.** This is the usual case. The service
recognises your Tailscale login, `REQUEST_OWNER_LOGIN`. `init` suggests it
from the tailnet: press enter to keep it, and press enter again to skip the
capability. If the server's own Tailscale node is tagged, `init` cannot suggest
a login, so type it yourself: the one
`tailscale whois <the phone's tailnet address>` shows.

**A tagged phone.** `tailscale serve` sends no login for a tagged device, so the
service recognises it by an app capability instead, `REQUEST_OWNER_CAPABILITY`.
Grant the phone a capability in your tailnet policy file, and the `tailscale`
service passes it on with each request:

```json
"grants": [{
  "src": ["<the phone: its tag, or its tailnet address>"],
  "dst": ["<the server's tag>"],
  "app": {"example.com/cap/deadwax-request": [{"role": "owner"}]}
}]
```

The name is yours to choose, shaped like `example.com/cap/<name>`, and it must
be the same in the grant, in `REQUEST_OWNER_CAPABILITY` and in the
`AcceptAppCaps` list of `docker/serve.json`. Grant it to the phone alone: a tag
every device carries would let every one of them add songs.

For a tagged phone, in this order:

1. Add the grant to your tailnet policy file.
2. Run `init`, leave the login empty, and give the capability where it asks.
   If you pressed enter on a login `init` suggested, giving a capability drops
   it, since that login is the server's and not the phone's; a login already in
   `secrets/.env` is kept. An [answers file](../setup.md#answers) sets the
   capability too, with `REQUEST_OWNER_LOGIN = ""`.
3. Change `AcceptAppCaps` in `docker/serve.json` only if your name is not
   `example.com/cap/deadwax-request`, which the file already lists. That is
   then a local change to a tracked file.
4. If the service is already running, restart it so it reads the new setting:
   `docker compose restart request`.

A login you typed beside the capability does no harm: the server accepts the
login, then the capability.

Every request also carries the install's **token**, `REQUEST_TOKEN`. `init`
makes it, and pairing puts it on the phone. [Security](../security.md#token)
says how to replace it.

## Loopback only, by design {#loopback}

The phone service listens on `127.0.0.1` and nowhere else, and no setting
changes that. It knows who is asking only from headers `tailscale serve` adds,
and `tailscale serve` strips any copies a device sent itself. On any other
address, any device could send those headers and claim to be you. In the
compose stack the service shares the Tailscale container's network, so its
`127.0.0.1` is where `tailscale serve` forwards port 8443, and no port is
published on the server. [Security](../security.md#loopback) says what else
follows from this.

## Turn it off {#off}

Do these in order. Once the switch is off, `deadwax request` refuses to run at
all, so the token has to be replaced first. Taking `phone` out of
`COMPOSE_PROFILES` alone does not stop a container that is already running.

1. Replace the token, so a shortcut paired before holds one nothing accepts:

    ```bash
    docker compose exec request deadwax request --new-token
    ```

2. Stop and remove the phone service:

    ```bash
    docker compose stop request && docker compose rm -f request
    ```

3. Set `phone = false` in `deadwax.toml` (`data/home/deadwax.toml`), and take
   `phone` out of `COMPOSE_PROFILES` in `.env`.

Nothing listens for the phone from then on, and `deadwax request` refuses to
start, naming the line to change.
