# Test fixtures

Every file here is **metadata**: a service's answer about a recording, a
playlist or a server, a tool's printed output, a configuration file, a
narration model's trimmed lexicon, or a document for the narration tests to
read. **No fixture contains audio from a recording, and none fetches
any.** The suite never reaches the network: each service is answered by a
double that reads these files.

The only audio is in `audio/`: a few seconds of silence in each container
deadwax reads, and a sine tone, generated for the tests.

Where a file is synthetic and where it was recorded:

- `deezer/` is **synthetic**. Each file is written in the shape of Deezer's
  public search, not recorded from it, and says so in its `synthetic` note. The
  ids are invented and there is no `rank`. The hits keep real titles, artists,
  albums, durations and ISRCs, in the order the search tests rely on: these are
  facts about recordings, which MusicBrainz's CC0 data also holds.
- `musicbrainz/` holds MusicBrainz's answers. The files carrying a `recorded`
  note, `search_fuzzy_*.json` and `search_isrcs_deezer_found.json`, were
  **recorded** from MusicBrainz's web service on 2026-10-07 and trimmed to the
  fields deadwax reads. They are MusicBrainz core data, which MusicBrainz
  releases under CC0
  ([MusicBrainz Data License](https://musicbrainz.org/doc/About/Data_License)).
  The other files carry no such note, so how they were made is not recorded.
  The `genres` arrays in `recording_teardrop.json` and
  `recording_teardrop_no_genres.json` are **synthetic**: genre associations are
  MusicBrainz supplementary data, released under CC BY-NC-SA 3.0 rather than
  CC0, so each genre's name and id are invented, in the shape of MusicBrainz's
  answer. The names are not MusicBrainz genres and the ids are placeholders
  (`00000000-0000-4000-8000-0000000000NN`); the arrays keep their lengths and
  every vote count, so the genre rule chooses as it did from the real answer.
  The genre tests name the same invented genres.
  `title_search_northlight.json` is the first three recordings of a real
  recording search by artist name and title, **recorded** on 2026-12-01
  through deadwax's own client and limiter, with every name, title, id and
  date replaced by an invented one; its shape, including each credit's artist
  id, is MusicBrainz's (#231).
- `lrclib/` is **synthetic**: LRCLIB's answers in the shape recorded by hand
  in #190, with every title, artist, album, id and lyric line invented. No
  test and no turn asks LRCLIB, so no lyric text is ever exported.
- `navidrome/` is synthesised after the OpenSubsonic spec and Navidrome's
  source, apart from the two files its `README.md` names as a Navidrome
  server's own answers.
- `books/` holds three public-domain books, trimmed and typed for the tests
  rather than downloaded: two in the shape of a Project Gutenberg EPUB and one
  as Gutenberg plain text. Its `README.md` says which.
- `ytdlp/video_music_video.jsonl` is **synthetic**: yt-dlp's answer for one
  video, in the shape of a real one, with an invented id, title and channel.
  The title keeps the `<Artist> - <Title> (Official Music Video)` form that
  request's title parsing reads.
- `ytdlp/playlist_public.jsonl` and `ytdlp/playlist_with_unavailable.jsonl`
  are **synthetic**: yt-dlp's flat answer for one uploads playlist, in the
  shape of a real one, with an invented artist, titles, playlist id and video
  ids. The second has one deleted entry, its duration null, third in the list.
- `ytdlp/search_wannabe.jsonl` and `oembed/PerfWannabe.json` are **synthetic**
  in their first result: a TV show's full-performance upload of the Spice
  Girls' Wannabe, with an invented id, show, co-performer and channel. The
  title keeps `(Full Performance from …)`, the marker the performance filter
  reads. `acoustid/lookup_wannabe_performance.json` is AcoustID's real, empty
  answer for that file.
- `ytdlp/search_clean_version_first.jsonl` is **synthetic**: a search for a
  censored track in the shape of a real one, with an invented artist, title,
  ids and channels. Each title keeps its marker (`(Clean Version)`,
  `(Uncensored) HD`, `(Lyrics)`), and the durations and order are the real
  ones.
- `spotdl/download_ok.txt` and `spotdl/download_failed.txt` are spotDL's
  real DEBUG output with the song and video replaced by invented ones,
  wrapped at the same columns.
- The Smokestack Lightning searches (`ytdlp/search_smokestack.jsonl`,
  `search_after_two_rejections.jsonl`, `search_live_only.jsonl`,
  `search_reupload.jsonl`, `search_title_looks_like_a_block.jsonl` and
  `search_bot_detection.txt`), `spotdl/download_bot_detection.txt` and
  `spotdl/download_age_restricted_wrapped.txt` are **synthetic** in their
  video ids and channels, which are invented in the real shape: 11 characters
  of YouTube's alphabet, each title's marker kept. The track, its artist, its
  `- Topic` channel and the Spotify track id stay, shared with the metadata
  fixtures. The wrapped log breaks its invented id at the column the real one
  broke at.
- `http-shortcuts/` and `tailscale/` each have a `README.md` saying where their
  files came from.
