"""Deciding which search result is the recording the manifest names.

YouTube Music does not expose ISRCs, so the identity deadwax resolves
everything else by is exactly the thing that cannot be checked here. What is
left is duration, and duration turns out to do most of the work: the wrong
results are wrong in ways that show up in the length. A radio edit runs short,
an extended mix runs much longer and an hour-long loop runs absurdly longer. A
cover by a different artist is the one failure this does not catch, and no
arithmetic will.

A live version *usually* runs long, and that word is the reason for the
performance filter below (#50). Wannabe's library copy was a TV show's
full-performance upload six seconds short of the studio cut, inside the window,
and its title never says "live". What a performance cut does say, almost always, is that
it is one: in brackets, after a separator, or by naming a show that only ever
carries performances. Like the censored marker, it is made safe by the manifest's
own answer -- a row whose title or album names a live, acoustic or session
version is not refused one -- and a refusal costs an unmatched row with advice,
where an acceptance costs a confidently mistagged file.

Among the candidates that pass, the label's own release audio is preferred: a
``<Artist> - Topic`` channel is YouTube's auto-generated home for exactly the
tracks a label released, so when the manifest's artist has one in the results
it is the recording, not a lyric video, a fan upload or a TV clip of it. Only
the manifest's *own* artist's channel counts; another artist's Topic channel in
the window is a cover.

The tolerance is five seconds, which is the issue's number and a good one: it
absorbs the second or two of silence a release routinely differs by between
streaming services, and rejects anything that is a different arrangement.

Duration has one blind spot it cannot ever cover, and it is the reason for the
second filter here. **Censoring does not change a track's length** -- a word is
muted or reversed in place -- so a clean edit and the explicit original are
identical in the only dimension this can measure, and whichever YouTube returns
first wins. MusicBrainz's own guidance for whether two recordings are the same
uses the same five-second window, so this is a blind spot of the approach rather
than of this implementation.

What closes it is a fact Spotify already knows and the manifest now carries:
whether the label released the recording uncensored. A title saying an upload is
censored is a blunt signal on its own -- there is a Taylor Swift song called
"Clean" -- and it is made safe by only ever being consulted for a track that is
*marked explicit*, because a track with no explicit content has no censored
variant to be confused with.

One caller asks for more than that. A row known only by its MusicBrainz
metadata (#30) has no Spotify record to have said either way, and whatever is
downloaded for it is tagged with that row's ISRC and MBID -- so a censored
upload there is not a near miss but a confidently wrong file. Such a search
treats *nobody said* as *explicit*, and leaves the track unmatched rather than
take a censored cut; a row that says it was released clean is still believed.

Target is roughly nine tracks in ten. The tenth is what ``unmatched.csv`` and
the manual override are for, and making this cleverer is explicitly not the
answer — a heuristic that is right 95% of the time still needs the override
path, and is harder to reason about when it is wrong.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deadwax.acquire.ytdlp import TOPIC_SUFFIX

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deadwax.acquire.ytdlp import Candidate

#: Not configurable. Widening it is how live versions get into a library, and
#: the run that would want it widened wants the override path instead.
DURATION_TOLERANCE_SECONDS = 5

MILLISECONDS_PER_SECOND = 1000

#: What an upload calls itself when it is a censored edit. "radio edit" is
#: deliberately absent: it names a legitimately different recording that a
#: manifest may itself be naming, and explicit radio edits exist, so treating it
#: as censorship would refuse the right track.
_CENSORED_WORDS = (
    r"clean(?:\s+(?:version|edit|audio))?|censored|bleeped"
    r"|no\s+(?:swearing|cursing|cussing)|family\s+friendly"
)

#: Matched **only inside brackets or parentheses**, which is how an upload
#: labels a variant and is never how a song is titled. A bare word anywhere in
#: the string would reject "Taylor Swift - Clean" on sight; the brackets are
#: what make a keyword test safe enough to act on.
CENSORED_MARKER = re.compile(rf"[(\[]\s*(?:{_CENSORED_WORDS})\s*[)\]]", re.IGNORECASE)

#: What an upload calls itself, inside brackets, when it was performed rather
#: than released. Anywhere in the bracket, not the whole of it: "(Live at
#: Wembley Stadium 1997)" and "(Full Performance from LATE SET)" are how these
#: are labelled. "session" is here because the owner chose to refuse session
#: cuts too. A release that is *called* a session -- Bizarrap's "BZRP Music
#: Sessions #53" -- is titled with the word outside brackets, where it is not a
#: label; one bracketed on both sides is exempted by the row's own title.
_PERFORMANCE_WORDS = r"live|concert|performance|unplugged|acoustic|sessions?|rehearsal"

#: Shows that only ever carry performances, matched wherever they appear: they
#: are named after a pipe as often as in brackets, and no song is called this.
_PERFORMANCE_SHOWS = (
    r"tiny\s+desk|live\s+lounge|colors\s+show|kexp|audiotree|jools\s+holland"
    r"|mtv\s+unplugged|sofar\s+sounds"
)

#: A separator, then a segment that *is* the label: "- Live", "| Live at the
#: Apollo", "— Acoustic Version". The word alone is not enough here, because
#: outside brackets it is how songs are titled -- "Oasis - Live Forever", "Live
#: and Let Die" -- so it has to end the segment or be followed by what only a
#: performance label is followed by. Not at the start of the string either:
#: there is a band called Live, and its uploads begin with its name.
_PERFORMANCE_SEGMENT = (
    r"\s[-–—|/:~]+\s+(?:live|in\s+concert|unplugged|acoustic)"
    r"(?=\s*$|\s*[-–—|(\[@]|\s+(?:at|from|in|on|version|performance|session|recording|tour"
    r"|\d{4})\b)"
)

#: The words that are as unambiguous on an album as on a track. "Sessions" and
#: "rehearsal" are not: *The Sun Sessions* and *No Need To Argue (The Complete
#: Sessions 1994-1995)* are the studio recordings, reissued -- the second one
#: exempted the Cranberries' "Zombie" from the check until it was measured.
_ALBUM_PERFORMANCE_WORDS = r"live|concert|performance|unplugged|acoustic"


def _performance_marker(words: str) -> re.Pattern[str]:
    return re.compile(
        rf"[(\[][^()\[\]]*\b(?:{words})\b[^()\[\]]*[)\]]"
        rf"|\b(?:{_PERFORMANCE_SHOWS})\b"
        rf"|{_PERFORMANCE_SEGMENT}",
        re.IGNORECASE,
    )


PERFORMANCE_MARKER = _performance_marker(_PERFORMANCE_WORDS)
ALBUM_PERFORMANCE_MARKER = _performance_marker(_ALBUM_PERFORMANCE_WORDS)

#: The two halves of :data:`PERFORMANCE_MARKER` that cannot be part of a song's
#: own name: a label in brackets, and a show. The separator rule is the third
#: half, and it is the one a title like "Live In The Moment" walks straight into.
_LABELLED = re.compile(
    rf"[(\[][^()\[\]]*\b(?:{_PERFORMANCE_WORDS})\b[^()\[\]]*[)\]]|\b(?:{_PERFORMANCE_SHOWS})\b",
    re.IGNORECASE,
)
_SEGMENT = re.compile(_PERFORMANCE_SEGMENT, re.IGNORECASE)
_SHOW = re.compile(rf"\b(?:{_PERFORMANCE_SHOWS})\b", re.IGNORECASE)

#: Where a manifest title stops naming the song and starts naming the edit.
_EDIT = re.compile(r"\s*(?:[(\[]|\s[-–—]\s)")

#: What every no-match that a person can fix in one step ends with.
PIN_ADVICE = (
    "Put the id of the upload you want in the youtube_id column and the next run will use it "
    "without searching."
)


@dataclass(frozen=True)
class Choice:
    """The candidate to download, or nothing, and why the others were passed over."""

    candidate: Candidate | None
    rejected: tuple[str, ...] = ()
    #: How many of the rejections were for being a censored upload. Counted
    #: rather than re-read out of the reasons, so the report can say "every one
    #: of these is censored" without matching on its own prose.
    censored: int = 0
    #: Set when censored uploads were refused because nobody said whether the
    #: recording is explicit, rather than because somebody said it was. The
    #: report must not claim a label's answer that was never given.
    assumed_explicit: bool = False
    #: How many were refused for being a performance cut, and only those: a
    #: live cut already refused for its length is a length rejection.
    performances: int = 0

    @property
    def found(self) -> bool:
        return self.candidate is not None


def is_censored(candidate: Candidate) -> bool:
    """Whether this upload says it is a censored edit."""
    return CENSORED_MARKER.search(candidate.title or "") is not None


def is_performance(candidate: Candidate, song: str | None = None) -> bool:
    """Whether this upload says it was performed live, acoustic or in session.

    ``song`` is the manifest's title for the recording. It is taken out of the
    upload's title before the separator rule reads it, because "Portugal. The
    Man - Live In The Moment" and "Kasabian - Live On" are songs, and from the
    title alone they look exactly like "Artist - Live in Paris". A bracketed
    label and a show are read with the song left in: no song's name is one.
    The channel is read for a show too -- KEXP uploads under its own name.
    """
    title = candidate.title or ""
    if _LABELLED.search(title) or _SHOW.search(candidate.uploader or ""):
        return True
    return _SEGMENT.search(_without_song(title, song)) is not None


def _without_song(title: str, song: str | None) -> str:
    name = _EDIT.split(song or "", maxsplit=1)[0].strip()
    if not name:
        return title
    return re.sub(re.escape(name), "…", title, count=1, flags=re.IGNORECASE)


def names_performance(title: str | None, album: str | None) -> bool:
    """Whether a manifest row is itself a live, acoustic or session recording.

    Its title is read the way an upload's is. Its album is read as one whole
    segment, because an album *called* "Live at Wembley" or "Unplugged" says so
    from its first word, where an upload's title starts with its artist -- and
    with fewer words, because an album's "Sessions" is a reissue.
    """
    if title and PERFORMANCE_MARKER.search(title):
        return True
    return bool(album) and ALBUM_PERFORMANCE_MARKER.search(f" - {album}") is not None


def is_release_audio(candidate: Candidate, artists: Sequence[str]) -> bool:
    """Whether this upload is on the Topic channel of one of the manifest's artists."""
    uploader = candidate.uploader or ""
    if not uploader.endswith(TOPIC_SUFFIX):
        return False
    channel = _folded(uploader.removesuffix(TOPIC_SUFFIX))
    return bool(channel) and channel in {_folded(artist) for artist in artists}


