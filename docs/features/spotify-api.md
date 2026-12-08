# Spotify Web API (advanced)

**Most installs do not need this page.** The usual way to bring your Spotify
playlists in is [Exportify](../playlists.md#exportify), which saves your
playlists to a file and needs no developer app and no passwords.

The `spotify-api` [switch](../setup.md#switches) reads the same playlists
straight from Spotify instead, with a developer app you register yourself. It
suits someone who would rather set that up once than export a file each time.
Both ways give the same playlists.

This way is **kept working, but gets no new features**, and neither does
anything else that reads from Spotify.

## What it does

```bash
docker compose run --rm sync deadwax snapshot
```

reads every playlist you own, plus your liked songs, and saves each as a
playlist in `data/home/manifests/`, with each song's title, artists, length and
ISRC. It reads only this list of songs, never any audio.

- To read only some playlists, name them by id, link or `spotify:` URI after
  `snapshot`. Then your liked songs are left out.
- To read every playlist but leave your liked songs out, add `--no-liked`.

Unlike the Exportify and YouTube imports, it does not commit what it saves, and
the `sync` service does not put these playlists in Navidrome on its own. After
each read:

1. Commit the new playlist files with git in `data/home`.
2. Run [`deadwax resolve`](../playlists.md#then-resolve) to look the songs up.
3. Run `deadwax sync --once <name>` once for each new playlist. From then on
   the `sync` service keeps it in step.

## Set it up

1. Make a Spotify developer app at
   [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard).
   Enter the redirect URI `http://127.0.0.1:8888/callback` exactly.
2. Run `docker compose run --rm sync deadwax init` again. Answer `y` when it
   asks whether you have Spotify playlists to bring over, then type `api` where
   it asks for the Exportify zip. That
   turns the switch on and asks for the app's client id and secret, which it
   saves in `data/home/secrets/.env` as `SPOTIFY_CLIENT_ID` and
   `SPOTIFY_CLIENT_SECRET`.
3. Give deadwax your consent once, in a browser. On a computer with a browser
   and deadwax installed, with the same client id and secret in its
   `secrets/.env` or its environment, run:

    ```bash
    deadwax snapshot --authorize
    ```

    It opens Spotify's consent page, waits for your answer on the redirect
    address, and prints a refresh token.
4. Paste the token into `data/home/secrets/.env` on the server as
   `SPOTIFY_REFRESH_TOKEN`. Nothing writes that line for you. The token is as
   good as a password, so clear it from that terminal afterwards.

To use a different redirect address, set `SPOTIFY_REDIRECT_URI`. It must match
the one in Spotify's dashboard character for character.

## Turn it off {#off}

Set `spotify-api = false` under `[features]` in `deadwax.toml`. `snapshot` then
refuses to read from Spotify directly, and says how to use Exportify instead;
the Exportify and YouTube imports work as before. If you do not want them
kept, remove the three `SPOTIFY_` lines from `secrets/.env`, and delete the app
in Spotify's dashboard.
