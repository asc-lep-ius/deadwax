"""Adding a song nobody has yet, named by hand, as a pending manifest row.

The player apps see only the library, so a song the owner does not have cannot
be put in a playlist from them. ``deadwax request --serve`` closes that gap: a
search over MusicBrainz, the list of manifests, and an add that appends a
metadata-only row for ``acquire`` to fetch. It downloads nothing itself.
"""
