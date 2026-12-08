"""Committing a synced manifest, and refusing to where a commit does not belong.

A manifest's history is the playlist's change history, so an edit carried in
from the app is committed rather than left in the working tree, and so are a
playlist created there, as a new manifest, one deleted there, as its
manifest's move to the archive, and a song deleted there, as its ban and its
removal from every manifest in one commit. That makes the
checkout matter. The deployment is a dedicated checkout on the default branch;
the same command run from a development checkout on a feature branch would
quietly put playlist edits into somebody's merge request. So the sync refuses
unless:

* the checkout is on its default branch: the one ``origin/HEAD`` names where
  there is an ``origin`` (the owner's deployment checkout), otherwise the one
  ``git config deadwax.branch`` names (a data repo deadwax made itself);
* nothing is staged, since a commit made now would carry it too;
* the manifest itself has no uncommitted change, which the sync's commit would
  otherwise publish under a "from navidrome" subject it did not earn.

All of it is checked before anything is pulled, pushed or written. Nothing is
ever pushed to a remote from here.

``request`` writes manifests in the same checkout, from another process, so a
write and its commit are made under :meth:`Repository.lock`, which both take.

A new user has no checkout at all: ``DEADWAX_HOME`` is an empty directory.
:meth:`Repository.for_home` makes it a repo of its own there, the first time a
command that commits finds it empty, with a first commit holding only its
``.gitignore`` so ``HEAD`` exists before anything reads it. A directory with
anything else in it is never initialised, and no remote is ever added. A
repo whose toplevel is not the home itself, one around the home or one a flag
points into, is refused, never committed into: the data repo is the home or
nothing.
"""

from __future__ import annotations

import fcntl
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

#: Long enough for a checkout on a slow disk, short enough to notice a hang.
GIT_TIMEOUT_SECONDS = 60

#: In the git directory, so it is per checkout and never shows up as a change.
LOCK_NAME = "deadwax-manifests.lock"

#: In the home, beside the repo it guards, since before ``git init`` there is no
#: git directory to hold it. Two first runs at once make one repo, not two inits.
INIT_LOCK_NAME = ".deadwax-init.lock"

#: The branch a data repo deadwax makes is on, recorded as ``deadwax.branch``.
DATA_BRANCH = "main"
BRANCH_KEY = "deadwax.branch"

#: Only used where git can find no identity at all, so a first commit on a
#: fresh box cannot fail; anyone with one configured commits as themselves.
FALLBACK_IDENTITY = (("user.name", "deadwax"), ("user.email", "deadwax@localhost"))

#: What deadwax itself may have put in a home before it is a repo: the sync's
#: state, the env file, the config, the creation lock, and the exports init asks
#: the user to put there (#144). A home holding only these is still empty for the
#: purpose of making it a repo.
OWN_PATHS = frozenset({"cache", "secrets", "exports", "deadwax.toml", INIT_LOCK_NAME})

#: How many of the entries in a refused home's way are named before the rest are counted.
NAMED_ENTRIES = 5

#: The data repo's ``.gitignore``: everything in the home that is not a decision.
DATA_GITIGNORE = """\
cache/
secrets/
cookies/
exports/
*.log
unmatched.csv
versions.csv
.deadwax-init.lock
"""


class RefusedError(Exception):
    """The checkout is not one the sync may commit in."""


class ForeignRepositoryError(RefusedError):
    """The data is in a git repo whose toplevel is not the home: somebody else's."""


