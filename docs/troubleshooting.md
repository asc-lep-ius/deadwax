# Troubleshooting

## Start with `deadwax doctor`

```bash
docker compose run --rm sync deadwax doctor
```

`doctor` checks everything the core and each feature you turned on need. It
prints one line per check, each `ok`, `warn`, `fail` or `skipped`, and every
line that is not `ok` says how to fix it. A feature that is off is not
checked; the `switches` line says which are on.

`doctor` changes nothing, so you can run it as often as you like. It never
shows a password or key, only whether it is `set` or `missing`.

**Run it in the other services too.** Some checks only work where the thing
they check runs, and are `skipped` elsewhere, naming where to run them:

```bash
docker compose exec request deadwax doctor    # the phone's checks
docker compose exec narrate deadwax doctor    # the books' checks, or narrate-cuda
```

Each service shows as `skipped` what it cannot see, and says where it is
checked instead:

- `request` and `narrate` cannot see your music, so `library root` is
  skipped there. The `sync` run above checks it.
- Only `narrate` (or `narrate-cuda`) can see your books, so everywhere else the
  books' folders, their tools and CUDA are skipped.
- Only `sync` and `request` can reach Tailscale. Everywhere else
  `tailscale serve` and `tailscale funnel` are skipped, naming `request`, and
  `tailscale exit node` is skipped, naming `sync`. That last check makes sure
  YouTube traffic never leaves through a VPN, so `sync` must run it.

## Common problems {#common}

- **A service only logs "run deadwax init".** It is waiting for your settings.
  Run `docker compose run --rm sync deadwax init`.
