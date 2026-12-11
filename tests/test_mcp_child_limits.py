"""Issue #32: reviewed local MCP servers run under OS resource limits."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from max_core.mcp_child_limits import ChildLimits, limits_for, main, wrapped_command
from max_core.mcp_stdio import StdioMCPConnection, stdio_parameters

posix_only = pytest.mark.skipif(os.name == "nt", reason="setrlimit is POSIX-only")


def test_limits_depend_on_persistence_and_owner_memory_setting() -> None:
    one_shot = limits_for(False, {})
    assert one_shot.cpu_seconds == 120 and one_shot.memory_mb is None
    assert limits_for(True, {}).cpu_seconds is None  # long-lived browsers etc.
    assert limits_for(False, {"MAX_MCP_CHILD_MEMORY_MB": "1024"}).memory_mb == 1024
    assert limits_for(False, {"MAX_MCP_CHILD_MEMORY_MB": "1"}).memory_mb == 256
    assert limits_for(False, {"MAX_MCP_CHILD_MEMORY_MB": "lots"}).memory_mb is None


def test_limits_round_trip_and_reject_tampering() -> None:
    limits = ChildLimits(60, 512, 2048)
    assert ChildLimits.decode(limits.encode()) == limits
    for bad in ('{"cpu":-1,"nofile":512,"mem":null}', '{"cpu":1,"nofile":3,"mem":null}'):
        with pytest.raises(ValueError):
            ChildLimits.decode(bad)


@posix_only
def test_stdio_parameters_wrap_the_exact_reviewed_command() -> None:
    server = str(Path(sys.executable).resolve())
    conn = StdioMCPConnection("fixture", server, ("-c", "pass"))
    params = stdio_parameters(conn, env_source={"PATH": "/bin", "SECRET": "x"})
    assert params.command == sys.executable
    assert params.args[:3] == ["-I", "-m", "max_core.mcp_child_limits"]
    assert params.args[4:] == ["--", server, "-c", "pass"]
    assert params.env == {"PATH": "/bin"}


def test_windows_launches_directly() -> None:
    import max_core.mcp_child_limits as module

    original = module.os.name
    try:
        module.os.name = "nt"  # type: ignore[misc]
        assert wrapped_command("C:\\srv.exe", ("a",), limits_for(False, {})) == (
            "C:\\srv.exe",
            ["a"],
        )
    finally:
        module.os.name = original  # type: ignore[misc]


@posix_only
def test_child_really_runs_under_the_limits() -> None:
    probe = (
        "import resource as r;"
        "print(r.getrlimit(r.RLIMIT_CORE)[0], r.getrlimit(r.RLIMIT_NOFILE)[0],"
        " r.getrlimit(r.RLIMIT_CPU)[0], r.getrlimit(r.RLIMIT_AS)[0])"
    )
    command, args = wrapped_command(
        str(Path(sys.executable).resolve()), ("-c", probe), ChildLimits(30, 256, 4096)
    )
    out = subprocess.run([command, *args], capture_output=True, text=True, timeout=30, check=True)
    assert out.stdout.split() == ["0", "256", "30", str(4096 * 1024 * 1024)]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ['{"cpu":1,"nofile":64,"mem":null}', "x", "/bin/true"],
        ['{"cpu":1,"nofile":64,"mem":null}', "--", "relative/server"],
        ["not json", "--", "/bin/true"],
    ],
)
def test_launcher_fails_closed_without_starting_the_server(argv: list[str]) -> None:
    assert main(argv) in {2, 3}
