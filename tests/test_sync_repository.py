"""Where the sync may commit, and what it leaves behind when it may not.

The acceptance tests cover the three refusals the issue names. These are the
ones around them: a checkout whose default branch cannot be told, a detached
HEAD, no checkout at all, a commit that fails after the manifest was written,
and a state file nobody can read.
"""

from __future__ import annotations

import dataclasses
import fcntl
import logging
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import TEST_CONTACT, contents, git
from fake_navidrome import (
    OWNER,
    PASSWORD,
    SMOKESTACK,
    SMOKESTACK_KEY,
    SO_WHAT,
    SO_WHAT_KEY,
    TOMORROW,
    TOMORROW_KEY,
    URL,
)
from request_phone import OWNER_LOGIN, TOKEN_LINE
from test_request_acceptance import ADD_TEARDROP
from test_request_server import request_command
from test_sync_acceptance import keys
from test_sync_lifecycle import watch_once
from test_sync_watch import start_watching

from deadwax.acquire.watch import Checkout, CheckoutError
from deadwax.cli import main
from deadwax.command import EXIT_FAILURE, EXIT_OK
from deadwax.resolve import runner as resolve_runner
from deadwax.snapshot import manifest
from deadwax.snapshot.manifest import Manifest, Track
from deadwax.sync.repository import (
    DATA_GITIGNORE,
    LOCK_NAME,
    OWN_PATHS,
    RefusedError,
    Repository,
    in_the_way,
)

if TYPE_CHECKING:
    from conftest import SyncRun
    from request_phone import Phone


def chill(*keys: str) -> Manifest:
    tracks = tuple(
        Track(
            position=position,
            isrc=key,
            spotify_id=None,
            title=key,
            artists=("Somebody",),
            album=None,
            album_artist=None,
            duration_ms=200_000,
            added_at=None,
        )
        for position, key in enumerate(keys)
    )
    return Manifest(name="chill", spotify_id=None, owner=None, snapshot_id=None, tracks=tracks)


