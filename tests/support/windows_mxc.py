"""Probe native MXC through the public launcher before selecting acceptance cases.

Only the runner's explicit unavailable-runtime diagnostic permits a skip.
Installation, policy, and workload failures remain test failures.
"""

from functools import cache, wraps
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from support.requirements import Requirement, case_insensitive_paths


def junction_volume(root: Path) -> Requirement:
    """The MXC fixture uses a directly mounted local volume and folded names."""
    import ctypes
    import re

    device = ctypes.create_unicode_buffer(32768)
    flags = ctypes.c_ulong()
    kernel32 = ctypes.windll.kernel32
    available = len(root.drive) == 2
    if available:
        if not kernel32.QueryDosDeviceW(root.drive, device, len(device)):
            raise ctypes.WinError()
        available = re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", device.value, re.I)
    if available:
        if not kernel32.GetVolumeInformationW(
            root.anchor, None, 0, None, None, ctypes.byref(flags), None, 0
        ):
            raise ctypes.WinError()
        available = flags.value & 0x80  # FILE_SUPPORTS_REPARSE_POINTS
    if not available:
        return Requirement(
            "junction volume",
            False,
            "requires a local disk volume supporting junctions",
        )
    return case_insensitive_paths(root)


@cache
def mxc_requirement(binary: Path, *, deny_paths: bool = False) -> Requirement:
    name = "native Windows MXC deny paths" if deny_paths else "native Windows MXC"
    with TemporaryDirectory(prefix="console MXC probe ") as temporary:
        root = Path(temporary)
        policy = []
        if deny_paths:
            (root / "denied.txt").touch()
            policy = ["-c", "sandbox.filesystem.deny=[denied.txt]"]
        result = subprocess.run(
            [
                binary,
                "sandbox",
                "--no-config",
                *policy,
                "--",
                sys.executable,
                "-I",
                "-c",
                "print('MXC probe executed')",
            ],
            cwd=root,
            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
            capture_output=True,
            text=True,
            timeout=30,
        )
    if result.returncode == 0:
        assert result.stdout.strip() == "MXC probe executed" and not result.stderr, (
            result
        )
        return Requirement(name, True, "")
    assert result.returncode == 1 and not result.stdout, result
    if deny_paths:
        assert result.stderr == (
            "MXC launcher: this Windows build cannot enforce native MXC deny paths\n"
        ), result
    else:
        assert "MXC is unavailable on this executor;" in result.stderr, result
    return Requirement(name, False, result.stderr.strip())


def requires_mxc(binary: Path):
    """Skip unavailable native execution; allow local runs to require coverage."""

    def decorate(test):
        @wraps(test)
        def run(*args, **kwargs):
            requirement = mxc_requirement(binary)
            if not requirement.available:
                if os.environ.get("MCP_CONSOLE_TEST_REQUIRE_MXC") == "1":
                    raise AssertionError(requirement.reason)
                raise unittest.SkipTest(requirement.reason)
            return test(*args, **kwargs)

        return run

    return decorate
