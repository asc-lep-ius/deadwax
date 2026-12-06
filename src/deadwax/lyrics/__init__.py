"""Lyrics: what LRCLIB has for each song in the library, asked once and kept.

``deadwax lyrics`` asks LRCLIB about every library file a live manifest names
and keeps the answer in ``cache/lyrics.sqlite``. It never writes a manifest, a
library file or a commit, and calls nothing but LRCLIB.
"""
