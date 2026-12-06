# Golden books

Two public-domain books, unpacked so a diff reads as text, and zipped by
`tests/test_narrate_skips.py` at test time:

- `notes-from-underground/` — Fyodor Dostoyevsky, *Notes from the
  Underground*, Constance Garnett's translation: Project Gutenberg eBook #600,
  `pg600-images-3.epub`, made by Ebookmaker 0.14.6 and last updated
  2026-09-21, English.
- `die-verwandlung/` — Franz Kafka, *Die Verwandlung*, Kurt Wolff Verlag,
  1917: Project Gutenberg eBook #22367, `pg22367-images-3.epub`, German.

Both are Project Gutenberg's own EPUB 3 files, downloaded on 2026-12-03 from
`https://gutenberg.pglaf.org/cache/epub/<n>/pg<n>-images-3.epub` (the
Foundation's host; www.gutenberg.org answered 503 for maintenance that day),
SHA-256 `7b37106e…de707d0` for #600 and `9fc9a802…74ee60e` for #22367, and
unpacked as they came. What was cut, and nothing else:

- each chapter is cut to its first paragraphs — three for #600, twelve for
  #22367 — by removing whole `<p>` elements after the chapter's heading;
  nothing is added, reworded or re-wrapped, and the page anchors inside the
  kept paragraphs stay;
- the cover image of #600 and the title-page image of #22367 are left out.
  The OPF and the cover page still name them, as the book does.

Project Gutenberg's header (`pg-header`, through the `*** START OF` line), its
footer and the full Project Gutenberg License (`pg-footer`), the OPF, the
`toc.xhtml` nav, `toc.ncx`, the stylesheets and the title and contents pages
are byte-for-byte as downloaded. The nav's page list therefore names pages whose
anchors went with the cut paragraphs.

Twelve paragraphs a chapter, not three, kept Kafka German while Gutenberg's
English license was read and counted towards the book's language: below ten a
chapter the license outweighed the German. Since #107 the boilerplate is skipped
and not counted, and the twelve stay as they were cut.

The tests assert each section's title, include flag and opening words.
Project Gutenberg's boilerplate is skipped (#107): the header, the footer's
`*** END OF` notes, cut from the last chapter's section, which runs on into
the footer's file, and the license, each excluded as `project gutenberg
boilerplate (class pg-boilerplate)`.

One plain-text book, read by `tests/test_narrate_plaintext.py` as it stands:

- `pride-and-prejudice/pride-and-prejudice.txt` — Jane Austen, *Pride and
  Prejudice*, 1813 (Project Gutenberg #1342), English: the header with its
  `Title:`, `Author:` and `Language:` lines, the `*** START OF` marker, the
  opening of each of the first 30 chapters hard-wrapped at 72 columns under a
  `CHAPTER I.` line, the `*** END OF` marker and the start of the licence.
  UTF-8 with a byte-order mark and CRLF line ends, as Gutenberg serves it.
- `pride-and-prejudice/no-end-marker.txt` — the same, three chapters long,
  with the `*** END OF` line removed, so the licence's own
  `START: FULL LICENSE` line is the only thing marking where the book ends.

Unlike the EPUBs, these were typed for the tests rather than downloaded.
