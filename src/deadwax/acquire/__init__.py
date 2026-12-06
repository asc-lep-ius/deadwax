"""Audio acquisition via spotDL and yt-dlp.

The slow, fragile, rate-limited path, deliberately isolated from every other
module: it is the only one that can be blocked by an external party, and a
block here must never cost playlist state.
"""