- **A service logs which switch to turn on, or which profile to remove.** Its
  service is in `COMPOSE_PROFILES` in `.env`, but its feature is off in
  `deadwax.toml`, or the other way round. Make the two agree: see
  [turning features on and off](features/index.md#switches).
- **Downloads have stopped.** YouTube refused a download and `acquire` has
  paused. `doctor` shows it as a `warn` with the reason. [When YouTube
  refuses](youtube.md#pause) says what to do.
- **A playlist edited in the player does not change.** `sync` must be running:
  check `docker compose logs sync`. A song it cannot recognise is named in that
  log and left out until it can be.
- **The phone answers 401.** The phone's token does not match the server's.
  Pair again with `docker compose exec request deadwax request --pair`. A used
  or expired pairing code also answers 401.
- **The phone answers 403.** The request did not come from the owner's phone,
  the phone has no capability grant, or the Tailscale container was started
  without passing it on. See [Who you are](phone/index.md#identity).
- **A book does not appear.** Run
  `docker compose exec narrate deadwax narrate --list`. A held book is listed
  with the reason; [When a book is held](books.md#held) says what to do. A
  file that is not a book is in `rejected/` in the inbox, with a note saying
  why.
- **The books service keeps stopping.** Read `docker compose logs narrate`.
  It stops when Navidrome has no library named `Audiobooks` (add one at
  `/audiobooks` in Navidrome's settings), or when its disk has less than 5 GB
  free.

## What each `fail` means

### The core

| Check | `fail` means | Fix |
|---|---|---|
| `data repo` | the home is not a git repository, is inside another one, or is on a branch deadwax will not save to | run `deadwax init` on a new home, or point the home at your data repository; the line names the branch to set |
| `secrets/.env` | the file is missing, cannot be read by the user deadwax runs as, or can be read by others | run `deadwax init`, or `chmod 600` and `chown` the file as the line says |
| `variables` | a setting the core needs is missing from `secrets/.env`: the library, Navidrome's address, user or password, or the MusicBrainz contact | set the ones it names; `secrets/.env.example` lists each |
| `MUSICBRAINZ_CONTACT` | the contact is not an email address or a web address | set it to one |
| `git`, `ffmpeg` | the tool is not installed | install it; the images include both |
| `Navidrome` | Navidrome refused the login, or did not answer | check the address, user and password, and that Navidrome is running |
| `library root` | the library is not set, does not exist, or cannot be written by this user | create it, or point `DEADWAX_LIBRARY_ROOT` at it, and give this user write access |
| `archive root` | the folder for deleted songs is inside the library, so Navidrome would go on playing every deleted song | set `DEADWAX_ARCHIVE_ROOT` to a folder beside the library |

`data repo remote` is only ever a `warn`: your home's git repository has a
remote, and it holds your listening history. Keep that remote private; see
[Security](security.md#data-repo).

### The phone

Run these in the `request` service, as above.

| Check | `fail` means | Fix |
|---|---|---|
| `variables` | neither `REQUEST_OWNER_LOGIN` nor `REQUEST_OWNER_CAPABILITY` is set, or `REQUEST_TOKEN` is not | see [Who you are](phone/index.md#identity); `deadwax request --new-token` makes a token |
| `request --serve` | the token is missing or malformed, the capability name is malformed, the server refused this install's token, or it did not answer | the line names which; after `--new-token`, restart the service so it reads the new token |
| `tailscale serve` | nothing passes the phone's requests on to the phone service, so the phone cannot reach it | the Tailscale container does this from `docker/serve.json`; check its logs |
| `tailscale funnel` | Funnel is on for the phone service's port, which puts it on the open internet | turn it off: see [Never put it behind Funnel](security.md#funnel) |
| `tailscale exit node` | the server sends its traffic through an exit node, or has one chosen | run `tailscale set --exit-node=`: deadwax must reach YouTube from your own address, never through a VPN |
| `yt-dlp` | yt-dlp is not installed, so the phone's YouTube links cannot be read | the `request` service installs it at start once `init` is done; until then it is `skipped`, and its log says why an install failed |

`skipped` on the `request --serve` line means nothing answers here: you are not
in the `request` service.

### Downloads

With the `download` switch on, `doctor` checks `yt-dlp`, `deno` and `spotdl`.
No image includes them: the `acquire` service installs all three when it
starts, once `init` is done and you have a playlist, and the `request` service
installs `yt-dlp` and `deno`.

- **`skipped`**: no service has tried to install it yet. The line names the
  service that will.
- **`fail`**: a start tried and could not install it. The line names the
  service, when it tried and why; `docker compose logs acquire` has the rest.
  The next start that installs it clears the `fail`. If every tool fails
  naming `cache/tools`, the services cannot write to that folder in your home.
- **`warn` on `yt-dlp`**: it is more than 30 days old. YouTube changes often,
  and an old yt-dlp is the first thing to suspect when downloads fail.
- **`warn` on `acquire pause`**: downloads are paused, and the line says why.
  See [When YouTube refuses](youtube.md#pause).
- **`warn` on `acquire resumes`**: you resumed more than once in the last seven
  days, or with `--force`. A pause that keeps coming back is a refusal that has
  not lifted: wait longer before the next `--resume`.

Without Docker, `deno` also counts as installed when `spotdl --download-deno`
put it in `~/.config/spotdl/` or `~/.spotdl/`.

### Books

Run these in the `narrate` service, as above. Run in `sync`, they warn about
tools only the books image has, which you can ignore there. Nothing here is a
`fail`: a book that needs a missing tool is held until the tool is there.

- **`warn` on pandoc, Calibre, OCRmyPDF or a Tesseract language**: books in
  the formats that need it are held. The books image includes them all.
- **`warn` on `CUDA`**: books are read on the CPU, which is slower but works.
  That is expected in the `narrate` service. In `narrate-cuda` it means the
  NVIDIA libraries did not load: check the driver with `nvidia-smi`.

## How `doctor` works

`doctor` asks no outside service anything: not YouTube, MusicBrainz, Deezer or
Spotify. It makes one request to Navidrome and, in the `request` service, at
most two to the phone service on the same machine. It exits with 1 when any
line is a `fail`, and `--json` prints the same results for scripts.