def test_an_unknown_default_branch_is_refused_rather_than_guessed(checkout: Path) -> None:
    git(checkout, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")

    with pytest.raises(RefusedError, match="git remote set-head origin -a"):
        Repository(checkout).check_can_commit(checkout / "manifests" / "chill.json")


def test_a_detached_head_is_refused(checkout: Path) -> None:
    git(checkout, "switch", "--quiet", "--detach", "HEAD")

    with pytest.raises(RefusedError, match="on a detached HEAD"):
        Repository(checkout).check_can_commit(checkout / "manifests" / "chill.json")


def test_a_manifest_outside_any_checkout_and_outside_the_home_is_refused(
    tmp_path: Path, bare_git: None
) -> None:
    (tmp_path / "home").mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    with pytest.raises(RefusedError, match="not inside a git checkout"):
        Repository.for_home(tmp_path / "home", elsewhere / "chill.json")

    assert not (tmp_path / "home" / ".git").exists()


def test_the_checkout_is_found_from_the_manifest(checkout: Path) -> None:
    found = Repository.for_home(checkout, checkout / "manifests" / "chill.json")

    assert found.root == checkout


def test_a_commit_that_fails_leaves_the_manifest_as_it_was(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Otherwise the next run would refuse to start over an uncommitted manifest."""
    path = sync_run.commit_manifest("chill", chill(SMOKESTACK_KEY, TOMORROW_KEY))
    assert sync_run() == EXIT_OK
    playlist_id = sync_run.server.find("deadwax:chill").id
    # A stale lock from a crashed git: the checks before the pull read the
    # index and pass, and the commit itself is what fails. (A failing hook
    # would say the same, but /tmp is mounted noexec here and hooks never run.)
    lock = sync_run.root / ".git" / "index.lock"
    lock.touch()
    before = path.read_bytes()

    sync_run.server.edit(playlist_id, [TOMORROW, SMOKESTACK])
    assert sync_run() == EXIT_FAILURE

    assert "index.lock" in caplog.text
    assert path.read_bytes() == before

    lock.unlink()
    assert git(sync_run.root, "status", "--porcelain") == ""
    assert sync_run() == EXIT_OK
    assert sync_run.commits()[0] == "chore(manifests): chill +0 -0 from navidrome"


def test_an_unreadable_state_file_stops_the_run_before_anything_is_pushed(
    sync_run: SyncRun, caplog: pytest.LogCaptureFixture
) -> None:
    """Treating it as empty would make every pushed song look added, or every row new."""
    sync_run.commit_manifest("chill", chill(SMOKESTACK_KEY))
    sync_run.state_dir.mkdir(parents=True)
    (sync_run.state_dir / "chill.json").write_text('{"pushed": "not a list"}')

    assert sync_run() == EXIT_FAILURE

    assert "is not a sync state file this version of deadwax reads" in caplog.text
    assert sync_run.server.writes == []


def test_the_manifest_lock_keeps_out_a_second_holder_until_released(checkout: Path) -> None:
    """``request`` and ``sync`` run as two processes; each opens the lock file anew."""
    lock_file = checkout / ".git" / LOCK_NAME

    with (
        Repository(checkout).lock(),
        lock_file.open("a") as other,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    with lock_file.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_the_manifest_lock_is_no_change_to_the_checkout(checkout: Path) -> None:
    with Repository(checkout).lock():
        pass

    assert git(checkout, "status", "--porcelain") == ""


# --- #125: deadwax keeps its own data repo -------------------------------------


@pytest.fixture
def bare_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Git as a fresh box has it: no identity, no global or system config at all."""
    for variable in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # tmp_path is not inside a work tree; stop git looking above it in case it were.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def empty_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bare_git: None) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("DEADWAX_HOME", str(home))
    return home


def files_in(root: Path, commit: str) -> list[str]:
    return git(root, "show", "--name-only", "--format=", commit).splitlines()


def test_an_empty_home_becomes_a_repo_on_the_first_commit(
    sync_run: SyncRun, empty_home: Path
) -> None:
    """Scenario: An empty home becomes a repo on the first commit."""
    env_file = empty_home / "secrets" / ".env"
    env_file.parent.mkdir()
    env_file.write_bytes(sync_run.env_file.read_bytes())
    env_file.chmod(0o600)
    run = dataclasses.replace(
        sync_run, root=empty_home, env_file=env_file, state_dir=empty_home / "cache" / "sync"
    )
    run.server.create("Late bus", [SO_WHAT])

    assert watch_once(run) == EXIT_OK

    assert git(empty_home, "rev-parse", "--show-toplevel") == str(empty_home)
    assert git(empty_home, "symbolic-ref", "--short", "HEAD") == "main"
    assert git(empty_home, "config", "--get", "deadwax.branch") == "main"
    first, second = git(empty_home, "rev-list", "--reverse", "HEAD").splitlines()
    assert files_in(empty_home, first) == [".gitignore"]
    assert files_in(empty_home, second) == ["manifests/late-bus.json"]
    assert git(empty_home, "remote") == ""
    assert keys(run, "late-bus") == [SO_WHAT_KEY]
    # secrets/ and cache/ were there first and are never committed.
    assert git(empty_home, "status", "--porcelain") == ""


def test_the_data_repo_ignores_everything_that_is_not_a_decision(empty_home: Path) -> None:
    Repository.for_home(empty_home)

    ignored = (empty_home / ".gitignore").read_text().split()
    assert ignored == [
        "cache/",
        "secrets/",
        "cookies/",
        "exports/",
        "*.log",
        "unmatched.csv",
        "versions.csv",
        ".deadwax-init.lock",
    ]
    assert (empty_home / "manifests").is_dir()
    assert git(empty_home, "show", "HEAD:.gitignore") + "\n" == DATA_GITIGNORE


def test_an_identity_git_already_has_is_not_overridden(
    empty_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Somebody\n\temail = somebody@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    Repository.for_home(empty_home)

    assert git(empty_home, "log", "--format=%an <%ae>") == "Somebody <somebody@example.invalid>"
    local = git(empty_home, "config", "--local", "--list").splitlines()
    assert not [line for line in local if line.startswith("user.")]


def test_a_home_holding_only_deadwaxs_own_paths_is_still_empty(empty_home: Path) -> None:
    for name in ("cache", "secrets"):
        (empty_home / name).mkdir()
    (empty_home / "deadwax.toml").write_text("")
    (empty_home / ".deadwax-init.lock").write_text("")

    repository = Repository.for_home(empty_home)

    assert repository.root == empty_home
    assert files_in(empty_home, "HEAD") == [".gitignore"]


def test_a_home_with_anything_else_in_it_is_never_initialised(empty_home: Path) -> None:
    (empty_home / "notes.txt").write_text("mine\n")

    with pytest.raises(RefusedError, match="deadwax init"):
        Repository.for_home(empty_home, empty_home / "manifests")

    assert sorted(path.name for path in empty_home.iterdir()) == ["notes.txt"]


def test_a_home_holding_only_the_users_own_gitignore_is_never_initialised(
    empty_home: Path,
) -> None:
    (empty_home / ".gitignore").write_text("*.bak\n")

    with pytest.raises(RefusedError, match="holds other files"):
        Repository.for_home(empty_home)

    assert sorted(path.name for path in empty_home.iterdir()) == [".gitignore"]
    assert (empty_home / ".gitignore").read_text() == "*.bak\n"


def test_a_refused_home_names_what_is_in_the_way(empty_home: Path) -> None:
    """The refusal of a command that is not init names the entries as init's does (#285)."""
    (empty_home / "exports").mkdir()
    (empty_home / "secrets").mkdir()
    (empty_home / "manifests").mkdir()
    (empty_home / "answers.toml").write_text("spotify = false\n")
    before = contents(empty_home)

    with pytest.raises(RefusedError) as refusal:
        Repository.for_home(empty_home, empty_home / "manifests")

    message = str(refusal.value)
    assert "In the way: answers.toml." in message
    assert (
        "A new home may hold only .deadwax-init.lock, cache, deadwax.toml, exports, secrets "
        "and an empty manifests/." in message
    )
    assert f"Move it out of {empty_home.resolve()}, then run the command again" in message
    assert contents(empty_home) == before


def test_a_refused_home_counts_what_it_does_not_name(empty_home: Path) -> None:
    for number in range(12):
        (empty_home / f"notes-{number:02}.txt").write_text("mine\n")
    before = contents(empty_home)

    with pytest.raises(RefusedError) as refusal:
        Repository.for_home(empty_home)

    named = ", ".join(f"notes-{number:02}.txt" for number in range(5))
    assert f"In the way: {named} and 7 more." in str(refusal.value)
    assert contents(empty_home) == before


def test_what_a_home_may_hold_follows_the_rule_it_is_checked_by(
    empty_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list the owner is told is OWN_PATHS itself, never a copy of it."""
    monkeypatch.setattr("deadwax.sync.repository.OWN_PATHS", OWN_PATHS | {"answers.toml"})
    (empty_home / "answers.toml").write_text("spotify = false\n")
    (empty_home / "notes.txt").write_text("mine\n")

    message = in_the_way(empty_home)

    assert "In the way: notes.txt." in message
    assert "may hold only .deadwax-init.lock, answers.toml, cache, deadwax.toml" in message


@pytest.mark.parametrize("named", [False, True])
def test_a_repo_the_user_made_without_a_commit_is_used_as_it_is(
    empty_home: Path, named: bool
) -> None:
    """Never mistaken for a first run deadwax left unfinished, and never rewritten."""
    git(empty_home, "init", "--quiet", "--initial-branch", "master")
    if named:
        git(empty_home, "config", "deadwax.branch", "master")

    repository = Repository.for_home(empty_home, empty_home / "manifests")

    assert repository.root == empty_home
    assert not (empty_home / ".gitignore").exists()
    assert git(empty_home, "rev-list", "--all") == ""
    local = git(empty_home, "config", "--local", "--list").splitlines()
    assert [line for line in local if line.startswith("deadwax.")] == (
        ["deadwax.branch=master"] if named else []
    )
    if not named:
        with pytest.raises(RefusedError, match="git config deadwax.branch <branch>"):
            repository.check_branch()


def test_a_repo_a_crash_left_without_a_commit_is_finished(empty_home: Path) -> None:
    git(empty_home, "init", "--quiet", "--initial-branch", "main")
    (empty_home / "manifests").mkdir()

    repository = Repository.for_home(empty_home, empty_home / "manifests")

    assert repository.root == empty_home
    assert files_in(empty_home, "HEAD") == [".gitignore"]
    assert git(empty_home, "config", "--get", "deadwax.branch") == "main"


def test_a_second_first_run_finds_the_repo_the_first_made(empty_home: Path) -> None:
    Repository.for_home(empty_home)

    again = Repository.for_home(empty_home, empty_home / "manifests")

    assert again.root == empty_home
    assert len(git(empty_home, "rev-list", "HEAD").splitlines()) == 1


def test_a_first_run_that_loses_the_race_uses_the_repo_the_other_made(
    empty_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose starting sync, request and acquire at once on a fresh home."""
    looking = Repository._finished_checkout  # pyright: ignore[reportPrivateUsage]
    looks: list[None] = []

    def racing(target: Path, home: Path) -> Repository | None:
        if not looks:
            looks.append(None)
            # The other first run finishes between this one's look and its lock.
            Repository._create(home)  # pyright: ignore[reportPrivateUsage]
            return None
        return looking(target, home)

    monkeypatch.setattr(Repository, "_finished_checkout", staticmethod(racing))

    assert Repository.for_home(empty_home, empty_home / "manifests").root == empty_home
    assert len(git(empty_home, "rev-list", "HEAD").splitlines()) == 1


def test_a_first_run_killed_mid_gitignore_is_finished(empty_home: Path) -> None:
    git(empty_home, "init", "--quiet", "--initial-branch", "main")
    (empty_home / ".gitignore").write_text(DATA_GITIGNORE[:12])

    Repository.for_home(empty_home)

    assert git(empty_home, "show", "HEAD:.gitignore") + "\n" == DATA_GITIGNORE


def test_the_owners_deployment_checkout_is_unchanged(sync_run: SyncRun) -> None:
    """Scenario: The owner's deployment checkout is unchanged."""
    watching = start_watching(sync_run)
    playlist_id = watching.pushed("chill", chill(SMOKESTACK_KEY).tracks[0])
    sync_run.server.edit(playlist_id, [SMOKESTACK, TOMORROW])

    watching.round()

    assert sync_run.commits()[0] == "chore(manifests): chill +1 -0 from navidrome"
    assert git(sync_run.root, "symbolic-ref", "--short", "HEAD") == "master"
    local = git(sync_run.root, "config", "--local", "--list").splitlines()
    assert not [line for line in local if line.startswith("deadwax.")]
    assert not (sync_run.root / ".gitignore").exists()


def test_a_foreign_repo_without_a_remote_is_refused(sync_run: SyncRun) -> None:
    """Scenario: A foreign repo without a remote is refused."""
    path = sync_run.commit_manifest("chill", chill(SMOKESTACK_KEY))
    git(sync_run.root, "remote", "remove", "origin")
    playlist_id = sync_run.server.create("chill", [SMOKESTACK, TOMORROW])
    before = path.read_bytes()

    with pytest.raises(RefusedError, match="git config deadwax.branch <branch>"):
        Repository.for_home(sync_run.root, path).check_can_commit(path)
    assert sync_run() == EXIT_FAILURE

    assert path.read_bytes() == before
    assert sync_run.commits()[0] == "add chill"
    assert sync_run.server.entries(playlist_id) == [SMOKESTACK, TOMORROW]


def test_a_feature_branch_of_a_data_repo_is_still_refused(phone: Phone) -> None:
    """Scenario: A feature branch is still refused."""
    git(phone.root, "remote", "remove", "origin")
    git(phone.root, "config", "deadwax.branch", "main")
    git(phone.root, "switch", "--quiet", "--create", "experiment")
    before = (phone.manifests / "chill.json").read_bytes()

    answer = phone.post("/add", ADD_TEARDROP)

    assert answer.status == 503
    assert "not the default branch main" in answer.body["error"]
    assert (phone.manifests / "chill.json").read_bytes() == before


def test_acquires_watch_reads_a_freshly_made_repo(empty_home: Path) -> None:
    checkout = Checkout(empty_home / "manifests")

    assert checkout.root == empty_home
    assert checkout.head() == git(empty_home, "rev-parse", "HEAD")


def test_resolve_takes_the_lock_of_a_freshly_made_repo(empty_home: Path) -> None:
    Repository.for_home(empty_home)
    path = empty_home / "manifests" / "chill.json"
    manifest.write(path, chill(SMOKESTACK_KEY))

    repository = resolve_runner.repository_for([path])

    assert repository.root == empty_home
    with (
        repository.lock(),
        (empty_home / ".git" / LOCK_NAME).open("a") as other,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


# --- #141: deadwax uses only its own data repo ---------------------------------


@pytest.fixture
def nested_home(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """DEADWAX_HOME a subdirectory of a repo with a remote, its manifest committed there."""
    home = checkout / "homelab" / "deadwax"
    manifest.write(home / "manifests" / "chill.json", chill(SMOKESTACK_KEY))
    git(checkout, "add", "homelab")
    git(checkout, "commit", "--quiet", "--message", "dotfiles")
    monkeypatch.setenv("DEADWAX_HOME", str(home))
    return home


def commits_in(root: Path) -> list[str]:
    return git(root, "rev-list", "HEAD").splitlines()


def test_a_home_nested_inside_another_repo_is_refused(
    checkout: Path,
    nested_home: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: A home nested inside another repo is refused."""
    env_file = tmp_path / "request.env"
    env_file.write_text(
        f"REQUEST_OWNER_LOGIN={OWNER_LOGIN}\nMUSICBRAINZ_CONTACT={TEST_CONTACT}\n" + TOKEN_LINE
    )
    env_file.chmod(0o600)
    before = commits_in(checkout)
    caplog.set_level(logging.INFO)

    assert request_command(nested_home, env_file) == EXIT_FAILURE

    assert "the data repo must be DEADWAX_HOME itself" in caplog.text
    assert "serving" not in caplog.text
    assert commits_in(checkout) == before
    assert git(checkout, "status", "--porcelain") == ""
    assert not (nested_home / ".git").exists()
    assert not (checkout / ".git" / LOCK_NAME).exists()


def test_an_empty_home_inside_another_repo_is_not_made_a_repo(checkout: Path) -> None:
    home = checkout / "homelab" / "deadwax"
    home.mkdir(parents=True)

    with pytest.raises(RefusedError, match="must be DEADWAX_HOME itself"):
        Repository.for_home(home)

    assert list(home.iterdir()) == []


def test_a_checkout_a_flag_names_outside_the_home_is_refused(checkout: Path) -> None:
    """Toplevel equals the home, for a flag's manifest too: any other repo is foreign."""
    elsewhere = checkout.parent / "elsewhere"
    elsewhere.mkdir()

    with pytest.raises(RefusedError, match="must be DEADWAX_HOME itself"):
        Repository.for_home(elsewhere, checkout / "manifests" / "chill.json")

    assert not (checkout / ".git" / LOCK_NAME).exists()
    assert list(elsewhere.iterdir()) == []


def test_a_repo_inside_the_home_is_not_the_data_repo(empty_home: Path) -> None:
    (empty_home / "manifests").mkdir()
    git(empty_home / "manifests", "init", "--quiet", "--initial-branch", "main")

    with pytest.raises(RefusedError, match="must be DEADWAX_HOME itself"):
        Repository.for_home(empty_home, empty_home / "manifests")

    assert not (empty_home / ".git").exists()


def test_acquires_watch_refuses_a_nested_home(nested_home: Path) -> None:
    with pytest.raises(CheckoutError, match="must be DEADWAX_HOME itself"):
        Checkout(nested_home / "manifests")


def test_resolve_writes_nothing_into_a_repo_around_the_home(
    checkout: Path, nested_home: Path
) -> None:
    path = nested_home / "manifests" / "chill.json"
    before = path.read_bytes()

    with pytest.raises(RefusedError, match="must be DEADWAX_HOME itself"):
        resolve_runner.repository_for([path])

    assert path.read_bytes() == before
    assert not (checkout / ".git" / LOCK_NAME).exists()


def test_resolve_refuses_a_manifest_in_another_checkout(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlocked, its write could undo a row the other checkout's request just committed."""
    path = checkout / "manifests" / "chill.json"
    manifest.write(path, chill(SMOKESTACK_KEY))
    before = path.read_bytes()
    elsewhere = tmp_path / "dev"
    elsewhere.mkdir()
    monkeypatch.setenv("DEADWAX_HOME", str(elsewhere))

    with pytest.raises(RefusedError, match=f"Set DEADWAX_HOME={checkout}"):
        resolve_runner.repository_for([path])

    assert path.read_bytes() == before
    assert list(elsewhere.iterdir()) == []


def test_a_non_empty_home_is_never_made_a_repo_by_the_sync(
    empty_home: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: A non-empty directory is never turned into a repo."""
    (empty_home / "notes.txt").write_text("mine\n")
    (empty_home / "Downloads").mkdir()
    env_file = tmp_path / "navidrome.env"
    env_file.write_text(
        f"NAVIDROME_URL={URL}\nNAVIDROME_USER={OWNER}\nNAVIDROME_PASSWORD={PASSWORD}\n"
    )
    env_file.chmod(0o600)
    library = tmp_path / "library"
    library.mkdir()

    code = main(
        [
            "sync",
            "--watch",
            "--env-file",
            str(env_file),
            "--library",
            str(library),
            "--manifest-dir",
            str(empty_home / "manifests"),
        ]
    )

    assert code == EXIT_FAILURE
    assert "deadwax init" in caplog.text
    assert sorted(path.name for path in empty_home.iterdir()) == ["Downloads", "notes.txt"]


#: Each process waits for the start file, so all of them look at the home at once.
RACER = """\
import pathlib, sys, time
from deadwax.sync.repository import Repository
home, start = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
while not start.exists():
    time.sleep(0.001)
print(Repository.for_home(home, home / "manifests").root)
"""


def test_services_starting_together_make_one_repo(empty_home: Path, tmp_path: Path) -> None:
    """Scenario: Two services starting together create one repo."""
    start = tmp_path / "start"
    racers = [
        subprocess.Popen(
            [sys.executable, "-c", RACER, str(empty_home), str(start)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    start.touch()
    answers = [racer.communicate(timeout=60) for racer in racers]

    assert [err for _, err in answers] == [""] * len(racers)
    assert {Path(out.strip()) for out, _ in answers} == {empty_home}
    assert len(commits_in(empty_home)) == 1
    assert git(empty_home, "reflog", "--format=%gs").count("commit (initial)") == 1