class Repository:
    """The git checkout holding the manifests."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def for_home(cls, home: Path, path: Path | None = None) -> Repository:
        """The repo the data at ``path`` (the home itself by default) is committed in.

        The checkout ``path`` is in, when it is in one. Otherwise, if ``path`` is
        in the home and the home is empty, the home is made a repo first; a repo
        a crash left with no commit is finished the same way. Anything else is
        :class:`RefusedError`.
        """
        target = home if path is None else path
        try:
            return cls._found_or_made(target, home)
        except OSError as exc:
            raise RefusedError(f"could not make {home} a git repo: {exc}") from exc

    @classmethod
    def existing(cls, home: Path) -> Repository | None:
        """The data repo at ``home`` if there is one, never making it: ``doctor`` only looks.

        Raises :class:`ForeignRepositoryError` for a home inside somebody else's repo.
        """
        found = cls._finished_checkout(home, home)
        return None if found is None else _refuse_foreign(found, home, home)

    @classmethod
    def makeable(cls, home: Path) -> bool:
        """Whether :meth:`for_home` would make ``home`` a repo: absent, or empty but for ours."""
        return not home.exists() or (home.is_dir() and cls._creatable(home))

    def has_remote(self) -> bool:
        return bool(self._git("remote", check=False))

    @classmethod
    def _found_or_made(cls, target: Path, home: Path) -> Repository:
        found = cls._finished_checkout(target, home)
        if found is not None:
            return _refuse_foreign(found, target, home)
        if not _within(target, home):
            raise RefusedError(
                f"{target} is not inside a git checkout or under {home}, and deadwax "
                "commits what it changes"
            )
        # A home with no .git that is not empty is refused before the lock, so it
        # is left exactly as it was, without even the lock file in it. One with
        # .git may be another first run's, made since the look above: that is
        # what the look under the lock is for.
        # Creatable first: a first run finishing between the two looks leaves
        # .git behind, which the second one then sees.
        if home.is_dir() and (cls._creatable(home) or (home / ".git").exists()):
            with _init_lock(home):
                # Another first run may have made it while this one waited.
                found = cls._finished_checkout(target, home)
                if found is not None:
                    return _refuse_foreign(found, target, home)
                if cls._creatable(home):
                    return cls._create(home)
        raise RefusedError(
            f"{target} is not inside a git checkout, and deadwax commits what it changes. "
            f"An empty DEADWAX_HOME is made one on first use, but {home.resolve()} holds "
            f"other files, so deadwax will not make it a repo. {in_the_way(home)}, then "
            "run the command again; or run 'deadwax init' to set up a new home in an empty "
            "directory, and point DEADWAX_HOME at it"
        )

    @classmethod
    def _create(cls, home: Path) -> Repository:
        """``git init`` the home, and commit its ``.gitignore`` as the first commit.

        Each step is safe to repeat, so a run that died part-way is finished by
        the next one rather than refused.
        """
        repository = cls(home)
        repository._git("init", "--quiet", "--initial-branch", DATA_BRANCH)
        if not repository._git("var", "GIT_COMMITTER_IDENT", check=False):
            for key, value in FALLBACK_IDENTITY:
                if not repository._git("config", "--get", key, check=False):
                    repository._git("config", key, value)
        if not repository._git("config", "--get", BRANCH_KEY, check=False):
            repository._git("config", BRANCH_KEY, DATA_BRANCH)
        (home / "manifests").mkdir(exist_ok=True)
        ignore = home / ".gitignore"
        ignore.write_text(DATA_GITIGNORE, encoding="utf-8")
        repository._git("add", "--", str(ignore.resolve()))
        repository._git(
            "commit",
            "--quiet",
            "--message",
            "chore: start the deadwax data repo",
            "--",
            str(ignore.resolve()),
        )
        return repository

    @contextmanager
    def lock(self) -> Generator[None]:
        """Hold the checkout's manifest lock: one writer and its commit at a time.

        Across processes and across threads alike, since every holder opens the
        file anew. Whoever holds it re-reads a manifest before changing it, so a
        change made while it waited is built on rather than written over.
        """
        path = Path(self._git("rev-parse", "--absolute-git-dir")) / LOCK_NAME
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def check_can_commit(self, manifest: Path) -> None:
        """Raise :class:`RefusedError`, naming the reason, unless a commit belongs here."""
        self.check_branch()
        dirty = self._git("status", "--porcelain", "--", str(manifest.resolve()))
        if dirty:
            raise RefusedError(
                f"{manifest} has uncommitted changes. The sync would commit them as edits "
                "from Navidrome; commit or discard them first."
            )

    def check_branch(self) -> None:
        """The checks that hold for every manifest: the default branch, nothing staged."""
        default = self._default_branch()
        current = self._git("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        if current != default:
            on = f"on {current}" if current else "on a detached HEAD"
            raise RefusedError(
                f"{self.root} is {on}, not the default branch {default}. The sync commits "
                "manifest changes, so it runs only in a checkout on the default branch "
                "(the deployment checkout), never on a feature branch."
            )
        staged = self._git("diff", "--cached", "--name-only")
        if staged:
            raise RefusedError(
                f"{self.root} has staged changes ({', '.join(staged.splitlines())}). A commit "
                "now would carry them too; commit or unstage them first."
            )

    def changed(self, path: Path) -> bool:
        """Whether ``path`` differs from ``HEAD``, or is a file git does not know yet."""
        return bool(self._git("status", "--porcelain", "--", str(path.resolve())))

    def uncommitted(self, path: Path) -> str | None:
        """What ``path`` holds that ``HEAD`` does not, in a few words; ``None`` if nothing."""
        if not self.changed(path):
            return None
        counts = self._git("diff", "--numstat", "HEAD", "--", str(path.resolve()), check=False)
        added, _, rest = counts.partition("\t")
        removed = rest.partition("\t")[0]
        if not added:
            return "never committed"
        return f"{added} line(s) added and {removed} removed since the last commit"

    def committed(self, path: Path) -> str | None:
        """The file as ``HEAD`` holds it, stripped; ``None`` if ``HEAD`` has none."""
        relative = path.resolve().relative_to(self.root.resolve()).as_posix()
        return self._git("show", f"HEAD:{relative}", check=False) or None

    def commit(self, manifest: Path, subject: str, body: str) -> str:
        """Commit only the manifest. Returns the new commit's short hash."""
        self._git(
            "commit",
            "--quiet",
            "--message",
            subject,
            "--message",
            body,
            "--",
            str(manifest.resolve()),
        )
        return self._git("rev-parse", "--short", "HEAD")

    def add(self, manifest: Path, subject: str, body: str) -> str:
        """Commit a manifest git does not know yet, and only it. Unstaged again on failure."""
        self._git("add", "--", str(manifest.resolve()))
        try:
            return self.commit(manifest, subject, body)
        except RefusedError:
            self._git("rm", "--cached", "--quiet", "--", str(manifest.resolve()), check=False)
            raise

    def commit_files(self, paths: Sequence[Path], subject: str, body: str) -> str:
        """Commit these files, new or changed, and nothing else: a deletion's one commit.

        Unstaged again on failure; putting their contents back is the caller's.
        """
        named = [str(path.resolve()) for path in paths]
        self._git("add", "--", *named)
        try:
            self._git("commit", "--quiet", "--message", subject, "--message", body, "--", *named)
        except RefusedError:
            self._git("reset", "--quiet", "--", *named, check=False)
            raise
        return self._git("rev-parse", "--short", "HEAD")

    def move(self, manifest: Path, destination: Path, subject: str, body: str) -> str:
        """``git mv`` a manifest and commit the move, and only it. Moved back on failure."""
        source, target = str(manifest.resolve()), str(destination.resolve())
        self._git("mv", "--", source, target)
        try:
            self._git(
                "commit", "--quiet", "--message", subject, "--message", body, "--", source, target
            )
        except RefusedError:
            self._git("mv", "--", target, source, check=False)
            raise
        return self._git("rev-parse", "--short", "HEAD")

    def _default_branch(self) -> str:
        """``origin/HEAD``'s branch where there is an origin, else ``deadwax.branch``."""
        if self._git("config", "--get", "remote.origin.url", check=False):
            ref = self._git(
                "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False
            )
            if not ref:
                raise RefusedError(
                    f"origin/HEAD is unset in {self.root}, so the default branch is unknown "
                    "and the sync will not guess it. Run 'git remote set-head origin -a'."
                )
            return ref.removeprefix("origin/")
        branch = self._git("config", "--get", BRANCH_KEY, check=False)
        if not branch:
            raise RefusedError(
                f"{self.root} has no origin and no {BRANCH_KEY}, so the branch deadwax "
                "commits on is unknown and it will not guess it. Run "
                f"'git config {BRANCH_KEY} <branch>' there to name it."
            )
        return branch

    @staticmethod
    def _finished_checkout(target: Path, home: Path) -> Repository | None:
        """The checkout ``target`` is in, unless there is none or it is one to finish."""
        # The nearest directory that exists: a home's manifests/ may not yet.
        directory = next(
            (each for each in (target, *target.absolute().parents) if each.is_dir()), target
        )
        root = Repository(directory)._git("rev-parse", "--show-toplevel", check=False)
        if not root or Repository._is_unfinished(Path(root), home):
            return None
        return Repository(Path(root))

    @staticmethod
    def _creatable(home: Path) -> bool:
        """Empty but for deadwax's own paths, or a repo deadwax began and did not finish."""
        if (home / ".git").exists():
            return Repository._is_unfinished(home, home)
        return all(_is_own(entry) for entry in home.iterdir())

    @staticmethod
    def _is_unfinished(root: Path, home: Path) -> bool:
        """A repo at the home with no commit yet, holding nothing deadwax did not put there.

        Only ever left by a first run that died between ``git init`` and its first
        commit; a foreign repo with work in it is never touched.
        """
        if root.resolve() != home.resolve() or not (home / ".git").exists():
            return False
        repository = Repository(root)
        if repository._git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            return False
        # Anything deadwax would not have left: another branch, another
        # deadwax.branch, or a .gitignore it did not write, is somebody's repo.
        if repository._git("symbolic-ref", "--quiet", "--short", "HEAD", check=False) != (
            DATA_BRANCH
        ):
            return False
        if repository._git("config", "--get", BRANCH_KEY, check=False) not in ("", DATA_BRANCH):
            return False
        ignore = home / ".gitignore"
        # A prefix of it, too: a run killed mid-write leaves the file cut short.
        if ignore.exists() and not DATA_GITIGNORE.startswith(ignore.read_text(encoding="utf-8")):
            return False
        return all(
            _is_own(entry) or entry.name in {".git", ".gitignore"} for entry in home.iterdir()
        )

    def _git(self, *args: str, check: bool = True) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(self.root), *args],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RefusedError(f"could not run git in {self.root}: {exc}") from exc
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise RefusedError(f"git {args[0]} failed in {self.root}: {detail}")
        return result.stdout.strip() if result.returncode == 0 else ""


