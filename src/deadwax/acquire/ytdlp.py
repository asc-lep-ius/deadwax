"""Asking YouTube what it has, without downloading any of it.

spotDL can pick a video by itself, and for most tracks it picks well. What it
cannot do is tell deadwax *what* it picked before it has already downloaded it,
and the one filter worth having — does this candidate last as long as the
recording in the manifest? — is only useful before the bytes move.

So the search is split out. yt-dlp lists what a search returns, with durations
and without fetching a single audio stream; :mod:`deadwax.acquire.matching`
decides which of them is the recording; spotDL is handed that one video and does
what it is genuinely best at, which is downloading it and putting the tags on it.

``--flat-playlist`` is what keeps this cheap: it reads the search results page
and stops, rather than resolving every hit into a full format list.

The search is ``ytsearch``, not ``music.youtube.com``, and that is the whole of
#11. A flat read of the YouTube Music results page carries **no duration on any
entry**, which leaves the one filter worth having with nothing to filter on --
every candidate is rejected as "unknown length" and the command can never
acquire anything. ``ytsearch`` returns a duration for every hit.

Measured on 31 real tracks it also matched better, not merely faster: 30/31
correct at ~1.1s, against a YouTube Music search deep enough to carry durations
at ~8.6s that rescued none of the ones it missed. YouTube Music's advantage is
supposed to be official audio over lyric videos and covers; the duration check
turns out to do that job, and to do it on a slowed phonk remix and a live
recording where a title match would not have.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from deadwax.acquire.processes import DOWNLOAD_TIMEOUT_SECONDS, SEARCH_TIMEOUT_SECONDS
from deadwax.snapshot.jsonread import as_object, read_int, read_str

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deadwax.acquire.processes import Result, Runner
    from deadwax.snapshot.jsonread import JsonObject
    from deadwax.snapshot.manifest import Track

EXECUTABLE = "yt-dlp"

#: YouTube Music rather than YouTube: its catalogue is the label uploads, so
#: the first page is far more often the recording and far less often a lyric
#: video, a live cut or an hour-long loop of one.
#: ``ytsearchN:`` rather than a URL: the results carry durations, which a flat
#: read of the YouTube Music results page does not. See the module docstring.
SEARCH_PREFIX = "ytsearch"
WATCH_URL = "https://music.youtube.com/watch?v={video_id}"

#: YouTube's own suffix on the auto-generated per-artist channels, which carry
#: the tracks a label released. Stripping it is not a guess: the convention is
#: YouTube's and it is unambiguous.
TOPIC_SUFFIX = " - Topic"

#: youtube.com rather than music.youtube.com, for the direct download path. A
#: video found in an ordinary YouTube playlist — a DJ set, an edit, a
#: self-released remix — is routinely not in YouTube Music's catalogue at
#: all, and asking music.youtube.com for it gets a refusal about the wrong
#: thing.
VIDEO_URL = "https://www.youtube.com/watch?v={video_id}"

#: Audio only, and whatever audio YouTube serves best. Never ``--extract-audio``,
#: which hands the stream to an encoder: itag 251 is already Opus, and re-encoding
#: it is exactly the permanent loss this project exists to avoid.
DOWNLOAD_FORMAT = "bestaudio"

#: Change the container, never the stream. YouTube's Opus arrives inside a WebM,
#: which is a Matroska and takes no Vorbis comments — deadwax could not write
#: an identity into it, so the file could never enter the library. Remuxing to
#: Ogg Opus is a copy of the same bytes into a container that can be tagged.
#: Conditional on purpose: anything that is *not* WebM is already taggable and is
#: left exactly as it arrived, rather than pushed through a second container for
#: the sake of uniformity.
REMUX_RULE = "webm>opus"

#: The JavaScript runtime the direct download path hands yt-dlp, and the only one
#: yt-dlp enables unasked. Without one it cannot run the player's challenge code,
#: so it drops every client that needs it and asks through the one fallback left:
#: a deprecated client that carries no proof-of-origin token, which is the request
#: an address under suspicion is refused first. Measured here on 2026-09-25 --
#: ``JS runtimes: none``, a single ``visionos`` player request, ``LOGIN_REQUIRED``.
JS_RUNTIME = "deno"

#: Where ``spotdl --download-deno`` leaves its copy, in the order spotDL looks.
#: spotDL finds that copy and yt-dlp never did, because it is on nobody's PATH:
#: the two tools on one machine were reaching YouTube as two different clients.
SPOTDL_DENO_PATHS = (Path("~/.config/spotdl/deno"), Path("~/.spotdl/deno"))

#: Anyone's execute bit: what ``spotdl --download-deno`` sets on its copy.
EXECUTABLE_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH

#: How deep to look before giving up. Past the first handful the results stop
#: being the song and start being covers, and a track that needs the eleventh
#: result needs a human, not a longer list.
DEFAULT_CANDIDATES = 5

#: YouTube's video id: eleven characters of URL-safe base64. Checked wherever
#: one is read from a file a human edited, because it ends up in an argv.
#: Always with fullmatch: "$" also matches before a trailing newline, and an
#: identifier does not end in one — the same trap resolve documents.
VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")

#: Hosts a pasted watch link may come from.
_VIDEO_HOSTS = ("youtube.com", "youtu.be")

#: Phrases that mean YouTube has stopped answering *this client*, rather than
#: not having the recording. They live here rather than with spotDL because
#: they are YouTube's words, and both tools relay them. Matched
#: case-insensitively as substrings: the wording drifts between yt-dlp releases
#: and YouTube experiments, and the apostrophe in "you're" is typographic about
#: half the time.
BLOCK_SIGNATURES = (
    "not a bot",
    "sign in to confirm",
    "confirm your identity",
    "http error 429",
    "too many requests",
    "this helps protect our community",
)

#: Phrases that mean YouTube will not serve *this video* to a signed-out
#: client, rather than having stopped serving this client anything. Read after
#: :data:`BLOCK_SIGNATURES` and allowed to outrank exactly one of its entries,
#: through :func:`unexcused_block_signature`: the age gate is worded "Sign in to
#: confirm your age" and so quotes a block phrase verbatim. That one sentence is
#: the exemption; an age phrase anywhere else in the output excuses nothing.
#:
#: The distinction is what the run does next. A challenge means stop; this
#: means one track cannot be had without cookies, which is a property of the
#: track and says nothing about the next one.
AGE_RESTRICTION_SIGNATURES = (
    "age-restricted",
    "age restricted",
    "confirm your age",
    "inappropriate for some users",
)

#: Phrases that mean the video is gone, or was never ours to fetch: taken down,
#: made private, the channel terminated, or paywalled behind a membership.
#: Distinct from a download that merely failed, because retrying is the point
#: of the distinction — a transient error deserves another pass and these do
#: not. Nothing here is about *this* client, so like the age gate they leave
#: the walk running and the breaker untouched.
UNAVAILABLE_SIGNATURES = (
    "video unavailable",
    "video is unavailable",
    "video is no longer available",
    "video has been removed",
    "private video",
    "this video is private",
    "account associated with this video has been terminated",
    "members-only content",
)

#: The whole of the age gate's wording, and the only reason the age check is
#: allowed to outrank a block signature at all. YouTube words it "Sign in to
#: confirm your age", which contains :data:`BLOCK_SIGNATURES`' "sign in to
#: confirm" verbatim. That single overlap is a fact about one sentence, not a
#: licence for an age phrase anywhere in the output to excuse a refusal.
AGE_GATE_PHRASE = "sign in to confirm your age"

#: The block phrase the sentence above contains. Excused only when that whole
#: sentence is present; on its own it still means the service refused us.
AGE_GATE_BLOCK_OVERLAP = "sign in to confirm"

#: Where a tool's own account of a failure starts, used to pick the detail a
#: person reads in ``unmatched.csv``. **In order of explanatory value**, because
#: a failed download usually produces several of these and the most specific one
#: is not the last one written.
#:
#: Four shapes, because there are three writers and spotDL speaks twice. yt-dlp
#: raises ``ExtractorError`` naming what it could not do; spotDL catches that
#: and re-reports it as ``AudioProviderError: YT-DLP download error - <url>``,
#: which is a link and a shrug; yt-dlp also writes its own ``ERROR:`` lines; and
#: spotDL's logger writes ``ERROR    MainThread - ...`` with no colon at all,
#: which is what carries "Error occurred while reinitializing song".
#:
#: The re-report is the shape that reaches us most often and says least, so the
#: cause it wraps is looked for first. Without that, the ``reason`` column of
#: every unclassified failure reads as a URL with a prefix in front of it.
MESSAGE_PATTERNS = (
    re.compile(r"ExtractorError\b", re.IGNORECASE),
    re.compile(r"AudioProviderError\b", re.IGNORECASE),
    re.compile(r"\bERROR:", re.IGNORECASE),
    re.compile(r"\bERROR\s+\w+\s+-\s+", re.IGNORECASE),
)

#: Key names whose value is redacted before any captured output is written
#: down. Running spotDL at ``--log-level DEBUG`` makes it log its whole settings
#: object, which carries ``genius_token`` and ``cookie_file``; today the token
#: is spotDL's own bundled default and the path is not a secret, but an operator
#: who sets their own is not owed a surprise, and the report this feeds is a
#: file people paste into issues. Redacted where output becomes a detail rather
#: than at capture, because matching a block phrase needs the text intact.
SECRET_KEYS = ("token", "secret", "password", "cookie_file", "client_id")

#: ``'key': 'value'`` as spotDL's settings dump renders it.
SECRET_PATTERN = re.compile(
    r"(['\"](?:\w*(?:" + "|".join(SECRET_KEYS) + r")\w*)['\"]\s*:\s*)['\"][^'\"]*['\"]",
    re.IGNORECASE,
)

#: How much of that account to keep. A DEBUG transcript runs to tens of
#: kilobytes and the report is a CSV somebody opens in a spreadsheet.
DETAIL_LIMIT = 300

#: Any run of whitespace, so a phrase broken across lines is still one phrase.
#: See :func:`scannable` for whose line-wrapper makes this necessary.
WHITESPACE = re.compile(r"\s+")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    """One search result, as far as a search result can be trusted."""

    video_id: str
    title: str | None = None
    duration_seconds: int | None = None
    uploader: str | None = None

    @property
    def url(self) -> str:
        return WATCH_URL.format(video_id=self.video_id)

    def describe(self) -> str:
        length = "unknown length" if self.duration_seconds is None else f"{self.duration_seconds}s"
        return f"{self.video_id} ({self.title or 'untitled'}, {length})"


def parse_video_id(raw: str) -> str | None:
    """A YouTube video id from a bare id or a pasted watch link, or ``None``.

    Humans paste URLs. Accepting one costs four lines and saves the only manual
    step in this pipeline from being the one that needs instructions — and the
    validation is not optional either way, because whatever comes back is
    spliced into a command line.
    """
    candidate = raw.strip()
    if VIDEO_ID_PATTERN.fullmatch(candidate):
        return candidate
    split = urlsplit(candidate)
    if split.scheme not in ("http", "https") or not is_video_host(split.netloc):
        return None
    for value in (*parse_qs(split.query).get("v", []), split.path.rsplit("/", 1)[-1]):
        if VIDEO_ID_PATTERN.fullmatch(value):
            return value
    return None


def is_video_host(netloc: str) -> bool:
    """A suffix check, not a substring one: ``notyoutube.com`` is not YouTube."""
    host = netloc.partition(":")[0].lower()
    return any(host == known or host.endswith(f".{known}") for known in _VIDEO_HOSTS)


def scannable(output: str) -> str:
    """Tool output reduced to one lowercased line, for matching phrases in.

    Every run of whitespace collapses to a single space, newlines included,
    because these phrases are looked for in text that has already been through
    somebody else's line-wrapper. spotDL relays yt-dlp's message through a
    renderer that hard-wraps at eighty columns, and the wrap falls mid-sentence:

        yt_dlp.utils.ExtractorError:
        WrappedVid1: Sign in to confirm
        your age. Use

    Read as raw text that is a bot challenge — ``sign in to confirm`` survives
    the break intact and ``confirm your age`` does not — so the verdict inverts
    from "this video has a rating" to "this address has been refused", and the
    run stops on a track it should have walked past. Where the wrap falls
    depends on the length of a video id, so it is not even reliably wrong.

    Joining lines can manufacture a phrase out of two unrelated ones, and the
    short entries are where that is real rather than theoretical: a line ending
    "…ends in age" above one beginning "restricted region download failed"
    flattens into ``age restricted``. The direction of that failure is not
    uniformly mild. A manufactured *age* phrase costs one track a pass, which is
    recoverable. A manufactured *unavailable* phrase is written to the ``gone``
    column and suppresses that video id on every later run, which is not — so
    the list it feeds is kept to wordings no ordinary sentence produces.
    """
    return WHITESPACE.sub(" ", output).lower()


def block_signature(output: str) -> str | None:
    """The phrase that says this client is being refused, if one is in the output."""
    lowered = scannable(output)
    return next((phrase for phrase in BLOCK_SIGNATURES if phrase in lowered), None)


def unexcused_block_signature(output: str) -> str | None:
    """The block phrase that is not merely the age gate quoting itself.

    Every block phrase present is considered rather than the first one, which is
    the whole point: output carrying both an age gate and a 429 contains
    ``sign in to confirm``, and :func:`block_signature` would answer with that
    and let the age check excuse it — masking a refusal behind a rating.

    Only :data:`AGE_GATE_BLOCK_OVERLAP` is ever excused, and only when the whole
    of :data:`AGE_GATE_PHRASE` is there to explain it. ``not a bot``, a 429 and
    the rest are facts about this client that no age or unavailable wording
    elsewhere in the same output can talk us out of.
    """
    lowered = scannable(output)
    excused = AGE_GATE_PHRASE in lowered
    return next(
        (
            phrase
            for phrase in BLOCK_SIGNATURES
            if phrase in lowered and not (excused and phrase == AGE_GATE_BLOCK_OVERLAP)
        ),
        None,
    )


def redact(text: str) -> str:
    """Blank out anything shaped like a credential in a tool's own output.

    Narrow on purpose: this runs on text that is about to be written into
    ``unmatched.csv`` and shown in a log, not on the text a signature is matched
    against. See :data:`SECRET_KEYS` for why there is anything to redact at all.
    """
    return SECRET_PATTERN.sub(r"\1'[redacted]'", text)


def failure_detail(result: Result) -> str:
    """The most specific thing a tool said, for the report a person reads.

    ``Result.last_line`` was that answer until spotDL began being run at
    ``--log-level DEBUG``: its transcript ends with the bare URL it was handed,
    so the last line became the *least* informative one and every unclassified
    failure's ``reason`` in ``unmatched.csv`` degraded to a link. Prefer the
    tail from the last wording that reads like a tool's own error, flattened so
    a message broken across eighty columns arrives as a sentence, and fall back
    to the last line when nothing looks like one.
    """
    flattened = redact(WHITESPACE.sub(" ", result.output).strip())
    for pattern in MESSAGE_PATTERNS:
        # Matched against the original rather than a lowercased copy, so the
        # offsets index the text actually returned -- lowercasing is not
        # length-preserving for every character. Last occurrence, because the
        # tools report what went wrong after saying what they were attempting.
        found = [match.start() for match in pattern.finditer(flattened)]
        if found:
            return flattened[found[-1] : found[-1] + DETAIL_LIMIT].strip()
    return redact(result.last_line) or f"exit {result.returncode}"


def age_restriction_signature(output: str) -> str | None:
    """The phrase that says this video needs a signed-in client, if one is there."""
    lowered = scannable(output)
    return next((phrase for phrase in AGE_RESTRICTION_SIGNATURES if phrase in lowered), None)


def unavailable_signature(output: str) -> str | None:
    """The phrase that says this video is gone rather than unfetchable, if any."""
    lowered = scannable(output)
    return next((phrase for phrase in UNAVAILABLE_SIGNATURES if phrase in lowered), None)


class Failure(StrEnum):
    """Why a track did not end up on disk. :attr:`BOT_DETECTION` stops the run."""

    BOT_DETECTION = "bot-detection"
    AGE_RESTRICTED = "age-restricted"
    UNAVAILABLE = "unavailable"
    DOWNLOAD_FAILED = "download-failed"
    NOTHING_WRITTEN = "nothing-written"

    @property
    def answered_about_the_video(self) -> bool:
        """Whether the service answered about *this video* rather than refusing us.

        This decides one thing and is named for it: such a failure is not
        charged to the circuit breaker. A run walking past a cluster of rated or
        deleted uploads is a run that is working, and spending the breaker on
        them is what used to stall it at a fixed place every pass.

        It deliberately does not claim the next pass would fail the same way.
        That is true of a takedown and false of a rating, which turns on whether
        there is a signed-in session — so whether an age-restricted id is worth
        asking for again is decided where that is known, against the cookie jar,
        in :mod:`deadwax.acquire.runner`.
        """
        return self in (Failure.AGE_RESTRICTED, Failure.UNAVAILABLE)


@dataclass(frozen=True)
class Verdict:
    """What became of one download attempt, by either downloader."""

    failure: Failure | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def blocked(self) -> bool:
        """Whether carrying on would mean hammering something that said no."""
        return self.failure is Failure.BOT_DETECTION

    def describe(self) -> str:
        if self.failure is None:
            return "downloaded"
        return f"{self.failure}: {self.detail}" if self.detail else str(self.failure)


def classify(result: Result) -> Verdict:
    """Read one download invocation's output into a verdict.

    Here rather than with either downloader, for the same reason
    :data:`BLOCK_SIGNATURES` is: these are YouTube's words, and spotDL and
    yt-dlp both relay them. One vocabulary means a block is a block whichever
    tool fetched the track, and a run cannot end up with two ideas of what
    "blocked" means.

    The block check runs whatever the exit status was. spotDL reports a track
    it could not fetch and then exits zero having "finished", so a run that
    trusted the return code would read a wall of bot challenges as a wall of
    songs that do not exist.

    A verdict of :attr:`Failure.BOT_DETECTION` is a reading of what a tool
    said, not a finding of fact: both tools echo titles, so a song actually
    called "Sign In To Confirm" lands here too. The caller settles it against
    the filesystem — a file on disk outranks anything the output claimed.

    A refusal is read first, and the age gate gets exactly one exemption from
    that: the phrase "Sign in to confirm your age" contains a block phrase
    verbatim, so reading the block list naively ends the run on a video whose
    only problem is a rating — and one sits at a fixed place in the walk, so
    every later run stops in the same place.

    The exemption is that sentence and nothing wider. An earlier version let any
    age or unavailable wording anywhere in the output outrank the block list,
    which meant a title echoing "Age Restricted", or an age gate on one track in
    a transcript that also carried a 429, read as "carry on" — and in the
    unavailable case wrote a permanent ``gone`` record from output produced
    while the client was being refused. Failing towards carrying on is the
    expensive direction here: it hammers an address that has said no.
    """
    blocked = unexcused_block_signature(result.output)
    if blocked is not None:
        return Verdict(Failure.BOT_DETECTION, _block_advice(blocked))
    age_signature = age_restriction_signature(result.output)
    if age_signature is not None:
        return Verdict(Failure.AGE_RESTRICTED, _age_restriction_advice(age_signature))
    gone = unavailable_signature(result.output)
    if gone is not None:
        return Verdict(Failure.UNAVAILABLE, _unavailable_advice(gone))
    if result.ok:
        return Verdict()
    return Verdict(Failure.DOWNLOAD_FAILED, failure_detail(result))


def _unavailable_advice(signature: str) -> str:
    return (
        f"the video this track points at is gone ({signature!r}). The run carried on, and "
        "another pass would meet the same thing: takedowns do not heal. Put a working "
        "YouTube id in the youtube_id column of its unmatched.csv row, or drop the track "
        "from the manifest if the recording is not worth chasing."
    )


def _age_restriction_advice(signature: str) -> str:
    return (
        f"YouTube will not serve this video to a signed-out client ({signature!r}). The run "
        "carried on: this is one video's rating, not a refusal of this address. Put a "
        "different YouTube id in the youtube_id column of its unmatched.csv row to take the "
        "recording from another upload, or acquire it from a signed-in session."
    )


def _block_advice(signature: str) -> str:
    return (
        f"YouTube answered with a bot challenge ({signature!r}). Everything fetched before "
        "this is on disk and will not be fetched again. Leave it a while; if you chose to "
        "use cookies, check that the jar is still a live session; and make sure this "
        "traffic is not going out through a VPN — deadwax talks to YouTube from your own "
        "address, never through a VPN exit, out of respect for YouTube's limits."
    )


def diagnostic_output(result: Result) -> str:
    """The part of a search's output that is the tool talking, not data it fetched.

    ``--dump-json`` puts third-party titles and channel names on stdout, so
    scanning all of it for a block phrase lets somebody else name a song into
    halting this run. A track called "Sign In To Confirm (2019 Remaster)" would
    stop the walk on itself for good, because a blocked track records no
    verdict and the next run stops in the same place.
    """
    spoken = [line for line in result.stdout.splitlines() if not line.lstrip().startswith("{")]
    return "\n".join((*spoken, result.stderr))


def query_for(track: Track) -> str:
    """The search text for a track: who made it and what it is called.

    Deliberately not the album. A track is routinely on a single, an album and
    three compilations, and naming one of them mostly succeeds in excluding the
    other four.
    """
    artist = track.artists[0] if track.artists else ""
    return " ".join(part for part in (artist, track.title) if part).strip()


def search_argv(
    query: str, *, limit: int = DEFAULT_CANDIDATES, cookie_file: str | None = None
) -> list[str]:
    """The yt-dlp invocation that lists candidates and downloads nothing.

    No ``--js-runtimes``, unlike :func:`download_argv`: a flat search reads a
    results page and never runs the player's code, so there is nothing to solve.
    """
    argv = [
        EXECUTABLE,
        # A user config file could add --extract-audio --audio-format mp3 and
        # quietly re-encode everything this project exists to keep intact.
        "--ignore-config",
        "--flat-playlist",
        "--dump-json",
        "--playlist-end",
        str(limit),
        "--no-warnings",
    ]
    if cookie_file is not None:
        argv += ["--cookies", cookie_file]
    argv.append(f"{SEARCH_PREFIX}{limit}:{query}")
    return argv


def parse_candidates(stdout: str) -> list[Candidate]:
    """Read ``--dump-json`` output: one JSON object per line, in result order.

    A line that is not an object, or an object with no usable id, is dropped
    rather than raising. yt-dlp interleaves progress and the occasional banner
    with its JSON, and a run must not die because a tool said something
    conversational on the way past.
    """
    candidates: list[Candidate] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = as_object(json.loads(stripped))
        except json.JSONDecodeError:
            logger.debug("ignoring a line of yt-dlp output that is not JSON")
            continue
        video_id = _video_id(payload)
        if video_id is None:
            continue
        candidates.append(
            Candidate(
                video_id=video_id,
                title=read_str(payload, "title"),
                duration_seconds=read_duration(payload),
                uploader=read_str(payload, "uploader") or read_str(payload, "channel"),
            )
        )
    return candidates


def _video_id(payload: JsonObject) -> str | None:
    """The id, whether the entry carried one or only a watch URL."""
    for key in ("id", "url", "webpage_url"):
        raw = read_str(payload, key)
        if raw is not None and (video_id := parse_video_id(raw)) is not None:
            return video_id
    return None


def read_duration(payload: JsonObject) -> int | None:
    """Seconds, from either the number or the ``m:ss`` string yt-dlp may give."""
    seconds = read_int(payload, "duration")
    if seconds is not None:
        return seconds
    return _duration_from_string(read_str(payload, "duration_string"))


def _duration_from_string(value: str | None) -> int | None:
    if value is None:
        return None
    total = 0
    for part in value.split(":"):
        if not part.isdigit():
            return None
        total = total * 60 + int(part)
    return total


class Searcher:
    """Lists candidates for a track. Makes exactly one request per track."""

    def __init__(
        self,
        runner: Runner,
        *,
        limit: int = DEFAULT_CANDIDATES,
        cookie_file: str | None = None,
    ) -> None:
        self._runner = runner
        self._limit = limit
        self._cookie_file = cookie_file

    def candidates(self, track: Track) -> tuple[list[Candidate], Result]:
        """What YouTube Music offers for this track, and what the tool said doing it.

        The raw result comes back too: a search that returns nothing because the
        search itself was blocked has to be told apart from one that returned
        nothing because the recording is not there, and only the output says
        which.
        """
        result = self._runner.run(
            search_argv(query_for(track), limit=self._limit, cookie_file=self._cookie_file),
            timeout=SEARCH_TIMEOUT_SECONDS,
        )
        return parse_candidates(result.stdout), result


def find_js_runtime(
    *,
    which: Callable[[str], str | None] = shutil.which,
    candidates: Sequence[Path] = SPOTDL_DENO_PATHS,
) -> str | None:
    """The deno binary to hand yt-dlp, or ``None`` when this machine has none.

    The search spotDL makes, in spotDL's order -- one on PATH, then the copy
    ``spotdl --download-deno`` installed -- so both tools run the same runtime
    rather than one of them running none.
    """
    on_path = which(JS_RUNTIME)
    if on_path is not None:
        return on_path
    for candidate in candidates:
        path = candidate.expanduser()
        # The mode bits rather than os.access, which also answers for the mount
        # and so says no for any file under a noexec /tmp, installed or not.
        if path.is_file() and path.stat().st_mode & EXECUTABLE_BITS:
            return str(path)
    return None


def download_argv(
    *,
    video_id: str,
    output_template: str,
    cookie_file: str | None = None,
    js_runtime: str | None = None,
) -> list[str]:
    """The yt-dlp invocation that fetches one video's audio without re-encoding it.

    The second download path, for a track with no Spotify record. spotDL is
    driven with its ``youtube|spotify`` pair syntax — *download this video,
    tag it as this track* — and the Spotify half is where every tag it writes
    comes from. A YouTube-only track has no Spotify row, so the pair cannot be
    formed and spotDL has nothing to offer that yt-dlp does not already do.
    deadwax writes the tags itself instead; see
    :func:`deadwax.library.tagging.write_identity`.
    """
    argv = [
        EXECUTABLE,
        # A user config file could add --extract-audio --audio-format mp3 and
        # quietly re-encode everything this project exists to keep intact.
        "--ignore-config",
        # A watch URL can carry a list= parameter, and following it would fetch
        # the entire playlist in place of the one track that was asked for.
        "--no-playlist",
        "--format",
        DOWNLOAD_FORMAT,
        "--remux-video",
        REMUX_RULE,
        "--output",
        output_template,
        "--no-warnings",
    ]
    if js_runtime is not None:
        argv += ["--js-runtimes", f"{JS_RUNTIME}:{js_runtime}"]
    if cookie_file is not None:
        argv += ["--cookies", cookie_file]
    argv.append(VIDEO_URL.format(video_id=video_id))
    return argv


class AudioDownloader:
    """Fetches one chosen video's audio, for a track spotDL cannot be given.

    The output template is per call rather than per downloader, unlike
    :class:`deadwax.acquire.spotdl.Downloader`: spotDL fills in artist and album
    from the Spotify record it was handed, and here there is no such record, so
    the caller works the path out from the manifest row and passes it in.
    """

    def __init__(
        self, runner: Runner, *, cookie_file: str | None = None, js_runtime: str | None = None
    ) -> None:
        self._runner = runner
        self._cookie_file = cookie_file
        self._js_runtime = js_runtime

    def download(self, *, video_id: str, output_template: str) -> Verdict:
        result = self._runner.run(
            download_argv(
                video_id=video_id,
                output_template=output_template,
                cookie_file=self._cookie_file,
                js_runtime=self._js_runtime,
            ),
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
        )
        verdict = classify(result)
        logger.debug("%s: %s", video_id, verdict.describe())
        return verdict
