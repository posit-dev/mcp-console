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
from support.previews import recording_events
from support.records import McpTranscript, Transcript, TranscriptWithCompanions
from support.requirements import PROCESS_EVENTS, SANDBOX, requires
from support.snapshots import platform_snapshots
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
    resolver_network: str = "restricted",
    fixed_route_error: str | None = None,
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
            f"resolver.sandbox.network={resolver_network}",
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
                # A fixed worker route can already have failed before the client
                # selects full access. Otherwise that selection is the conflict.
                expected = fixed_route_error or (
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
    sensitive = {
        "filesystem": {"deny": ["private-project"]},
        "network": {"domains": {"allow_only": ["private.example.invalid"]}},
    }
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

    description, unrestricted = discover(
        binary, {"network": {"deny_local_binding": False}}
    )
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

    description, upstream = discover(
        binary, sensitive, network="{proxy: {allow_upstream_proxy: true}}"
    )
    assert description.endswith(
        "Evaluated code cannot start ("
        "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy)."
    ), description
    return TranscriptWithCompanions(
        inherited,
        {
            "no-op.yaml": McpTranscript(unrestricted),
            "empty-allowlist.yaml": McpTranscript(closed),
            "inherited-empty-allowlist.yaml": McpTranscript(inherited_closed),
            "upstream.yaml": McpTranscript(upstream),
        },
    )


@platform_snapshots(
    "win32",
    reason="Windows MXC rejects selective destination filtering and deny_local_binding for enabled networking at discovery.",
)
def test_describes_platform_network_ceiling_at_discovery(
    binary: Path,
) -> TranscriptWithCompanions:
    ceiling = {
        "filesystem": {"deny": ["private-project"]},
        "network": {"domains": {"allow_only": ["private.example.invalid"]}},
    }
    proxy = "{proxy: {domains: {allow: [ordinary.example.invalid]}}}"
    selective_error = (
        "sandbox permission ceiling: Windows MXC cannot enforce selective domain "
        "filtering with an enabled network or managed proxy"
    )
    binding_error = (
        "sandbox permission ceiling: Windows MXC cannot prohibit socket binding"
    )
    description, selective = discover(binary, ceiling)
    client_network, inherited_network = discover(
        binary, ceiling, profile="inherit_codex", network=None
    )
    inherited_enabled_description, inherited_enabled = discover(
        binary,
        ceiling,
        profile="inherit_codex",
        network="enabled",
        fixed_route_error=selective_error if sys.platform == "win32" else None,
    )
    proxy_description, configured_proxy = discover(binary, ceiling, network=proxy)
    binding_description, binding = discover(
        binary, {"network": {"deny_local_binding": True}}
    )
    inherited_description, inherited_binding = discover(
        binary,
        {"network": {"deny_local_binding": True}},
        profile="inherit_codex",
        network=None,
        fixed_route_error=binding_error if sys.platform == "win32" else None,
    )
    companions = {
        "inherited-network.yaml": McpTranscript(inherited_network),
        "binding.yaml": McpTranscript(binding),
        "inherited-binding.yaml": McpTranscript(inherited_binding),
    }
    if sys.platform == "win32":
        assert "The session requires restricted client networking." in client_network
        assert (
            "Evaluated code cannot reach host or external network destinations."
            in client_network
        )
        assert configured_proxy == selective
        for found, error in [
            (description, selective_error),
            (inherited_enabled_description, selective_error),
            (binding_description, binding_error),
            (inherited_description, binding_error),
        ]:
            assert found.endswith(f"Evaluated code cannot start ({error})."), found
    else:
        assert (
            "If the client enables networking, evaluated code must use a proxy "
            "that filters network destinations." in client_network
        )
        assert (
            "Otherwise, evaluated code cannot reach host or external network destinations."
            in client_network
        )
        assert (
            "must use a proxy that filters network destinations"
            in inherited_enabled_description
        ), inherited_enabled_description
        companions["inherited-enabled.yaml"] = McpTranscript(inherited_enabled)
        inherited_proxy_description, inherited_proxy = discover(
            binary, ceiling, profile="inherit_codex", network=proxy
        )
        for found in (proxy_description, inherited_proxy_description):
            assert (
                "allowed by both the configured proxy and the sandbox permission ceiling"
                in found
            ), found
            assert "ordinary.example.invalid" not in found
        companions["configured-proxy.yaml"] = McpTranscript(configured_proxy)
        companions["inherited-proxy.yaml"] = McpTranscript(inherited_proxy)
        assert "The sandbox base comes from Codex metadata" in inherited_description
        assert "must use a proxy that filters network destinations" in description, (
            description
        )
        assert "can directly access the network" in binding_description, (
            binding_description
        )
        for found in (binding_description, inherited_description):
            assert "prohibits binding sockets and listening for connections" in found, (
                found
            )
        for found in (description, binding_description):
            assert "permission ceiling" in found and "workspace" in found, found
    return TranscriptWithCompanions(selective, companions)


def test_rejects_worker_route_before_preparation(
    binary: Path,
) -> TranscriptWithCompanions:
    ceiling = {"network": {"domains": {"deny": ["private.example.invalid"]}}}
    reason = "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy"
    transcripts = {}
    for kind in ("workspace", "inherit_codex", "custom"):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            cache = workspace / "resolver-cache"
            profile = "workspace" if kind == "custom" else kind
            worker = (
                ("--worker", "unused-worker", "-c", "languages=[r]")
                if kind == "custom"
                else (
                    "-c",
                    "languages=[python]",
                    "-c",
                    "python=" + json.dumps(sys.executable),
                )
            )
            options = (
                *worker,
                "-c",
                f"sandbox.profile={profile}",
                "-c",
                "sandbox.network={proxy: {allow_upstream_proxy: true}}",
                "-c",
                "resolver.sandbox.network=restricted",
                "-c",
                "cache=" + json.dumps({"directory": str(cache)}),
                "-c",
                "resolver.environment.UV_CACHE_DIR=" + json.dumps(str(cache / "uv")),
            )
            with discovery_client(binary, workspace, ceiling, *options) as listing:
                listing.initialize_and_list_tools()
                discovery = listing.finish()
                assert not cache.exists()
            with discovery_client(binary, workspace, ceiling, *options) as client:
                client.initialize_and_list_tools()
                assert client.transcript == discovery
                description = client.transcript[-1]["result"]["tools"][0]["description"]
                assert description.endswith(
                    f"Evaluated code cannot start ({reason})."
                ), description
                if kind == "workspace":
                    # A zero-timeout aggregate poll observes the known conflict
                    # on its first call, before any dependency preparation.
                    polled = client.send(timeout_ms=0)
                    assert polled["isError"], polled
                    assert polled["content"][0]["text"] == reason, polled
                    assert not cache.exists()
                # A locally selected network also overrides a captured client
                # permission profile that requests restricted networking.
                state = {
                    "permissionProfile": {
                        "type": "managed",
                        "file_system": {"type": "restricted", "entries": []},
                        "network": "restricted",
                    }
                }
                result = (
                    client.send(requirements={"r": ["stats"]})
                    if kind == "custom"
                    else send_with_state(client, state, python="print('worker ran')")[
                        "result"
                    ]
                )
                assert result["isError"], result
                assert not cache.exists(), "preparation created its cache"
                assert result["content"][0]["text"] == reason, result
                if kind == "custom":
                    for operation in ({"r": "1"}, {"control": "restart"}):
                        named = client.send(session="analysis", **operation)
                        assert named["isError"], named
                        assert named["content"][0]["text"] == reason, named
                transcript, stderr = client.finish_with_standard_error(
                    expected_exit_status=1
                )
                assert stderr == reason + "\n", stderr
                transcript.append({"stderr": stderr})
                transcripts[kind] = transcript
            if kind == "custom":
                (recording,) = (workspace / ".agents/console/sessions").iterdir()
                failures = [
                    event["message"]
                    for event in recording_events(recording)
                    if event["event"] == "startup_failed"
                ]
                # One failure for the default session and one for the named
                # session, including its explicit restart.
                assert failures == [reason, reason], failures
    return TranscriptWithCompanions(
        transcripts["workspace"],
        {
            "inherited.yaml": McpTranscript(transcripts["inherit_codex"]),
            "custom.yaml": McpTranscript(transcripts["custom"]),
        },
    )


def test_reports_fixed_resolver_conflict_at_discovery(
    binary: Path,
) -> TranscriptWithCompanions:
    ceiling = {"network": {"domains": {"deny": ["private.example.invalid"]}}}
    resolver_network = "{proxy: {allow_upstream_proxy: true}}"
    reason = "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy"
    transcripts = {}
    for profile in ("workspace", "inherit_codex"):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            # An installed R launcher is normally asked for RHOME. Record an
            # invocation in the workspace, which the worker can write.
            launcher = workspace / (
                "selected-R.cmd" if os.name == "nt" else "selected-R"
            )
            marker = workspace / "r-inspected"
            launcher.write_text(
                "@echo off\necho RHOME>r-inspected\n"
                if os.name == "nt"
                else "#!/bin/sh\nprintf RHOME > r-inspected\n",
                encoding="utf-8",
            )
            launcher.chmod(0o755)
            cache = workspace / "resolver-cache"
            options = (
                "-c",
                "languages=[python]",
                "-c",
                "python=" + json.dumps(sys.executable),
                "-c",
                "r.executable=" + json.dumps(str(launcher)),
                "--writable-root",
                str(workspace),
                "-c",
                f"sandbox.profile={profile}",
                "-c",
                f"resolver.sandbox.network={resolver_network}",
                "-c",
                "cache=" + json.dumps({"directory": str(cache)}),
            )
            with discovery_client(binary, workspace, ceiling, *options) as listing:
                listing.initialize_and_list_tools()
                discovery = listing.finish()
                assert not marker.exists() and not cache.exists()
            with discovery_client(binary, workspace, ceiling, *options) as client:
                client.initialize_and_list_tools()
                assert client.transcript == discovery
                description = client.transcript[-1]["result"]["tools"][0]["description"]
                assert f"Runtime preparation cannot start ({reason})." in description, (
                    description
                )
                if profile == "inherit_codex":
                    polled = client.send(timeout_ms=0)
                    assert (
                        polled["isError"] and polled["content"][0]["text"] == reason
                    ), polled
                    for operation in ({"python": "1"}, {"control": "restart"}):
                        named = client.send(session="analysis", **operation)
                        assert (
                            named["isError"] and named["content"][0]["text"] == reason
                        ), named
                result = client.send(python="print('worker ran')")
                assert result["isError"], result
                assert not marker.exists(), "resolver conflict allowed R inspection"
                assert not cache.exists(), "resolver conflict created dependency caches"
                text = result["content"][0]["text"]
                assert text == reason, text
                transcript, stderr = client.finish_with_standard_error(
                    expected_exit_status=1
                )
                assert stderr == reason + "\n", stderr
                transcript.append({"stderr": stderr})
                transcripts[profile] = transcript
            if profile == "inherit_codex":
                (recording,) = (workspace / ".agents/console/sessions").iterdir()
                failures = [
                    event["message"]
                    for event in recording_events(recording)
                    if event["event"] == "startup_failed"
                ]
                assert failures == [reason, reason], failures
    description, custom = discover(
        binary, ceiling, network="restricted", resolver_network=resolver_network
    )
    assert (
        f"R package and DuckDB extension preparation is unavailable ({reason})."
        in description
        and "cannot start" not in description
        and "cannot directly access the network" in description
    ), description
    duckdb_only, duckdb_transcript = discover(
        binary,
        ceiling,
        "-c",
        "tool.parameters.requirements.parameters.r.enabled=false",
        network="restricted",
        resolver_network=resolver_network,
    )
    assert f"DuckDB extension preparation is unavailable ({reason})." in duckdb_only, (
        duckdb_only
    )
    return TranscriptWithCompanions(
        transcripts["workspace"],
        {
            "inherited.yaml": McpTranscript(transcripts["inherit_codex"]),
            "custom.yaml": McpTranscript(custom),
            "duckdb.yaml": McpTranscript(duckdb_transcript),
        },
    )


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
        payload = "filesystem: {deny: [./protected], deny_write: [./reference]}"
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
                        "profile": "workspace",
                        "filesystem": {
                            "read_write": ["protected/child", "reference/child"],
                            "deny": ["protected", "reference/private"],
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
                "protected",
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
            for requested in ("protected", "protected/child", "public"):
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
            config.write_text(
                "sandbox: null\nresolver: {sandbox: null}\n", encoding="utf-8"
            )
            client.expect(
                "[worker stopped: in-memory state lost]\n[starting new worker]\n[idle]",
                control="restart",
            )
            client.expect(expected, python=exercise)
            assert protected.read_text() == "protected"
            assert (workspace / "public/probe").read_text() == "permitted"
            return normalize_recording(client.finish(), workspace)


if __name__ == "__main__":
    run_this_suite(__file__)