def _folded(name: str) -> str:
    """A name with case, accents and punctuation gone, which no channel agrees on."""
    ascii_only = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", ascii_only.lower())


def refuses_censored(explicit: bool | None, *, unknown_is_explicit: bool = False) -> bool:
    """Whether a censored upload is passed over for this track.

    Always on a positive answer, never on a negative one, and on ``None`` --
    nobody said -- only when the caller asks for *unknown* to be read as
    *explicit*. See the module docstring for the one caller that does.
    """
    return bool(explicit) or (explicit is None and unknown_is_explicit)


def _length_rejection(candidate: Candidate, duration_ms: int) -> str | None:
    if candidate.duration_seconds is None:
        return f"{candidate.describe()}: no duration to check"
    difference = candidate.duration_seconds - round(duration_ms / MILLISECONDS_PER_SECOND)
    if abs(difference) > DURATION_TOLERANCE_SECONDS:
        return f"{candidate.describe()}: {difference:+d}s against the manifest"
    return None


def rejection(
    candidate: Candidate,
    duration_ms: int,
    *,
    explicit: bool | None = None,
    unknown_is_explicit: bool = False,
    performance_named: bool = False,
    song: str | None = None,
) -> str | None:
    """Why this candidate is not the recording, or ``None`` if it might be.

    ``explicit`` is the manifest's answer, and only a positive one is acted on.
    ``None`` means nobody said -- every manifest written before the field
    existed -- and behaves exactly as it always did, unless
    ``unknown_is_explicit`` says to treat it as a positive answer.

    ``performance_named`` is whether the manifest row is itself a live,
    acoustic or session recording (:func:`names_performance`). Unless it is,
    a performance cut is refused however well its length fits. ``song`` is the
    row's title, which :func:`is_performance` needs to tell a song called "Live
    On" from a label.
    """
    length = _length_rejection(candidate, duration_ms)
    if length is not None:
        return length
    if refuses_censored(explicit, unknown_is_explicit=unknown_is_explicit) and is_censored(
        candidate
    ):
        # The length matches because censoring does not change it. Only the
        # title says what this is, and only for a track the label released
        # uncensored -- or one nobody can vouch for -- is that worth acting on.
        if explicit:
            return f"{candidate.describe()}: a censored upload of a recording released explicit"
        return f"{candidate.describe()}: a censored upload, and nothing says the recording is clean"
    if not performance_named and is_performance(candidate, song):
        return f"{candidate.describe()}: a live or performance cut, and the manifest names none"
    return None


