"""Launch a reviewed local MCP server under OS resource limits (issue #32).

``stdio_parameters`` runs ``python -I -m max_core.mcp_child_limits <limits> --
<command> <args...>``. This module applies POSIX ``setrlimit`` caps to itself
and then ``exec``s the exact reviewed command, so the server process inherits
the limits and nothing else changes: same binary, same arguments, same
scrubbed environment.

Limits (all fixed by trusted host code, never by model output):

- core dumps off, so a crash can't write process memory to disk;
- open files capped (default 1024);
- total CPU seconds capped for one-shot servers (default 120 s). Persistent
  servers such as Playwright run for hours, so they get no CPU cap;
- address space capped only when ``MAX_MCP_CHILD_MEMORY_MB`` is set, because
  browsers reserve huge virtual ranges and a default cap would break them.

Windows has no ``setrlimit``: there the command is launched directly and the
existing whole-call deadline and output bounds are the only limits. Job-object
limits are a follow-up.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

ONE_SHOT_CPU_SECONDS = 120
OPEN_FILES = 1024
_MIN_MEMORY_MB = 256
_MAX_MEMORY_MB = 65536


@dataclass(frozen=True)
class ChildLimits:
    cpu_seconds: int | None
    open_files: int
    memory_mb: int | None

    def encode(self) -> str:
        return json.dumps(
            {"cpu": self.cpu_seconds, "nofile": self.open_files, "mem": self.memory_mb},
            separators=(",", ":"),
        )

    @staticmethod
    def decode(raw: str) -> ChildLimits:
        data = json.loads(raw)
        cpu, nofile, mem = data["cpu"], data["nofile"], data["mem"]
        for value in (cpu, mem):
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError("invalid_limit")
        if type(nofile) is not int or not 16 <= nofile <= 65536:
            raise ValueError("invalid_limit")
        return ChildLimits(cpu, nofile, mem)


def limits_for(persistent: bool, env: Mapping[str, str]) -> ChildLimits:
    memory: int | None = None
    raw = env.get("MAX_MCP_CHILD_MEMORY_MB", "").strip()
    if raw.isdigit():
        memory = min(max(int(raw), _MIN_MEMORY_MB), _MAX_MEMORY_MB)
    return ChildLimits(
        cpu_seconds=None if persistent else ONE_SHOT_CPU_SECONDS,
        open_files=OPEN_FILES,
        memory_mb=memory,
    )


def wrapped_command(
    command: str, args: Sequence[str], limits: ChildLimits
) -> tuple[str, list[str]]:
    """The (command, args) that run ``command`` under ``limits``; unchanged on Windows."""
    if os.name == "nt":
        return command, list(args)
    return sys.executable, [
        "-I",
        "-m",
        "max_core.mcp_child_limits",
        limits.encode(),
        "--",
        command,
        *args,
    ]


def _apply(limits: ChildLimits) -> None:
    import resource

    def cap(kind: int, value: int) -> None:
        _soft, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(kind, (value, value))

    cap(resource.RLIMIT_CORE, 0)
    cap(resource.RLIMIT_NOFILE, limits.open_files)
    if limits.cpu_seconds is not None:
        cap(resource.RLIMIT_CPU, limits.cpu_seconds)
    if limits.memory_mb is not None:
        cap(resource.RLIMIT_AS, limits.memory_mb * 1024 * 1024)


def main(argv: Sequence[str]) -> int:
    if len(argv) < 3 or argv[1] != "--" or not os.path.isabs(argv[2]):
        print("mcp_child_limits: bad arguments", file=sys.stderr)
        return 2
    try:
        limits = ChildLimits.decode(argv[0])
        _apply(limits)
    except (ValueError, KeyError, OSError):
        # Fail closed: never start the server without the requested limits.
        print("mcp_child_limits: could not apply limits", file=sys.stderr)
        return 3
    os.execv(argv[2], list(argv[2:]))
    return 4  # pragma: no cover - execv does not return


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
