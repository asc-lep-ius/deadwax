"""Comments and fixture notes name the reference box, never the owner's machines (#165).

A measurement or a recording says where it was made as "the reference box
(GTX 1070)" or "a Navidrome 0.64.0 server". The export's deny-list scan
(#135, tools/tests) refuses the owner's machine names anywhere in the exported
tree, so this file keeps only what that scan cannot check: that the canary
still says what was measured.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_canary_still_says_what_was_measured_on_the_reference_box() -> None:
    canary = (ROOT / "src/deadwax/narrate/canary.py").read_text(encoding="utf-8")
    assert "reference box (GTX 1070) on 1.13.8: 2.05-2.08 for the digits" in canary
