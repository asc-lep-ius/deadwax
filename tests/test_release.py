"""The public release (#136): its tag check, its image check, and the wording of
what it publishes.

The workflows themselves run only on the public repo; the private CI lints them
with actionlint. These hold the two scripts the release stops on, and the
metadata the publishing memo's wording rules 1, 5, 10, 11 and 17 govern.
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
WORKFLOWS = ROOT / ".github" / "workflows"
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")

#: Rule 17's words, refused in keywords, classifiers and image labels; rule 1's
#: "downloader" and rule 10's legal claims, refused in a description.
REFUSED_KEYWORDS = ("youtube-downloader", "spotify-downloader", "mp3", "music-download")
REFUSED_IN_DESCRIPTION = ("downloader", "ripper", "legal", "fair use", "dmca", "compliant")
SERVICES = ("youtube", "spotify", "deezer")


def write_project(root: Path, version: str, package_version: str | None = None) -> Path:
    """A pyproject.toml at ``version`` beside a package whose __version__ agrees, or not."""
    pyproject = root / "pyproject.toml"
    pyproject.write_text(f'[project]\nversion = "{version}"\n', encoding="utf-8")
    package = root / "src" / "deadwax"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        f'__version__ = "{package_version or version}"\n', encoding="utf-8"
    )
    return pyproject


def check_tag(tag: str, pyproject: Path | None = None, changelog: Path | None = None):
    # The script runs python3, which GitHub's runners have on PATH. The test
    # interpreter's own directory stands in for that: CI's image keeps python3 in
    # /usr/local/bin, outside a bare /usr/bin:/bin.
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin"}
    if pyproject is not None:
        env["DEADWAX_PYPROJECT"] = str(pyproject)
    if changelog is not None:
        env["DEADWAX_CHANGELOG"] = str(changelog)
    return subprocess.run(
        [str(SCRIPTS / "check-tag-version.sh"), tag],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_the_tag_for_pyprojects_version_passes_and_names_its_tags() -> None:
    """Whatever the tree says: 0.1.0 on master, 0.1.0rc1 on the rc walk's branch."""
    done = check_tag(f"v{PROJECT['version']}")
    prerelease = re.search(r"(a|b|rc)\d+$", PROJECT["version"]) is not None

    assert done.returncode == 0, done.stderr
    assert f"version={PROJECT['version']}" in done.stdout.splitlines()
    assert f"prerelease={str(prerelease).lower()}" in done.stdout.splitlines()


def test_a_tag_naming_another_version_fails_naming_both(tmp_path: Path) -> None:
    pyproject = write_project(tmp_path, "0.1.0")

    done = check_tag("v0.1.1", pyproject)

    assert done.returncode != 0
    assert "0.1.1" in done.stderr
    assert "0.1.0" in done.stderr


def test_a_package_version_other_than_pyprojects_fails_naming_both(tmp_path: Path) -> None:
    pyproject = write_project(tmp_path, "0.0.1rc1", package_version="0.1.0")

    done = check_tag("v0.0.1-rc1", pyproject, tmp_path / "no-changelog.md")

    assert done.returncode != 0
    assert "__version__ is 0.1.0" in done.stderr
    assert "0.0.1rc1" in done.stderr


def test_the_packages_version_is_pyprojects() -> None:
    from deadwax import __version__

    assert __version__ == PROJECT["version"]


def test_an_rc_tag_names_the_pep_440_pre_release(tmp_path: Path) -> None:
    pyproject = write_project(tmp_path, "0.0.1rc1")

    done = check_tag("v0.0.1-rc1", pyproject, tmp_path / "no-changelog.md")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["version=0.0.1rc1", "prerelease=true", "minor=0.0"]


def test_a_final_release_without_its_changelog_section_fails(tmp_path: Path) -> None:
    pyproject = write_project(tmp_path, "0.2.0")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [0.2.0-rc1]\n\n## [0.1.0]\n", encoding="utf-8")

    done = check_tag("v0.2.0", pyproject, changelog)

    assert done.returncode != 0
    assert "CHANGELOG.md has no `## [0.2.0]` section" in done.stderr


def image_listing(tmp_path: Path, members: list[str]) -> Path:
    """A fake ``docker`` on PATH whose export is a tarball holding ``members``."""
    archive = tmp_path / "export.tar"
    with tarfile.open(archive, "w") as tar:
        for name in members:
            info = tarfile.TarInfo(name)
            tar.addfile(info, io.BytesIO(b""))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  create) echo container ;;\n"
        f'  export) cat "{archive}" ;;\n'
        "  rm) ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    return bin_dir