def _is_own(entry: Path) -> bool:
    """One of deadwax's own paths, or the empty ``manifests/`` it makes."""
    if entry.name == "manifests" and entry.is_dir():
        return not any(entry.iterdir())
    return entry.name in OWN_PATHS


def in_the_way(home: Path) -> str:
    """What stops ``home`` being made a repo, what a new home may hold, and to move it.

    Built from :func:`_is_own` and :data:`OWN_PATHS`, the rule a refusal applies,
    so what it tells the owner cannot drift from what it checks. Ends mid-sentence,
    for the caller to say what to run once it is moved.
    """
    if not home.is_dir():
        return f"{home.resolve()} is not a directory. Make it one"
    names = sorted(entry.name for entry in home.iterdir() if not _is_own(entry))
    named = ", ".join(names[:NAMED_ENTRIES])
    if len(names) > NAMED_ENTRIES:
        named += f" and {len(names) - NAMED_ENTRIES} more"
    allowed = ", ".join(sorted(OWN_PATHS))
    return (
        f"In the way: {named}. A new home may hold only {allowed} and an empty manifests/. "
        f"Move {'it' if len(names) == 1 else 'them'} out of {home.resolve()}"
    )


def _refuse_foreign(found: Repository, target: Path, home: Path) -> Repository:
    """``found``, if its toplevel is the home itself; any other repo is somebody else's.

    A home inside a dotfiles repo would otherwise have its listening history
    committed into, and pushed with, that repo; a flag naming a manifest in some
    other checkout would do the same to that one.
    """
    resolved, root = home.resolve(), found.root.resolve()
    if root == resolved:
        return found
    advice = (
        "Point DEADWAX_HOME at a directory outside any repo, or run 'deadwax init' to "
        "set up a new home"
        if resolved.is_relative_to(root)
        else f"Set DEADWAX_HOME={root} to work on that checkout's manifests"
    )
    raise ForeignRepositoryError(
        f"{target} is in the git repo at {found.root}, not in DEADWAX_HOME ({resolved}), "
        "and deadwax never commits into another repo: the data repo must be "
        f"DEADWAX_HOME itself. {advice}"
    )


def _within(path: Path, home: Path) -> bool:
    return path.resolve().is_relative_to(home.resolve())


@contextmanager
def _init_lock(home: Path) -> Generator[None]:
    with (home / INIT_LOCK_NAME).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
