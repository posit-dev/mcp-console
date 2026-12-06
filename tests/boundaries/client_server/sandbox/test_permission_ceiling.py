"""The filesystem permission ceiling survives ordinary worker replacement."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.python.test_without_r import (
    environment as python_only_environment,
)
from boundaries.client_server.sandbox.test_codex_inheritance import send_with_state
from support.client import McpClient
from support.execution import SANDBOXED
from support.normalization import code, normalize_recording
from support.records import McpTranscript, Transcript, TranscriptWithCompanions
from support.requirements import PROCESS_EVENTS, SANDBOX, requires
from support.suites import run_this_suite


def discovery_client(
    binary: Path, workspace: Path, ceiling: dict, *options: str
) -> McpClient:
    return McpClient(
        binary,
        (
            "serve",
            "--no-config",
            "--sandbox-permission-ceiling-env",
            "PRIVATE_CEILING",
            "-c",
            "cache=host",
            "-c",
            "sandbox.tempdir=read_only",
            *options,
        ),
        os.environ | {"PRIVATE_CEILING": json.dumps(ceiling)},
        workspace,
        recording_receipts=False,
    )


def discover(
    binary: Path,
    ceiling: dict,
    *options: str,
    profile: str = "workspace",
    network: str | None = "enabled",
) -> tuple[str, Transcript]:
    with TemporaryDirectory() as directory:
        workspace = Path(directory)
        # Fixed profiles only exercise discovery. An unused worker command
        # keeps eager interpreter preparation out of that exchange.
        worker = (
            ["-c", "languages=[python]", "-c", "python=" + json.dumps(sys.executable)]
            if profile == "inherit_codex"
            else ["--worker", "unused-worker", "-c", "languages=[r, python, sql]"]
        )
        with discovery_client(
            binary,
            workspace,
            ceiling,
            *worker,
            *options,
            "-c",
            f"sandbox.profile={profile}",
            *(("-c", f"sandbox.network={network}") if network is not None else ()),
            "-c",
            "resolver.sandbox.network=restricted",
        ) as client:
            client.initialize_and_list_tools()
            description = client.transcript[-1]["result"]["tools"][0]["description"]
            for private in (
                "private-project",
                "private.example.invalid",
                "PRIVATE_CEILING",
            ):
                assert private not in description, description
            if profile == "inherit_codex":
                result = send_with_state(
                    client,
                    {"permissionProfile": {"type": "disabled"}},
                    python="from pathlib import Path; Path('ran').touch()",
                )["result"]
                assert result["isError"], result
                error = result["content"][0]["text"]
                expected = (
                    "a sandbox permission ceiling requires sandboxing; "
                    "--no-sandbox and inherited full access are unavailable"
                )
                assert error == expected, error
                assert not (workspace / "ran").exists()
                transcript, stderr = client.finish_with_standard_error(
                    expected_exit_status=1
                )
                assert stderr == error + "\n", (error, stderr)
                transcript.append({"stderr": stderr})
            else:
                transcript = client.finish()
            return description, transcript


def test_describes_permission_ceiling_at_discovery(
    binary: Path,
) -> TranscriptWithCompanions:
    sensitive = {"filesystem": {"deny": ["private-project"]}}
    description, inherited = discover(
        binary, sensitive, profile="inherit_codex", network="restricted"
    )
    assert (
        "Full access is incompatible with the sandbox permission ceiling" in description
    )
    assert "Full access disables" not in description
    assert (
        "Evaluated code cannot reach host or external network destinations."
        in description
    )

    description, unrestricted = discover(binary, {})
    assert (
        "can directly access the network" in description and "workspace" in description
    )
    assert "permission ceiling" not in description

    empty_allowlist = {"network": {"domains": {"allow_only": []}}}
    description, closed = discover(binary, empty_allowlist)
    assert (
        "cannot reach host or external network destinations" in description
        and "permission ceiling" in description
    )
    _, closed_from_proxy = discover(binary, empty_allowlist, network="{proxy: {}}")
    assert closed == closed_from_proxy
    description, inherited_closed = discover(
        binary, empty_allowlist, profile="inherit_codex", network=None
    )
    assert (
        "Evaluated code cannot reach host or external network destinations."
        in description
    )
    assert "The sandbox base comes from Codex metadata" in description

    assert inherited == inherited_closed
    return TranscriptWithCompanions(
        inherited,
        {
            "no-op.yaml": McpTranscript(unrestricted),
            "empty-allowlist.yaml": McpTranscript(closed),
        },
    )


def test_offline_worker_conflict_precedes_preparation(binary: Path) -> Transcript:
    reason = "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        cache = root / "resolver-cache"
        with discovery_client(
            binary,
            root,
            {"network": {"domains": {"allow_only": []}}},
            "-c",
            "languages=[python]",
            "-c",
            "python=" + json.dumps(sys.executable),
            "-c",
            "sandbox.profile=read_only",
            "-c",
            "sandbox.network={proxy: {allow_upstream_proxy: true}}",
            "-c",
            "resolver.sandbox.network=restricted",
            "-c",
            "cache=" + json.dumps({"directory": str(cache)}),
        ) as client:
            client.initialize_and_list_tools()
            assert not cache.exists(), (
                "known worker conflict initialized the dependency cache"
            )
            description = client.transcript[-1]["result"]["tools"][0]["description"]
            assert description.endswith(f"Evaluated code cannot start ({reason})."), (
                description
            )
            polled = client.send(timeout_ms=0)
            assert polled["isError"] and polled["content"][0]["text"] == reason, polled
            transcript, stderr = client.finish_with_standard_error(
                expected_exit_status=1
            )
            assert stderr == reason + "\n", stderr
            assert not cache.exists(), (
                "known worker conflict started dependency preparation"
            )
            transcript.append({"stderr": stderr})
            return transcript


# MCP recording receipts and lifecycle observation require the shared process
# event facilities; hosts without them cannot establish a completed replacement.
@requires(SANDBOX, PROCESS_EVENTS)
def test_retains_permission_ceiling_across_worker_replacement(
    binary: Path,
) -> Transcript:
    from_file = restart_with_ceiling(binary, source="file")
    from_environment = restart_with_ceiling(binary, source="environment")
    assert from_file == from_environment
    return from_file


def restart_with_ceiling(binary: Path, *, source: str) -> Transcript:
    # fmt: python
    exercise = code(r"""
        import os
        from pathlib import Path

        assert "generation_marker" not in globals()
        if os.environ["CEILING_FIXTURE_SOURCE"] == "file":
            assert os.environ["TEST_CEILING"] == "ordinary value"
        else:
            assert "TEST_CEILING" not in os.environ
        reference = Path("reference/child/record")
        assert reference.read_text() == "published"
        protected = Path("protected/child/secret")
        for operation in (protected.read_text, lambda: protected.write_text("escaped")):
            try:
                operation()
            except OSError:
                pass
            else:
                raise AssertionError("ordinary grants reopened the protected file")
        try:
            reference.write_text("changed")
        except OSError:
            pass
        else:
            raise AssertionError("ordinary grants reopened a write-denied file")
        try:
            Path("reference/private").read_text()
        except OSError:
            pass
        else:
            raise AssertionError("the write ceiling granted read access")
        _ = Path("public/probe").write_text("permitted")
        generation_marker = True
        os.environ["TEST_CEILING"] = "{}"
        print("fresh worker retains the filesystem permission ceiling")
        """)
    with TemporaryDirectory() as directory:
        workspace = Path(directory).resolve()
        tools = workspace / "tools"
        tools.mkdir()
        environment = python_only_environment(tools)
        environment["MCP_CONSOLE_LANGUAGES"] = "python"
        environment["CEILING_FIXTURE_SOURCE"] = source
        host_cache = workspace / "host-ir"
        environment["IR_CACHE_DIR"] = str(host_cache)
        payload = "filesystem: {deny: [./protected, ./later], deny_write: [./reference/child/record]}"
        ceiling_file = workspace / "ceiling.yaml"
        if source == "file":
            environment["TEST_CEILING"] = "ordinary value"
            ceiling_file.write_text(payload, encoding="utf-8")
            ceiling = ("--sandbox-permission-ceiling", "ceiling.yaml")
            ordinary_environment = {}
        else:
            environment["TEST_CEILING"] = payload
            ceiling = ("--sandbox-permission-ceiling-env", "TEST_CEILING")
            ordinary_environment = {"TEST_CEILING": "{}"}
        protected = workspace / "protected/child/secret"
        protected.parent.mkdir(parents=True)
        protected.write_text("protected")
        reference = workspace / "reference/child/record"
        reference.parent.mkdir(parents=True)
        reference.write_text("published")
        (workspace / "reference/private").write_text("private")
        (workspace / "public").mkdir()
        config = workspace / ".agents/console/config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {
                    "cache": {"directory": "cache"},
                    "python": sys.executable,
                    "languages": ["python"],
                    "environment": ordinary_environment,
                    "sandbox": {
                        "profile": "read_only",
                        "filesystem": {
                            "read_write": ["reference/child/record"],
                            "deny": ["reference/private"],
                        },
                        "network": "enabled",
                    },
                    "resolver": {"sandbox": {"network": "enabled"}},
                }
            ),
            encoding="utf-8",
        )
        # Network policy is unrelated to this filesystem regression. Keep both
        # launch paths proxy-free, including on hosts with restricted netlink.
        with McpClient(
            binary,
            SANDBOXED.serve(
                *ceiling,
                "--writable-root",
                "public",
                "-c",
                "sandbox.filesystem.deny=[reference/private]",
            ),
            environment,
            workspace,
        ) as client:
            client.initialize_and_list_tools()
            description = client.transcript[-1]["result"]["tools"][0]["description"]
            assert "Ordinary configuration requests write access to" in description, (
                description
            )
            assert "Writable locations:" not in description, description
            for requested in ("reference/child/record", "public"):
                assert str(workspace / requested) in description, description
            expected = "fresh worker retains the filesystem permission ceiling\n"
            client.expect(expected, python=exercise)
            assert not host_cache.exists(), host_cache
            assert protected.read_text() == "protected"
            assert reference.read_text() == "published"
            assert (workspace / "public/probe").read_text() == "permitted"

            # Neither editing ordinary configuration nor removing the trusted
            # file changes the ceiling captured at server startup.
            if source == "file":
                ceiling_file.unlink()
            # The document stays captured. A target created since the previous
            # worker launch becomes protected when a fresh worker starts.
            (workspace / "later").write_text("new input", encoding="utf-8")
            config.write_text(
                "sandbox: null\nresolver: {sandbox: null}\n", encoding="utf-8"
            )
            client.expect(
                "[worker stopped: in-memory state lost]\n[starting new worker]\n[idle]",
                control="restart",
            )
            client.expect(expected, python=exercise)
            # fmt: python
            client.expect(
                "new target is protected\n",
                python=code("""
                import errno
                from pathlib import Path

                try:
                    Path("later").read_text()
                except OSError as error:
                    assert error.errno in (errno.EACCES, errno.EPERM, errno.ENOENT)
                    print("new target is protected")
                else:
                    raise AssertionError("replacement missed the newly present file")
                """),
            )
            assert (workspace / "later").read_text() == "new input"
            assert protected.read_text() == "protected"
            assert (workspace / "public/probe").read_text() == "permitted"
            return normalize_recording(client.finish(), workspace)


if __name__ == "__main__":
    run_this_suite(__file__)