def check_image(bin_dir: Path, image: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPTS / "check-image-tools.sh"), image],
        capture_output=True,
        text=True,
        # By its interpreter, since the temporary directory may be mounted noexec.
        env={"PATH": "/usr/bin:/bin", "DEADWAX_DOCKER": f"sh {bin_dir / 'docker'}"},
        check=False,
    )


@pytest.mark.parametrize(
    ("member", "tool"),
    [
        ("opt/deadwax/bin/yt-dlp", "yt-dlp"),
        ("opt/deadwax/lib/python3.12/site-packages/yt_dlp/__init__.py", "yt-dlp"),
        (
            "opt/deadwax/lib/python3.12/site-packages/yt_dlp_ejs-0.3.dist-info/METADATA",
            "yt-dlp-ejs",
        ),
        ("opt/deadwax/lib/python3.12/site-packages/spotdl/__init__.py", "spotdl"),
        ("usr/local/bin/deno", "deno"),
    ],
)
def test_an_image_carrying_a_tool_fails_naming_the_tool_and_the_image(
    tmp_path: Path, member: str, tool: str
) -> None:
    bin_dir = image_listing(tmp_path, ["usr/bin/ffmpeg", member])

    done = check_image(bin_dir, "deadwax:release-check")

    assert done.returncode == 1
    assert f"deadwax:release-check ships {tool};" in done.stderr


def test_an_unbundled_image_passes(tmp_path: Path) -> None:
    bin_dir = image_listing(
        tmp_path,
        ["usr/bin/ffmpeg", "usr/local/share/deadwax/tools.lock", "opt/deadwax/bin/deadwax"],
    )

    done = check_image(bin_dir, "deadwax:release-check")

    assert done.returncode == 0, done.stderr


def image_description() -> str:
    found = re.search(r'org\.opencontainers\.image\.description="([^"]*)"', DOCKERFILE)
    assert found, "the Dockerfile has no OCI description"
    return found.group(1)


def test_the_package_description_is_an_archive_not_a_downloader() -> None:
    description = PROJECT["description"].lower()

    assert "playlist archive" in description
    assert "manifest" in description
    assert not [word for word in REFUSED_IN_DESCRIPTION if word in description]
    assert not [service for service in SERVICES if service in description]


def test_keywords_and_classifiers_name_no_downloader_and_no_service() -> None:
    published = [*PROJECT["keywords"], *PROJECT["classifiers"]]

    for entry in published:
        lowered = entry.lower()
        assert not [word for word in REFUSED_KEYWORDS if word in lowered], entry
        assert not [service for service in SERVICES if service in lowered], entry
        assert "download" not in lowered, entry


def test_the_image_description_calls_deadwax_a_playlist_archive() -> None:
    description = image_description().lower()

    assert "playlist archive" in description
    assert not [word for word in REFUSED_IN_DESCRIPTION if word in description]
    assert not [word for word in REFUSED_KEYWORDS if word in description]


def test_the_image_names_deno_and_yt_dlp_ejs_only_as_yt_dlps_needs() -> None:
    description = image_description()

    assert "deno and yt-dlp-ejs as yt-dlp needs" in description
    assert description.count("deno") == 1
    assert description.count("yt-dlp-ejs") == 1


def test_no_workflow_names_the_github_account() -> None:
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        # Joined, so this file does not trip the export's own placeholder scan.
        assert "GITHUB-" + "OWNER" not in text, workflow.name
        # An image path or a Pages URL is built from the repository's owner.
        assert not re.search(r"ghcr\.io/[A-Za-z0-9]", text), workflow.name
        assert not re.search(r"[A-Za-z0-9-]\.github\.io", text), workflow.name
        # rhysd's actionlint and google's crane are tools fetched, not accounts.
        assert not re.search(
            r"github\.com/(?!rhysd/|google/go-containerregistry/)[A-Za-z0-9-]+/", text
        ), workflow.name


def test_the_release_stores_no_token() -> None:
    release = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")

    assert re.findall(r"secrets\.([A-Z_]+)", release) == ["GITHUB_TOKEN"]
    assert "pypa/gh-action-pypi-publish" in release
    assert "id-token: write" in release
    assert "password:" in release  # the GHCR login, with GITHUB_TOKEN above


