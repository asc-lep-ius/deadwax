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

## Writing your own client

Every request carries `Authorization: Bearer <the token>`, and each add is
sent as JSON. The server refuses anything that looks like it came from a web
browser (see [Security](../security.md#browsers)). So a shortcut or script you
write yourself must send neither an `Origin` nor a `Sec-Fetch-Site` header,
and must send its adds as `application/json`.
