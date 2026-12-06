# Security

deadwax holds two things worth protecting: the phone service, which adds songs
to your playlists when asked, and a git repository of what you listen to. This
page says what keeps each one yours, and what not to change.

## The phone service stays on loopback {#loopback}

`deadwax request --serve` listens on `127.0.0.1` and nowhere else. There is no
setting to change that. It knows who is asking only from two headers,
`Tailscale-User-Login` and `Tailscale-App-Capabilities`, which it believes
because `tailscale serve`, the one way in, sets them and strips any copies a
device sent itself. On an address your tailnet or your network could reach
directly, any device could send those headers and claim to be you.

### Never put it behind Funnel {#funnel}

Tailscale Funnel puts a served port on the public internet, and Funnel traffic
carries no identity. Every request through it would be refused, so it gains
you nothing and exposes the service to everyone. `deadwax doctor` fails when
Funnel is on for the phone service's port, and names the port. Turn it off
with:

```bash
docker compose exec tailscale tailscale funnel --https=<port> off
```

### Never publish its port {#ports}

No service in `compose.yaml` publishes a port, and CI fails a compose file that
adds one. Do not add a `ports:` entry for the phone service, run it with
`docker run -p`, or put a reverse proxy in front of it. A proxy that passes the
Tailscale headers on unstripped hands your identity to anyone who reaches it.

## Only the owner is answered {#owner}

Every request must come from the owner, [set in
`secrets/.env`](phone/index.md#identity). Anyone else on your tailnet is
refused with 403. If you recognise a tagged phone by an app capability, grant
it to that phone alone, never to a tag every device carries.

## The token {#token}

Every request must also carry the install's token, `REQUEST_TOKEN`, as
`Authorization: Bearer <token>`, and the service will not start without one.
The token is a second wall, not a replacement for the first: your identity is
still checked first. It is there for the day the port is reached some other
way.

Replace it whenever a shortcut, an export of one or a pairing file may have
gone astray, then pair the phone again:

```bash
docker compose exec request deadwax request --new-token
docker compose restart request
docker compose exec request deadwax request --pair
```

`--new-token` writes the new token into `secrets/.env` and prints only where
it wrote it, never the token itself. The running service keeps the old token
until it restarts. The service's log says which check refused a request, but
never shows the token.

## Pairing {#pairing}

The pairing address, `/pair/…`, is the one the token does not open, since the
phone has no token yet. It still checks that you are the owner. A pairing code
works once, for ten minutes: the first request that uses it spends it, whether
it was answered or refused, and making a new code cancels the one before. Only
the code's hash is kept, and the log never shows the code.

If you saved the shortcut as a file rather than scanning the QR code, delete
that file once it is imported: it holds the token.

## Browsers are refused {#browsers}

`tailscale serve` vouches for anything that comes from your phone, including a
request that a web page open in the phone's browser sends behind your back. So
the service refuses any request that carries an `Origin` header, or a
`Sec-Fetch-Site` header other than `none`: only a browser sends those. It also
takes an add only as `application/json`, which a web page cannot send to
another site without asking first.

## Keep the data repository private {#data-repo}

Your home (`data/home`) is a git repository of your playlists, and its history
is your listening history: every playlist, every song you added and when, and
every edit you made in your player. deadwax never adds a remote and never
pushes. If you add a remote to back it up, keep it private. `deadwax doctor`
warns whenever the repository has a remote, to remind you.

`secrets/.env` holds your Navidrome password and the phone token. It is mode
600 and never committed, and `deadwax doctor` fails if anyone but you can read
it. An `init --answers` file holds the password too: keep it the same way.

## Only the owner adds books {#books}

To read a book's text, deadwax opens it with Calibre, pandoc or OCRmyPDF. These
are large programs, reading file formats with a long history of bugs in the
code that reads them.
So treat the inbox as yours alone: copy into it only books you trust, and give
nobody else write access to it.
