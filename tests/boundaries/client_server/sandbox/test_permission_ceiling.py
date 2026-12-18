"""Network ceiling discovery and preparation admission."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.sandbox.test_codex_inheritance import send_with_state
from support.client import McpClient
from support.previews import recording_events
from support.records import McpTranscript, Transcript, TranscriptWithCompanions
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

    description, inherited_selective = discover(
        binary, sensitive, profile="inherit_codex", network=None
    )
    assert "Client network access must be restricted." in description, description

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
    assert inherited_closed == inherited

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
            "inherited-selective.yaml": McpTranscript(inherited_selective),
            "empty-allowlist.yaml": McpTranscript(closed),
            "upstream.yaml": McpTranscript(upstream),
        },
    )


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


if __name__ == "__main__":
    run_this_suite(__file__)