def choose(
    candidates: Sequence[Candidate],
    duration_ms: int,
    *,
    explicit: bool | None = None,
    unknown_is_explicit: bool = False,
    performance_named: bool = False,
    artists: Sequence[str] = (),
    song: str | None = None,
) -> Choice:
    """The candidate to fetch, with the reasons the others were not.

    Among the ones that pass, the first on one of ``artists``' Topic channels
    (:func:`is_release_audio`), and otherwise simply the first. First rather
    than closest: the results are already in relevance order, and among
    candidates that all pass a five-second check, relevance is better
    information than a two-second edge in the arithmetic.

    A censored upload or a performance cut is passed over rather than
    preferred-against, so a clean studio candidate further down the page is
    taken instead of the one at the top.
    """
    refusing = refuses_censored(explicit, unknown_is_explicit=unknown_is_explicit)
    assumed = refusing and explicit is None
    rejected: list[str] = []
    passed: list[Candidate] = []
    censored = performances = 0
    for candidate in candidates:
        reason = rejection(
            candidate,
            duration_ms,
            explicit=explicit,
            unknown_is_explicit=unknown_is_explicit,
            performance_named=performance_named,
            song=song,
        )
        if reason is None:
            passed.append(candidate)
            continue
        if refusing and is_censored(candidate):
            censored += 1
        elif _length_rejection(candidate, duration_ms) is None:
            # Within the window, and not censored: the performance is why.
            performances += 1
        rejected.append(reason)
    chosen = next(
        (candidate for candidate in passed if is_release_audio(candidate, artists)),
        passed[0] if passed else None,
    )
    return Choice(chosen, tuple(rejected), censored, assumed, performances)


def no_match_reason(choice: Choice, considered: int) -> str:
    """What to write in ``unmatched.csv`` when nothing matched."""
    if considered == 0:
        return "YouTube Music returned no results for this track"
    if choice.censored and choice.censored == len(choice.rejected):
        # Worth saying plainly: this is not a track YouTube does not have, it is
        # one it will only offer censored, and a person can fix it in one step.
        said = (
            "nothing in the manifest says this recording was released clean"
            if choice.assumed_explicit
            else "the manifest says this recording was released explicit"
        )
        return f"all {considered} candidate(s) are censored uploads and {said}. {PIN_ADVICE}"
    if choice.performances and choice.performances == len(choice.rejected):
        return (
            f"all {considered} candidate(s) are live or performance cuts, and nothing in the "
            f"manifest names one. {PIN_ADVICE}"
        )
    return (
        f"no candidate within {DURATION_TOLERANCE_SECONDS}s of the manifest duration "
        f"among {considered}: {'; '.join(choice.rejected)}"
    )
