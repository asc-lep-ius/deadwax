"""Where the documentation lives: one base URL, and every page a help string names.

Every docs URL in ``src/`` is built here from :data:`DOCS_URL`, and the comments
in ``compose.yaml``, ``secrets/.env.example`` and the phone's shortcut name the
same pages, so the docs site (#140) has one list of paths it must serve. The
base is the public account's GitHub Pages site, asc-lep-ius.github.io/deadwax/.
"""

from __future__ import annotations

DOCS_URL = "https://asc-lep-ius.github.io/deadwax/"


def page(path: str) -> str:
    """The URL of one docs page, ``path`` relative to :data:`DOCS_URL`."""
    return f"{DOCS_URL}{path}"


#: Setting up a home with ``deadwax init``, ``--answers`` included.
SETUP = page("setup/")
#: Adding songs and playlists from the phone: ``request --serve``, its loopback rule,
#: the owner's identity and pairing.
PHONE = page("phone/")
#: The phone's shortcut, prompt by prompt.
SHORTCUT = page("phone/shortcut/")
#: Deleting a song from the phone through the Delete playlist.
DELETING = page("sync/deleting/")

#: Every feature: what it does, what to know, how to set it up and change it.
FEATURES = page("features/")
#: How acquire treats YouTube, and what to do when it pauses.
YOUTUBE = page("youtube/")
#: What ``deadwax doctor`` checks, and what to do when something is wrong.
TROUBLESHOOTING = page("troubleshooting/")

#: Every page above: what the docs site must serve, and what a test checks each
#: docs URL in the tree against.
PAGES: tuple[str, ...] = (
    SETUP,
    PHONE,
    SHORTCUT,
    DELETING,
    FEATURES,
    YOUTUBE,
    TROUBLESHOOTING,
)
