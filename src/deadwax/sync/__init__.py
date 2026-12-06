"""sync — a playlist edited in a player app changes its manifest.

Navidrome is where a playlist is edited now, from whichever phone app is
playing it; the manifest is still the ground truth that outlives the server.
This module carries edits between the two without letting either side's
accidents become the other's: a song Navidrome cannot place is never read as a
removal, and a row that was never pushed can never read as one either.
"""
