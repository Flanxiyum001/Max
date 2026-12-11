"""Turn a written reply into text a voice should read aloud.

Speech engines read symbols literally: '**' becomes "asterisk", a lone '.'
becomes "full stop", URLs are spelled out. This keeps the words and the
natural pauses, and drops the markup.
"""

from __future__ import annotations

import re

from max_core.gateway.privacy_guard import SPOKEN_PLACEHOLDER, redact_high_confidence_secrets

_CODE_BLOCK = re.compile(r"```.*?(```|$)", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]{0,80})`")
_LINK = re.compile(r"\[([^\]]{1,200})\]\((?:[^)\s]{1,2000})\)")
_URL = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_BULLET = re.compile(r"^\s*(?:[-*+•▪◦]|\d{1,3}[.)])\s+", re.M)
_QUOTE = re.compile(r"^\s*>\s?", re.M)
_EMPHASIS = re.compile(r"(\*{1,3}|_{2,3}|~~)(?=\S)(.+?)(?<=\S)\1")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}.*$", re.M)
_EMOJI = re.compile("[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f900-\U0001f9ff️‍]")
_SYMBOLS = re.compile(r"[*_#`~|<>\[\]{}\\^=]+")
_DOTS = re.compile(r"(?:\.\s*){2,}|…")
_REPEAT_PUNCT = re.compile(r"([!?,;:])(?:\s*[!?.,;:])+")
_SPACE_BEFORE = re.compile(r"\s+([.,!?;:])")
_ORPHAN_PUNCT = re.compile(r"(^|[.!?]\s)\s*[.,;:]+\s*")
_DASH = re.compile(r"\s+[-–—]+\s+")


def speakable(text: str) -> str:
    """Plain, speakable sentences; empty when nothing is left to say."""
    if not isinstance(text, str):
        return ""
    # Never read a credential aloud (room, recordings, cloud voices); issue #41.
    out, _ = redact_high_confidence_secrets(text, f" {SPOKEN_PLACEHOLDER}. ")
    out = _CODE_BLOCK.sub(" I've put the code on screen. ", out)
    out = _LINK.sub(r"\1", out)
    out = _URL.sub("the link on screen", out)
    out = _INLINE_CODE.sub(r"\1", out)
    out = _TABLE_RULE.sub("", out)
    out = _HEADING.sub("", out)
    out = _QUOTE.sub("", out)
    out = _BULLET.sub("", out)
    for _ in range(2):
        out = _EMPHASIS.sub(r"\2", out)
    out = _EMOJI.sub("", out)
    out = _SYMBOLS.sub(" ", out)
    out = _DASH.sub(", ", out)
    out = _DOTS.sub(". ", out)
    # Each line becomes its own sentence so list items get a pause, not a symbol.
    lines = [line.strip() for line in out.splitlines()]
    out = " ".join(line if line[-1] in ".!?,;:" else line + "." for line in lines if line)
    out = _REPEAT_PUNCT.sub(r"\1", out)
    out = _SPACE_BEFORE.sub(r"\1", out)
    out = re.sub(r"\.{2,}", ".", out)
    out = _ORPHAN_PUNCT.sub(r"\1", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    out = out.lstrip(".,;: ")
    return out if re.search(r"[A-Za-z0-9]", out) else ""


__all__ = ["speakable"]
