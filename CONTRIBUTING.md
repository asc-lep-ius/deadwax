# Contributing to deadwax

Thank you for looking. A few things about how the project is run will save you
time.

## Where development happens

deadwax is developed on a private tracker, and this repository is an export
of it. Pull requests on GitHub are welcome: each one is carried over by hand
with `git am`, reviewed there, and comes back in the next export with your
authorship intact. Expect that round trip to take a while.

References such as `(#NN)` in code, comments and commit messages point at
issues on that private tracker, not at this repository's issues.

## Running the gates

Every commit leaves these passing, and a pull request is checked against the
same commands:

```bash
uv sync --frozen
uv lock --check --offline
uv run --frozen ruff check . && uv run --frozen ruff format --check .
uv run --frozen pyright
uv run --frozen pytest
uv run --frozen deadwax --help
```

Every uv call is `--frozen`: a plain one re-checks `uv.lock` against the
narrate extra's CUDA wheels on HuggingFace and downloads them again, about
1.3 GB. `uv lock --check --offline` checks the lock instead; after changing a
dependency, run `uv lock` and commit `uv.lock`. When the lock check fails with
"Network connectivity is disabled, but the requested data wasn't found in the
cache", that is a stale `uv.lock`, not a network fault: run `uv lock`.

`deadwax --help` must work without the optional extras: each module imports
its own dependencies inside its `run()`, never at the top of its `cli.py`.

## Module boundaries

The split is load-bearing. The fast metadata path (`snapshot`, `resolve`,
`render`) must keep working when fetching audio is blocked, and a failed fetch
must never cost playlist state: `acquire` failing leaves every manifest
byte-identical.

| Module | Owns | Must not |
|---|---|---|
| `snapshot` | Spotify exports and YouTube playlists → manifest JSON, and with `--commit` the import's one commit | touch audio or write the library |
| `resolve` | ISRC → MusicBrainz recording, its cache and its rate limit | call Spotify or YouTube |
| `acquire` | fetching audio with spotDL or yt-dlp, cookies and pacing | write a manifest |
| `render` | manifest + library index → `.m3u8` | need the network |
| `library` | on-disk layout, tags, identity, fingerprints, the banned list and the archive | know about Spotify |
| `sync` | manifest ↔ OpenSubsonic playlist mirroring, and the git commit of each change | fetch audio, call YouTube or Spotify, or store a server ID in a manifest |
| `request` | a song searched for or a link shared on the phone → a pending manifest row, and its commit | fetch audio, read anything from YouTube but one video's metadata or one playlist's listing, or listen anywhere but loopback |
| `narrate` | the book inbox, text extraction, narration and the audiobook library | touch the music library or any playlist manifest, or call any music service |

A new subcommand exports one `COMMAND` from its module's `cli.py` and is
registered in the `COMMANDS` tuple in `src/deadwax/cli.py`.

## Sources policy

deadwax manages your own playlists and fills your own private library. To keep
it that way, the project does not accept:

- support for any site dedicated to infringement;
- anything that decrypts DRM or handles decryption keys;
- a Spotify or Deezer audio path. Spotify is a source of your own playlists'
  metadata only, and Deezer of search results only.

The same goes for documentation, examples and test fixtures: invented or
public-domain titles and artists, never commercial ones.