def test_only_the_distribution_is_named_deadwax_playlists() -> None:
    # PyPI's `deadwax` belongs to an unrelated project (#173): the distribution
    # takes the suffix, and the command and the import package keep the name.
    tool = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]

    assert PROJECT["name"] == "deadwax-playlists"
    assert PROJECT["scripts"] == {"deadwax": "deadwax.cli:main"}
    assert tool["hatch"]["build"]["targets"]["wheel"]["packages"] == ["src/deadwax"]
    assert 'name = "deadwax-playlists"' in (ROOT / "uv.lock").read_text(encoding="utf-8")


# The source image (#185): pushed by digest beside the images, every image
# checked against its SOURCES and compared with what was pushed, and nothing
# tagged until every leg is signed. The workflow runs only on the public repo,
# so it is read as text, job by job.

RELEASE = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
TAGGER = SCRIPTS / "release-tags.py"
FREE_DISK = (
    "sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /opt/hostedtoolcache/CodeQL"
)


def release_jobs() -> dict[str, str]:
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$", RELEASE.split("\njobs:\n", 1)[1])
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def steps(job: str) -> list[str]:
    return release_jobs()[job].split("\n      - ")[1:]


def step_index(job: str, needle: str) -> int:
    found = [i for i, step in enumerate(steps(job)) if needle in step]
    assert found, f"no step in {job} holds {needle!r}"
    return found[0]


def needs(job: str) -> set[str]:
    found = re.search(r"^    needs: \[([^\]]*)\]", release_jobs()[job], flags=re.MULTILINE)
    assert found, f"{job} needs nothing"
    return {name.strip() for name in found.group(1).split(",")}


def test_the_sources_job_builds_the_bundle_once_pushing_by_digest_and_keeping_its_sources() -> None:
    builds = [step for step in steps("sources") if "docker/build-push-action" in step]

    assert len(builds) == 1
    (build,) = builds
    assert "target: sources" in build
    assert "platforms: linux/amd64" in build
    assert re.search(r"type=image,[^\n]*push-by-digest=true,name-canonical=true,push=true", build)
    assert "type=local,dest=${{ runner.temp }}/sources" in build
    for label in ("image.source=", "image.revision=", "image.version="):
        assert label in build
    assert "type=gha,scope=books" in build and "type=gha,scope=base" in build
    assert needs("sources") == {"version", "image-check"}
    kept = steps("sources")[step_index("sources", "keep SOURCES")]
    assert 'cp "$bundle/SOURCES"' in kept and 'rm -rf "$bundle"' in kept
    upload = steps("sources")[step_index("sources", "name: sources-index")]
    assert "sources-index/SOURCES" in upload
    assert step_index("sources", "cosign sign") > step_index("sources", "id: push")


def test_nothing_is_pushed_with_a_tag() -> None:
    assert "push: true" not in RELEASE
    for job, body in release_jobs().items():
        for step in body.split("\n      - "):
            if "push=true" in step:
                assert "push-by-digest=true" in step, job
                assert "\n          tags:" not in step, job


@pytest.mark.parametrize("job", ["sources", "images"])
def test_the_pushing_jobs_free_disk_before_they_build(job: str) -> None:
    assert step_index(job, FREE_DISK) < step_index(job, "docker/build-push-action")
    assert "system prune" not in RELEASE


def test_each_leg_checks_its_sources_on_both_platforms_before_it_pushes() -> None:
    push = step_index("images", "id: push")
    amd64 = step_index("images", "source check, amd64")
    arm64_build = step_index("images", "build arm64 for the source check")
    arm64 = step_index("images", "source check, arm64")

    assert "sources" in needs("images")
    assert step_index("images", "name: sources-index") < amd64
    assert step_index("images", "check-image-tools.sh") < amd64
    assert amd64 < push and arm64_build < arm64 < push
    for at, image in ((amd64, "deadwax:release-check "), (arm64, "deadwax:release-check-arm64")):
        check = steps("images")[at]
        assert image in check
        assert "docker/copyleft.py" in check
        assert "sh docker/check-sources.sh" in check
        assert "sources-index/SOURCES" in check
    assert "--platform linux/arm64" in steps("images")[arm64]
    built = steps("images")[arm64_build]
    assert "platforms: linux/arm64" in built and "load: true" in built
    assert "scope=${{ matrix.target }}-arm64" in built


def test_each_image_names_its_source_image_in_annotations_and_a_label() -> None:
    push = steps("images")[step_index("images", "id: push")]
    named = "deadwax.sources=${{ steps.tags.outputs.image }}:${{ env.VERSION }}-sources"

    for where in ("index:", "manifest:", ""):
        assert re.search(rf"^            {re.escape(where + named)}$", push, flags=re.MULTILINE)


