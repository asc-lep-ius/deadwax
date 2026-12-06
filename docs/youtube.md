# YouTube and your IP

With the [`download`](features/download.md) switch on, `acquire` downloads from
YouTube over your own internet connection. YouTube limits how much any one
address may ask of it, and a refused address is refused for everything else you
use it for too. So deadwax goes slowly, and **when YouTube refuses, deadwax
stops and waits for you**.

The phone service and `snapshot --from-youtube` read from YouTube too,
but only details: one video's title and length, or one playlist's list of
songs. The network rules below apply to them as well.

## No cookies by default {#anonymous}

The `acquire` service sends YouTube no cookies, whatever you configure. Neither
does any read of a video's or playlist's details. Only a run you start by hand
can use one: see [Cookies are optional](#cookies).

## The pace {#pacing}

`acquire` keeps to three limits, and you cannot change them:

- at least 4 seconds before every call to yt-dlp or spotDL;
- at least 24 seconds between the start of one song's download and the next,
  so at most about 150 songs an hour;
- a 5-minute rest after every 500 calls in a row.

Only one `acquire` talks to YouTube at a time for each library. A second run
is refused rather than doubling the pace.

So a big library takes time: 3,000 songs take about a day, and 10,000 about
three. `snapshot --commit` says how long an import will take before it starts.
That is the intended pace, not a fault. **Do not try to speed it up**: a faster
pace is what gets your address refused.

## When YouTube refuses {#pause}

When YouTube refuses a download, with a bot check or a request to sign in,
the `acquire` service **pauses**. From then on it starts nothing and sends
YouTube nothing until you resume it.

It also pauses when a run stops early for any other reason: a download tool is
missing, too many songs fail, or `selection.txt` or `banned.csv`
cannot be read. Fix the cause before you resume.

While paused:

- The log says once a minute that it is paused, and why.
- `deadwax doctor` says so too.
- Restarting the container, or the whole server, does not lift the pause: the
  service starts paused again.
- A run by hand with `--download` refuses. A run by hand that YouTube refuses
  just stops; it does not pause the service.
- A link shared from the phone is not read, and the phone says why.

The pause is kept in `data/home/cache/acquire/paused.json`, with the reason,
the time and the playlist commit it stopped at.

### Resuming is yours {#resume}

Only you lift the pause, once you judge that the refusal has passed:

```bash
docker compose run --rm sync deadwax acquire --resume
```

It says which reason it clears, and the service starts a run within a minute.

**Wait at least six hours.** A pause younger than that is refused unless you
add `--force`. A refusal usually takes longer than six hours to lift, and
asking again too early only makes it last longer. Use `--force` only when the
cause was on your side, such as a missing tool you have since fixed.

Every resume is recorded in `data/home/cache/acquire/resumes.jsonl`, and
`deadwax doctor` shows how many there were in the last seven days and how many
were forced.

**Never automate `--resume`.** Not in a cron job, a container's start command,
a supervisor or a script that retries. The pause exists so that a refusal stops
all traffic until a person has looked. Anything that lifts it automatically
turns one refusal into the repeated asking that gets an address blocked.

## Never through a VPN {#vpn}

Keep this traffic on your own connection:

- Never attach the `acquire` or `request` container to a VPN container's
  network.
- Never give the Tailscale container, or the server, an **exit node**. That
  includes VPN providers offered through Tailscale. `request` shares the
  Tailscale container's network, so its exit node would be the request
  server's too.

VPN addresses are shared by many people, and YouTube's limits are set per
address, so traffic from one is refused far sooner. The Tailscale container
clears its exit node on every start, and `deadwax doctor` fails when one is
set.

To check where the traffic leaves from, run these two. Both must print your own
internet address:

```bash
docker compose exec acquire python3 -c "import urllib.request; print(urllib.request.urlopen('https://ifconfig.me/ip').read().decode())"
docker compose exec request python3 -c "import urllib.request; print(urllib.request.urlopen('https://ifconfig.me/ip').read().decode())"
```

## Cookies are optional {#cookies}

A few uploads can only be downloaded while signed in. A run of
`deadwax acquire --download` that you start by hand can send the cookies of a
YouTube account you are signed in to. Nothing else needs them, and the
`acquire` service never sends them.

Whether to use them is your choice, and your responsibility. To use them:

1. Export the account's cookies from your browser as a Netscape-format cookie
   file.
2. Put it in your home, for example at `data/home/cookies/youtube.txt`, and
   make it readable only by you: `chmod 600 data/home/cookies/youtube.txt`.
3. Set `YOUTUBE_COOKIES_FILE=cookies/youtube.txt` in
   `data/home/secrets/.env`.

The file is read only once the variable names it. It is as good as a password:
the home's own repository ignores `cookies/`, and it belongs in no other.
Without it, a run by hand says it has no cookie file and goes on without one.

## Your responsibility

deadwax downloads what your own playlists name into your own private library.
What you download, and from where, is your choice and your responsibility.
