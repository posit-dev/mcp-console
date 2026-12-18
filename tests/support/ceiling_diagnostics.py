"""Preparation errors shared by the MCP transcript and Windows MXC suites."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from support.client import McpClient
from support.records import Transcript


def unresolvable_ceiling_paths(binary: Path) -> Transcript:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "private-not-a-directory").write_text("fixture", encoding="utf-8")
        ceiling = {
            "filesystem": {"deny": ["ordinary", "private-not-a-directory/child"]}
        }
        (root / "ceiling.json").write_text(json.dumps(ceiling), encoding="utf-8")
        with McpClient(
            binary,
            (
                "serve",
                "--no-config",
                "--sandbox-permission-ceiling",
                "ceiling.json",
                "-c",
                "languages=[python]",
                "-c",
                "python=" + json.dumps(sys.executable),
                "-c",
                "cache.directory=cache",
                "-c",
                "sandbox.network=restricted",
                "-c",
                "resolver.sandbox.network=restricted",
            ),
            os.environ | {"MCP_CONSOLE_HOME": str(root / "console-home")},
            root,
            recording_receipts=False,
        ) as client:
            # Preparation starts at connection. Inspect its terminal error without
            # racing a cell submission against startup diagnostics.
            message = client.startup_error()
            transcript, stderr = client.finish_with_standard_error(
                expected_exit_status=1
            )
            assert "private-not-a-directory" not in message + stderr, (message, stderr)
            diagnostic = "filesystem.deny[1]: a path component is not a directory"
            assert diagnostic in (stderr if os.name == "nt" else message), (
                message,
                stderr,
            )
            transcript.append({"stderr": stderr})
            return transcript
