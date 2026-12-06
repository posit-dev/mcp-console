"""Native preparation errors shared by the MCP transcript and Windows MXC suites."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from support.assertions import last_result_text
from support.client import McpClient
from support.records import Transcript


def unresolvable_ceiling_paths(binary: Path) -> Transcript:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "private-not-a-directory").write_text("fixture", encoding="utf-8")
        return rejected_preparation(
            binary,
            root,
            {"filesystem": {"deny": ["ordinary", "private-not-a-directory/child"]}},
            "filesystem.deny[1]: a path component is not a directory",
            ("private-not-a-directory",),
        )


def rejected_preparation(
    binary: Path,
    root: Path,
    ceiling: dict,
    diagnostic: str,
    private_values: tuple[str, ...],
) -> Transcript:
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
            "cache=host",
            "-c",
            "sandbox.network=restricted",
            "-c",
            "resolver.sandbox.network=restricted",
        ),
        os.environ | {"MCP_CONSOLE_HOME": str(root / "console-home")},
        root,
        recording_receipts=False,
    ) as client:
        client.initialize_and_list_tools()
        failure = client.send(python="1 + 1")
        assert failure.get("isError"), failure
        message = last_result_text(client)
        transcript, stderr = client.finish_with_standard_error(expected_exit_status=1)
        for private in private_values:
            assert private not in message and private not in stderr, (message, stderr)
        assert diagnostic in (stderr if os.name == "nt" else message), (
            message,
            stderr,
        )
        transcript.append({"stderr": stderr})
        return transcript