def test_the_pushed_layers_are_compared_with_the_checked_ones_before_signing() -> None:
    at = step_index("images", "id: compare")
    compare = steps("images")[at]

    assert step_index("images", "id: push") < at < step_index("images", "cosign sign")
    assert (
        "docker buildx imagetools inspect \"$IMAGE@$DIGEST\" --format '{{json .Image}}'" in compare
    )
    assert "docker image inspect --format '{{json .RootFS.Layers}}'" in compare
    assert "rootfs.diff_ids" in compare
    # One config for a single-platform push, a map by platform for an index.
    assert 'if has("rootfs")' in compare and ".[$p].rootfs.diff_ids" in compare
    assert "deadwax:release-check-arm64" in compare


def test_each_stage_is_recorded_under_a_name_of_its_own() -> None:
    uploads = [step for step in steps("images") if "actions/upload-artifact" in step]

    assert len(uploads) == len(("pushed", "compared", "signed"))
    for stage, upload in zip(("pushed", "compared", "signed"), uploads, strict=True):
        assert (
            f"name: state-${{{{ matrix.target }}}}-{stage}-${{{{ github.run_attempt }}}}" in upload
        )
        assert upload.startswith("if: always()")
    assert "overwrite" not in RELEASE


def test_the_tag_job_waits_for_every_leg_the_images_matrix_builds() -> None:
    # A target the matrix builds and LEGS leaves out would be signed and never tagged.
    targets = re.findall(
        r"^          - target: (\S+)$", release_jobs()["images"], flags=re.MULTILINE
    )
    legs = re.search(r"^      LEGS: (.+)$", release_jobs()["tag"], flags=re.MULTILINE)

    assert legs, "the tag job names no LEGS"
    assert legs.group(1).split() == targets == ["base", "books", "books-cuda"]


def test_only_the_tag_job_tags_and_pypi_waits_for_it() -> None:
    tag = release_jobs()["tag"]
    fetch = steps("tag")[step_index("tag", "fetch crane")]

    assert needs("tag") == {"version", "sources", "images"}
    assert "    if: always()" in tag
    assert "go-containerregistry" in fetch and "sha256sum -c -" in fetch
    assert re.search(r"CRANE_SHA256: [0-9a-f]{64}\n", tag)
    assert "release-tags.py tag" in tag
    assert "imagetools create" not in RELEASE
    assert "crane tag" not in RELEASE.replace(tag, "")
    assert "tag" in needs("pypi") and "images" not in needs("pypi")
    assert needs("docs") == needs("github-release") == {"version", "pypi"}


def test_the_rc_guards_stay_word_for_word() -> None:
    jobs = release_jobs()

    assert "if: needs.version.outputs.prerelease == 'false'" in jobs["docs"]
    assert "flags+=(--prerelease)" in jobs["github-release"]
    assert 'moving="rc${SUFFIX}"' in jobs["images"]


def test_notice_names_the_sources_tag_and_drops_the_same_build_claim() -> None:
    notice = " ".join((ROOT / "NOTICE").read_text(encoding="utf-8").split())

    assert "`<version>-sources`" in notice
    assert "`deadwax.sources`" in notice
    assert "from the same build" not in notice


SOURCES_DIGEST = "sha256:" + "5" * 64
DIGESTS = {"base": "sha256:" + "a" * 64, "books": "sha256:" + "b" * 64}
IMAGE = "ghcr.io/someone/deadwax"


def record(tmp_path: Path, target: str, stage: str, attempt: int = 1) -> None:
    digest = DIGESTS[target] if attempt == 1 else "sha256:" + str(attempt) * 64
    suffix = "" if target == "base" else f"-{target}"
    moving = "latest" if target == "base" else target
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            str(TAGGER),
            "record",
            stage,
            str(tmp_path / "states" / f"state-{target}-{stage}-{attempt}"),
        ],
        capture_output=True,
        text=True,
        env={
            "TARGET": target,
            "DIGEST": digest,
            "TAGS": f"{IMAGE}:0.1.0{suffix},{IMAGE}:0.1{suffix},{IMAGE}:{moving}",
            "GITHUB_RUN_ATTEMPT": str(attempt),
        },
        check=False,
    )
    assert done.returncode == 0, done.stderr


