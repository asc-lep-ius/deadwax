"""Spotify playlists and liked songs to manifest JSON.

The fast metadata path. A snapshot records ISRC, duration, order and
``added_at`` and touches no audio, so it stays runnable when YouTube is
blocking and acquisition is dead in the water.
"""
