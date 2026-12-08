"""``python -m deadwax``. The console script enters at :func:`deadwax.cli.main`."""

from __future__ import annotations

import sys

from deadwax.cli import main

if __name__ == "__main__":
    sys.exit(main())
