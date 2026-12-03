from __future__ import annotations

import pytest

from max_core.voice.speakable import speakable


@pytest.mark.parametrize(
    ("raw", "spoken"),
    [
        ("Done, boss. YouTube is open in Chrome.", "Done, boss. YouTube is open in Chrome."),
        ("**Done!** It's *ready*.", "Done! It's ready."),
        ("## Today\n- Call mum\n- Gym at 6", "Today. Call mum. Gym at 6."),
        ("1. First\n2. Second", "First. Second."),
        ("See https://example.com/a?b=1 now.", "See the link on screen now."),
        ("Read [the docs](https://x.org).", "Read the docs."),
        ("Well... maybe…", "Well. maybe."),
        ("Great 🎉👍", "Great."),
        ("Run `git pull` first.", "Run git pull first."),
        ("Here:\n```python\nprint(1)\n```", "Here: I've put the code on screen."),
        ("Really?!?", "Really?"),
        (". . .", ""),
        ("Yes — on it.", "Yes, on it."),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "a b. 1 2."),
    ],
)
def test_speakable(raw: str, spoken: str) -> None:
    assert speakable(raw) == spoken
