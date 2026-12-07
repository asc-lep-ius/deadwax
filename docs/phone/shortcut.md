# The phone's shortcut

The **Deadwax** shortcut on your phone is one script,
`shortcuts/deadwax-request.js`, run by
[HTTP Shortcuts](https://http-shortcuts.rmy.ch/) on Android.
[Pairing](index.md#pairing) installs it for you. This page says what it asks at
each step, and how to set it up by hand.

## What it asks

1. **Which playlist?** Type a letter or two of its name, or nothing to see them
   all. If only one playlist matches, it is picked for you. Otherwise you get a
   list: names that start with what you typed first, and among those, the
   playlists you edited in the last week, then the ones you listened to most
   recently. Paste a YouTube playlist link here instead, and
   the shortcut offers to import it (see [Share a link](index.md#sharing)).
2. **Which song?** Type its title and artist, or paste a YouTube video link,
   and pick from the matches. The song is added, and the shortcut shows the
   answer under the playlist's name.
3. **The next song.** The shortcut asks again for the same playlist, naming it
   each time. Leave the answer blank to stop.

When you share a link to the shortcut from another app, it skips the question
the link already answers: a video link asks only which playlist, and a
playlist link only whether to import it.

If the server refuses a request, the shortcut shows why, and nothing is
written.

## Set it up by hand {#by-hand}

Use this if pairing does not work for you, for example if HTTP Shortcuts ever
changes its import format.

1. In HTTP Shortcuts, make a **Scripting Shortcut** and paste the contents of
   `shortcuts/deadwax-request.js` into it.
2. Change the line `const base = "...";` to your server's phone address,
   `https://deadwax.<your tailnet>.ts.net:8443`. Use `deadwax-1` in place of
   `deadwax` if another machine on your tailnet already had that name.
3. Add a global variable `deadwax_token` holding the server's `REQUEST_TOKEN`,
   from `secrets/.env` in your home (`data/home/secrets/.env`).
4. To share links to the shortcut, add a constant global variable
   `deadwax_shared`, left empty, with **Allow receiving value from Share
   dialog** ticked.
5. Put the shortcut on your home screen as a widget.

The token lives in the variable, not in the script. An exported shortcut or a
forwarded import file carries both, though. If one goes astray, replace the
token: see [Security](../security.md#token).

## The Narrate shortcut {#narrate}

**Narrate** sends a book from your phone to the server's book inbox, where
[narration](../books.md) picks it up. Share an EPUB, PDF or audiobook to it
from any app; it shows the name the book was queued under, or the server's
reason for refusing it. It needs [books](../books.md#on) turned on, and
`DEADWAX_AUDIOBOOK_INBOX` set where the phone service runs.

Pairing does not install it: set it up by hand, beside the Deadwax shortcut.

1. In HTTP Shortcuts, add a global variable `narrate_name`, a constant left
   empty. `deadwax_token` is the one the Deadwax shortcut already uses.
2. Make a **Regular Shortcut** called Narrate:
   - **Method** `POST`, **URL** your phone address with `/upload` after it:
     `https://deadwax.<your tailnet>.ts.net:8443/upload`.
   - **Request Body**: type **File**, and allow receiving the file from the
     share dialog. The file is sent as the body as it is, with its length
     or in chunks; the server reads either.
   - **Request Headers**: `Authorization` with `Bearer {deadwax_token}`, and
     `X-Filename` with `{narrate_name}`.
   - **Scripting**, *Run before execution*:
     `setVariable("narrate_name", encodeURIComponent(selectedFiles[0].name));`
     This percent-encodes the name, so an accented or non-Latin name arrives
     intact.
   - **Response**: show it as a toast.
3. Share a book to **Narrate** from your file manager or reading app.

If the phone shows a refusal:

- **"more than the 2 GB this server takes"**: the file is larger than
  `REQUEST_UPLOAD_MAX_BYTES` allows. Raise it where the phone service runs, if
  the file really is a book, and restart the service.
- **"the upload stopped"**: the connection broke off before the whole file
  arrived. Nothing was kept; share the file again.
- **"not a file name in percent-encoded UTF-8"**: the `X-Filename` header is
  not encoded. Check the script line above, and that the header uses
  `{narrate_name}` and not the raw file name.
- **"no X-Filename header"**: the header is missing or misspelled.
- **"is not an EPUB"**, **"is not a PDF"** and the like: the file's first
  bytes are not the type its name says, such as a photo named `book.epub`.
  Nothing was kept. **"holds binary bytes"** says the same of a `.txt`,
  `.md`, `.html` or `.htm`; a text saved as UTF-16 is refused this way too, so
  save it as UTF-8 first.
- **"is not a book narrate reads"**: only `.epub .pdf .mobi .azw3 .docx .odt
  .html .htm .md .txt` and the audiobook types `.m4b .mp3 .opus .ogg .m4a
  .flac` are taken.
- **"books are off"** or **"DEADWAX_AUDIOBOOK_INBOX is not set"**: turn books
  on, or set the inbox, where the phone service runs, and restart it.

## Writing your own client

Every request carries `Authorization: Bearer <the token>`, and each add is
sent as JSON. The server refuses anything that looks like it came from a web
browser (see [Security](../security.md#browsers)). So a shortcut or script you
write yourself must send neither an `Origin` nor a `Sec-Fetch-Site` header,
and must send its adds as `application/json`. An upload sends the file as the
body, with a `Content-Length` or chunked but never both, and its name,
percent-encoded UTF-8, in `X-Filename`.
