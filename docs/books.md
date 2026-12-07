# Books

deadwax can read a book aloud with a voice that runs on your own machine. You
copy the book into an inbox folder, and a few minutes later its first part
plays in Tempus, from an audiobook library Navidrome serves beside your music.
The rest of the book is read while you listen.

Books and music are kept apart: reading a book never touches your playlists or
your music library.

Every command on this page runs in the books service, as
`docker compose exec narrate deadwax narrate …`. With an NVIDIA card the
service is `narrate-cuda`, so write `narrate-cuda` in place of the first
`narrate`.

## Turn it on {#on}

1. In Navidrome's settings, add a library named `Audiobooks` at the folder
   `/audiobooks`.
2. Turn on the `books` [switch](setup.md#switches). Run
   `docker compose run --rm sync deadwax init`, and at the features prompt type
   every feature you want, such as `phone,download,lyrics,radio,books`: what
   you type replaces the ticked list. Press enter at every other question, the
   audiobook folders included.
3. Add `books` to `COMPOSE_PROFILES` in `.env`, or `books-cuda` on a machine
   with an NVIDIA card, so the service starts again after an update.
4. Start the service:

    ```bash
    docker compose up -d narrate         # or narrate-cuda with an NVIDIA card
    ```

The first start downloads the books image, which is large: see
[what it costs the server](features/index.md#resources). Each voice is
downloaded with the first book that needs it: 384 MB for English, about 520 MB
with the German one too. To download both now instead, run
`docker compose exec narrate deadwax narrate --fetch-models`.

## Add a book

Share the file to the **Narrate** shortcut on your phone (see
[The Narrate shortcut](phone/shortcut.md#narrate)). Or copy it into
`data/books/inbox` on the server, with `scp` if it is on another computer.
That is all. The service looks at the inbox every ten
seconds, waits until the file has stopped growing, and takes books in oldest
first.

A file shared from the phone may be up to 2 GB. A larger one is refused before
it is sent, and the phone says how large a file the server takes. To change
the limit, set `REQUEST_UPLOAD_MAX_BYTES` in `secrets/.env`, for example to
`4GB`, and restart the phone service. An upload that breaks off leaves nothing
in the inbox, so share the file again.

A file whose first bytes are not the type its name says, such as a photo
named `book.epub`, is refused as it is shared, and the phone says what the
file should have been. A text format (`.txt`, `.md`, `.html`, `.htm`) is
refused if it holds binary bytes, which a text saved as UTF-16 does: save it
as UTF-8 first. Any 8-bit encoding is fine.

What it does with the file depends on what it is:

- **An ebook or document** (EPUB, PDF, MOBI, AZW3, DOCX, ODT, HTML, Markdown or
  plain text) is split into its chapters and read aloud. A scanned PDF is read
  with text recognition first. The contents, index, notes, bibliography and
  similar pages are left out; a preface, foreword or introduction is read.
- **An audiobook you already have** (`.m4b`, `.mp3`, `.opus`, `.ogg`, `.m4a`
  or `.flac`) is moved into the audiobook library exactly as it is, never
  converted. Its title and author come from its tags, or else from a file name
  like `Author - Title.m4b`.
- **Anything else** moves to `rejected/` in the inbox, with a `.txt` file
  beside it saying why. Nothing is deleted.

A file you already added once is moved to `done/` in the inbox and not read
again.

Share or copy into the inbox only books you trust, and give nobody else write access to
it: the programs that open a book are large, and
[Security](security.md#books) says why that matters.

**What you see.** The book appears in Navidrome's `Audiobooks` library under
its author and title, one track per part. The first part is about five
minutes long, so you can start listening almost at once. Every later part is
at least ten minutes, because Tempus remembers your place only in tracks
longer than that.

**Follow along:**

```bash
docker compose exec narrate deadwax narrate --list
docker compose logs -f narrate
```

`--list` prints one line per book: its short name, its state, how many parts
are done and, for a held book, why.

## When a book is held {#held}

A book that cannot be read is **held**, never thrown away. `--list` and the
service's log say why. The usual reasons:

- **A converter or text recognition is missing.** The books image has them
  all, so this happens only outside it. Install what the reason names.
- **The book is locked with DRM** ("DRM: cannot be narrated"). deadwax cannot
  read it.
- **The book's language is unclear.** Open its file in
  `data/home/manifests/books/`, set `language` to `en` or `de` and `state` to
  `extracted`, then run `deadwax narrate --apply <book>`.
- **The text does not look right**, for example a scan with too many garbled
  characters, or one chapter holding most of the book.

A held book is tried again when the service starts, if the reason has gone
away (a tool installed, for example). To try one again now, run
`deadwax narrate --retry <book>`, or copy the same file into the inbox again.

A book whose reading fails partway is left as it is and tried again the next
time the service starts. The parts already made are kept.

## Change a book

Each book has a file in `data/home/manifests/books/`, named after the book. It
lists the book's title and author, its chapters (each with `include` set to
`true` or `false`), its voice, and its parts. It never holds the book's text.
Edit it, then run:

```bash
docker compose exec narrate deadwax narrate --apply <book>
```

`--apply` checks your edit and saves it. If the edit changes what is read, the
parts it affects are read again. Until you run `--apply`, the service leaves
that book alone.

To read a whole book again with today's voice and rules, run
`deadwax narrate --redo <book>`. This moves where the parts begin and end, so
your place in the book is lost.

## The voices {#voices}

One voice reads a whole book, chosen from the book's main language:

| Language | Model | Voice |
|---|---|---|
| English | Kokoro v1.0 | `af_bella` |
| German | Supertonic 3 | voice 0 |

A chapter in another language is read in the book's voice, with a warning in
the log.

`NARRATE_VOICE_EN` and `NARRATE_VOICE_DE` in `secrets/.env` choose other
voices for new books. A book already read keeps its voice until you `--redo`
it.

Before a voice reads anything, it speaks a test sentence with a number in it,
and is refused if the number comes out missing. The voices are downloaded into
`data/home/cache/tts/` and refused unless each matches its pinned checksum.

## GPU or CPU {#gpu}

| Profile | Service | Runs on |
|---|---|---|
| `books` | `narrate` | the CPU |
| `books-cuda` | `narrate-cuda` | an NVIDIA card, through the NVIDIA Container Toolkit |

With `books-cuda`, if the card is busy or missing, the service says why once in
its log and reads the rest of that book on the CPU. It tries the card again
with the next book. A GTX 1070 reads a book 10 to 30 times faster than it
plays; four threads of a recent desktop CPU about 9 times.

To see what each voice really runs on, and how fast:

```bash
docker compose exec narrate deadwax narrate --check        # or narrate-cuda
```

## The model licences {#licences}

The voice models are not part of deadwax and are downloaded when first needed.
By using them you accept their licences, which `NOTICE` lists in full:

- **Kokoro v1.0**: Apache-2.0. Its download includes the espeak-ng
  pronunciation data, which is GPL-3.0-or-later.
- **Supertonic 3**: the **BigScience OpenRAIL-M** licence, which carries
  binding use restrictions (its Attachment A, reproduced in `NOTICE`). Read
  them before you have a German book read.
- **sherpa-onnx**, which runs both: Apache-2.0. The NVIDIA CUDA and cuDNN
  libraries in the `narrate-cuda` image are under NVIDIA's own licence.

## Turn it off {#off}

1. Set `books = false` under `[features]` in `data/home/deadwax.toml`.
2. Remove `books` or `books-cuda` from `COMPOSE_PROFILES` in `.env`.
3. Stop and remove the container (`narrate-cuda` with an NVIDIA card):

    ```bash
    docker compose stop narrate && docker compose rm -f narrate
    ```

The audiobook library, the kept originals and the book files stay as they are,
and Navidrome goes on serving what was read.

## How it works

**Where things are kept.** In the compose setup, everything is under
`data/books/`:

| Folder | Holds |
|---|---|
| `inbox/` | books waiting to be read, and `done/` and `rejected/` |
| `audiobooks/` | the parts, at `<Author>/<Title> [<id>]/`, which Navidrome serves |
| `sources/` | every file you added, kept exactly as it was, beside the library so Navidrome never serves it |

A book's file in `data/home/manifests/books/` and its kept original are enough
to make the whole reading again. Every change to a book file is saved in your
home's git history, as a playlist's is.

**Audio.** Each part is encoded once, to Opus at 64 kb/s mono. As each part is
finished, Navidrome is asked to scan that book's folder, so part 1 plays while
the rest is still being read.

**The service stops itself** rather than go on in two cases: when Navidrome
lists no library named `Audiobooks` at start (`DEADWAX_AUDIOBOOK_LIBRARY` in
`secrets/.env` names another), and when the disk of the audiobook library or
of the kept originals has less than 5 GB free. Its log says which.

**Settings.** In the compose setup the books service sets the folders itself,
`init` writes the Navidrome account, and the rest have defaults. Set any of these in `secrets/.env` to change it:

| Setting | What it is |
|---|---|
| `DEADWAX_AUDIOBOOK_ROOT`, `DEADWAX_AUDIOBOOK_INBOX` | the audiobook library and the inbox; `/data/books/audiobooks` and `/data/books/inbox` in a container |
| `DEADWAX_AUDIOBOOK_SOURCES` | where originals are kept; beside the library unless set |
| `NAVIDROME_URL`, `NAVIDROME_USER`, `NAVIDROME_PASSWORD` | an admin account, to ask for each scan |
| `DEADWAX_AUDIOBOOK_LIBRARY` | the Navidrome library's name, `Audiobooks` unless set |
| `NARRATE_VOICE_EN`, `NARRATE_VOICE_DE` | the voice for new books, `af_bella` and `0` unless set |
| `REQUEST_UPLOAD_MAX_BYTES` | the largest file the phone may share, `2GB` unless set; a number of bytes, or one with a unit such as `500MB` or `1.5GiB` |

**Without Docker.** The books image carries ffmpeg, OCRmyPDF with Tesseract's
English and German data, pandoc and Calibre. Outside it, install those
yourself; a missing one holds only the books that need it. The voices come from
an optional extra, which on Linux x86_64 uses k2-fsa's CUDA build of
sherpa-onnx, published on k2-fsa's own page rather than on PyPI:

```bash
pipx install "deadwax-playlists[narrate]" --pip-args="--find-links https://k2-fsa.github.io/sherpa/onnx/cuda.html"
```

In a checkout, `uv sync --extra narrate` finds it unaided.
