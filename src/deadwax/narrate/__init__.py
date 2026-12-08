"""Books narrated from text, kept apart from everything the playlists own.

A book is not a recording: it has sections rather than an identity a
MusicBrainz lookup could name, and its audio is made rather than fetched. The
truth of a book is its manifest under ``manifests/books/`` plus the source it
was made from, kept byte-identical beside the audiobook library; the extracted
text and the narration are rebuilt from those two.
"""
