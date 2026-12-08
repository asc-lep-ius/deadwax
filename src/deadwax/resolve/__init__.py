"""ISRC to MusicBrainz Recording MBID, cached and rate-limited.

MusicBrainz allows one request per second. The cache is what makes a re-run
cheap; the rate limiter is what keeps the project welcome on a free service.
"""
