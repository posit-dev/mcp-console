"""Captured network permissions for dependency preparation and replacement workers."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.python.test_without_r import (
    environment as python_only_environment,
)
from support.client import McpClient
from support.execution import SANDBOXED
from support.normalization import code, normalize_recording
from support.python import isolated_python
from support.records import Transcript
from support.requirements import SANDBOX, command, requires
from support.resolvers import probing_uv
from support.sandbox_configuration import http_origin_port
from support.suites import run_this_suite


@requires(SANDBOX, command("uv"), command("rustc"))
def test_retains_network_ceiling_in_preparation_and_replacement_workers(
    binary: Path,
) -> Transcript:
    from_file = restart_with_ceiling(binary, source="file")
    from_environment = restart_with_ceiling(binary, source="environment")
    assert from_file == from_environment
    return from_file


def restart_with_ceiling(binary: Path, *, source: str) -> Transcript:
    # The resolver and both workers try the same listening host endpoint.
    # fmt: python
    offline = code(r"""
        import errno
        import os
        import socket
        from pathlib import Path

        try:
            socket.create_connection(
                ("127.0.0.1", int(os.environ["CEILING_ORIGIN_PORT"])), timeout=3
            ).close()
        except OSError as error:
            assert error.errno in (
                errno.EACCES,
                errno.EPERM,
                errno.EAFNOSUPPORT,
                errno.ENETUNREACH,
            ), error
        else:
            raise AssertionError("offline sandbox reached the host listener")
        """)
    # fmt: python
    exercise = offline + code(r"""
        assert Path(os.environ["UV_CACHE_DIR"]).joinpath("network-checked").is_file()
        assert "generation_marker" not in globals()
        if os.environ["CEILING_FIXTURE_SOURCE"] == "file":
            assert os.environ["TEST_CEILING"] == "ordinary value"
        else:
            assert "TEST_CEILING" not in os.environ
        generation_marker = True
        os.environ["TEST_CEILING"] = "{}"
        print("fresh worker retains the network permission ceiling")
        """)
    with TemporaryDirectory() as directory, http_origin_port() as port:
        workspace = Path(directory).resolve()
        tools = workspace / "bin"
        tools.mkdir()
        # fmt: python
        probe = offline + code(r"""
            if os.environ["CEILING_FIXTURE_SOURCE"] == "environment":
                assert "TEST_CEILING" not in os.environ
            Path(os.environ["UV_CACHE_DIR"]).joinpath("network-checked").touch()
            """)
        cache = workspace / "uv-cache"
        cache.mkdir()
        python, _ = isolated_python(workspace)
        probing_uv(workspace, python, probe)
        environment = python_only_environment(tools) | {
            "UV_CACHE_DIR": str(cache),
            "CEILING_FIXTURE_SOURCE": source,
            "CEILING_ORIGIN_PORT": str(port),
            "MCP_CONSOLE_HOME": str(workspace / "console-home"),
        }
        environment.pop("CODEX_NETWORK_PROXY_ACTIVE", None)
        payload = "network: {domains: {allow_only: []}}"
        file = workspace / "ceiling.yaml"
        if source == "file":
            file.write_text(payload, encoding="utf-8")
            ceiling = ("--sandbox-permission-ceiling", str(file))
            environment["TEST_CEILING"] = "ordinary value"
        else:
            ceiling = ("--sandbox-permission-ceiling-env", "TEST_CEILING")
            environment["TEST_CEILING"] = payload
        with McpClient(
            binary,
            SANDBOXED.serve(
                "--no-config",
                *ceiling,
                "-c",
                "languages=[python]",
                "-c",
                "python={managed: {}}",
                "-c",
                "cache=host",
                "-c",
                "sandbox.network=enabled",
                "-c",
                "resolver.sandbox.network=enabled",
            ),
            environment,
            workspace,
            recording_receipts=False,
        ) as client:
            client.initialize_and_list_tools()
            expected = "fresh worker retains the network permission ceiling\n"
            client.expect(expected, python=exercise)
            if source == "file":
                file.unlink()
            client.expect(
                "[worker stopped: in-memory state lost]\n[starting new worker]\n[idle]",
                control="restart",
            )
            client.expect(expected, python=exercise)
            return normalize_recording(client.finish(), workspace)


if __name__ == "__main__":
    run_this_suite(__file__)
