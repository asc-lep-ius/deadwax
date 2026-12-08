"""The contract between the CLI shell and the module packages.

Each module owns a ``cli`` submodule exporting a single ``COMMAND``. The shell
in :mod:`deadwax.cli` knows nothing about any module beyond this dataclass, so
adding module logic never means editing the argument-parsing shell.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

#: A run that did what was asked, and one that reported why it could not.
EXIT_OK = 0
EXIT_FAILURE = 1

#: Exit code for a subcommand whose module has no implementation yet. Not 2:
#: argparse already spends that on usage errors, and a scheduler must be able
#: to tell "not built yet" from "you typed the subcommand wrong".
EXIT_NOT_IMPLEMENTED = 3


@dataclass(frozen=True)
class Command:
    """One ``deadwax <name>`` subcommand, supplied by the module that owns it."""

    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]
    #: The ``deadwax.toml`` switches this invocation needs, from its parsed
    #: arguments. The core needs none; the shell refuses before ``run`` when
    #: one is off, so a switched-off module is never imported.
    features: Callable[[argparse.Namespace], frozenset[str]] = field(default=lambda _: frozenset())
