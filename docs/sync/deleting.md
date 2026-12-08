# Deleting a song

To delete a song for good, add it to a playlist called **Delete**, in Tempus,
Navidrome's web page or any other player. Within a minute or so it leaves every
playlist and your library, and it is never downloaded again. Its file is moved
to an archive, never destroyed, so you can undo it.

## Turn it on

There is nothing to turn on. Make a playlist called **Delete** in your player,
on the account deadwax signs in to Navidrome with. Upper or lower case does not
matter, but keep only one. The `sync` service watches it, and never treats it as
one of your own playlists. A Delete playlist on another account is not read.

To use another name, set `DEADWAX_DELETE_PLAYLIST` in `secrets/.env` in your
home (`data/home/secrets/.env`).

## What happens to a deleted song

For each song in Delete, the `sync` service:

1. works out which recording it is, the same way it does for any song in a
   playlist;
2. adds it to `banned.csv` in your home and removes it from every playlist, as
   one commit, such as `chore(manifests): delete Night Shift — Kessel Unit`.
   The commit's message lists every playlist it was taken out of;
3. moves every library file holding the song to the archive, at the same path
   inside it, byte for byte;
4. takes it out of Delete, and asks Navidrome to rescan, so the song stops
   being served.

If this stops partway, for example because the server restarts, the next round
finishes it without a second commit.

**A song deadwax cannot identify stays in Delete**, and the log says so once.
So does a song whose file is not in the library.

**A part of an audiobook stays in Delete too.** Books cannot be deleted this
way: nothing is banned, archived or cleared, and the log says once that it is an
audiobook part. Take it out of Delete yourself.

**More than 20 songs at once** is as likely an album or a playlist added by
mistake as a decision. Nothing is deleted then until the next round, about half
a minute later, finds the very same songs in Delete. The `sync` log lists them.
If you added them by mistake, take the ones to keep out of Delete right away.

**The archive** is `data/music/library-archive` in the compose stack, beside
the library. Outside it, the archive is a folder beside the library named
after it, with `-archive` on the end. `DEADWAX_ARCHIVE_ROOT` moves it, but never
inside the library, where Navidrome would go on serving the files: the `sync`
service refuses that.

## A deleted song stays deleted

The ban is by recording, so another upload of the same song is banned too.

- Downloads never fetch it.
- `deadwax render` never writes it into a playlist file.
- The phone refuses to add it, and says why.
- If you add it to a playlist again in your player, it is kept out of the
  playlist's file and taken back out of the playlist.

## Undo a deletion

Undoing is done by hand. The song's row in `banned.csv` and the deletion's
commit say what you need.

1. Delete the song's row from `banned.csv`, and commit that.
2. Move the file named in the row's `archived` column from the archive back
   into the library, at the same path.
3. Add the song back to the playlists you want it in. `git show` on the
   deletion's commit lists the ones it was in.