def fake_crane(tmp_path: Path, lie: str = "") -> Path:
    """A ``crane`` that keeps its tags in a file; ``lie`` names a tag it resolves wrongly."""
    registry = tmp_path / "registry"
    registry.touch()
    crane = tmp_path / "crane"
    crane.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path / "calls"}"\n'
        'case "$1" in\n'
        f'  tag) echo "$3 ${{2#*@}}" >> "{registry}" ;;\n'
        f'  digest) [ "${{2##*:}}" = "{lie}" ] && {{ echo sha256:{"0" * 64}; exit 0; }}\n'
        f'    awk -v t="${{2##*:}}" \'$1 == t {{ d = $2 }} END {{ print d }}\' "{registry}" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    return crane


def tag_release(tmp_path: Path, crane: Path, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "states").mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, "-I", str(TAGGER), "tag", str(tmp_path / "states")],
        capture_output=True,
        text=True,
        env={
            "IMAGE": IMAGE,
            "VERSION": "0.1.0",
            "SOURCES_DIGEST": SOURCES_DIGEST,
            "SOURCES_RESULT": "success",
            "IMAGES_RESULT": "success",
            "LEGS": "base books",
            # By its interpreter, since the temporary directory may be mounted noexec.
            "CRANE": f"sh {crane}",
            **env,
        },
        check=False,
    )


def crane_calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "calls"
    return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


def test_a_release_with_every_leg_signed_is_tagged_sources_first(tmp_path: Path) -> None:
    for target in DIGESTS:
        for stage in ("pushed", "compared", "signed"):
            record(tmp_path, target, stage)

    done = tag_release(tmp_path, fake_crane(tmp_path))

    assert done.returncode == 0, done.stderr
    tags = [call for call in crane_calls(tmp_path) if call.startswith("tag ")]
    assert tags[0] == f"tag {IMAGE}@{SOURCES_DIGEST} 0.1.0-sources"
    assert tags[1:] == [
        f"tag {IMAGE}@{DIGESTS['base']} 0.1.0",
        f"tag {IMAGE}@{DIGESTS['base']} 0.1",
        f"tag {IMAGE}@{DIGESTS['base']} latest",
        f"tag {IMAGE}@{DIGESTS['books']} 0.1.0-books",
        f"tag {IMAGE}@{DIGESTS['books']} 0.1-books",
        f"tag {IMAGE}@{DIGESTS['books']} books",
    ]
    # Each tag is read back after all are attached.
    assert sum(call.startswith("digest ") for call in crane_calls(tmp_path)) == len(tags)


def test_a_leg_not_signed_tags_nothing_and_names_every_digest_and_stage(tmp_path: Path) -> None:
    record(tmp_path, "base", "pushed")
    record(tmp_path, "base", "compared")

    done = tag_release(tmp_path, fake_crane(tmp_path), IMAGES_RESULT="failure")

    assert done.returncode == 1
    assert crane_calls(tmp_path) == []
    assert f"base: {DIGESTS['base']}, compared (attempt 1)" in done.stderr
    assert "books: no state" in done.stderr
    assert "to delete on GHCR" in done.stderr
    assert f"  {IMAGE}@{DIGESTS['base']}" in done.stderr


def test_a_failed_sources_job_tags_nothing_and_names_its_unsigned_digest(tmp_path: Path) -> None:
    done = tag_release(
        tmp_path, fake_crane(tmp_path), SOURCES_RESULT="failure", IMAGES_RESULT="skipped"
    )

    assert done.returncode == 1
    assert crane_calls(tmp_path) == []
    assert f"sources: {SOURCES_DIGEST}, job failure" in done.stderr
    assert f"  {IMAGE}@{SOURCES_DIGEST}" in done.stderr
    assert "base: no state" in done.stderr


def test_the_latest_attempt_of_a_leg_counts_over_an_earlier_one_that_got_further(
    tmp_path: Path,
) -> None:
    for target in DIGESTS:
        record(tmp_path, target, "signed")
    record(tmp_path, "books", "pushed", attempt=2)

    done = tag_release(tmp_path, fake_crane(tmp_path))

    assert done.returncode == 1
    assert crane_calls(tmp_path) == []
    assert f"books: sha256:{'2' * 64}, pushed (attempt 2)" in done.stderr


def test_a_tag_resolving_to_another_digest_fails_naming_it(tmp_path: Path) -> None:
    for target in DIGESTS:
        record(tmp_path, target, "signed")

    done = tag_release(tmp_path, fake_crane(tmp_path, lie="books"))

    assert done.returncode == 1
    assert (
        f"{IMAGE}:books names sha256:{'0' * 64}, not the signed {DIGESTS['books']}" in done.stderr
    )
