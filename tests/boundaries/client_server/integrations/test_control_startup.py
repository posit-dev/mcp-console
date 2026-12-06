"""Failed prelaunch remains an MCP-owned error during integrator admission."""

import json
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.sandbox.test_permission_ceiling import discovery_client
from support.checkpoints import FifoCheckpoint, wait_for_checkpoint
from support.client import McpClient
from support.control import ControlClient
from support.execution import SANDBOXED, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.normalization import normalize_recording
from support.r import r_test_environment
from support.records import McpTranscript, TranscriptWithCompanions
from support.requirements import (
    MACOS_SANDBOX,
    NATIVE_FIXTURES,
    POSIX,
    PTHREAD_RUNTIME_PARKING,
    R,
    requires,
)
from support.suites import run_this_suite


@requires(POSIX)
def test_observes_fixed_route_before_runtime_admission(
    binary: Path,
) -> TranscriptWithCompanions:
    ceiling = {"network": {"domains": {"deny": ["private.example.invalid"]}}}
    upstream = "{proxy: {allow_upstream_proxy: true}}"
    handshakes = {}
    observations = {}
    for profile, resolver_network, expected in [
        ("workspace", upstream, "failed"),
        ("inherit_codex", upstream, "failed"),
        ("inherit_codex", "restricted", "starting"),
    ]:
        with tempfile.TemporaryDirectory(
            dir="/tmp", prefix="console-control-"
        ) as directory:
            root = Path(directory)
            cache = root / "cache"
            endpoint = root / "control.sock"
            with discovery_client(
                binary,
                root,
                ceiling,
                "--control-socket",
                str(endpoint),
                "-c",
                f"sandbox.profile={profile}",
                "-c",
                "languages=[python]",
                "-c",
                "python=" + json.dumps(sys.executable),
                "-c",
                "cache=" + json.dumps({"directory": str(cache)}),
                "-c",
                f"resolver.sandbox.network={resolver_network}",
            ) as client:
                # Initialize the MCP connection without submitting a cell or
                # selecting client permissions. Its EOF must still be clean.
                client.request(
                    "initialize",
                    protocolVersion="2025-11-25",
                    capabilities={},
                    clientInfo={"name": "acceptance-test", "version": "1.0.0"},
                )
                client.notify("notifications/initialized")
                with ControlClient(endpoint) as control:
                    status = control.request(op="status")["result"]
                    sessions = control.request(op="sessions")["result"]
                    assert status == {
                        "state": expected,
                        "idle": False,
                        "evaluation": None,
                    }, status
                    state = "stopped" if expected == "failed" else "starting"
                    assert sessions == {
                        "sessions": [
                            {"name": "default", "state": state, "worker_id": 0}
                        ]
                    }, sessions
                handshake = client.finish()
                assert handshakes.setdefault(profile, handshake) == handshake
                assert (
                    observations.setdefault(expected, control.transcript)
                    == control.transcript
                )
                assert not cache.exists(), "observer started preparation"
    return TranscriptWithCompanions(
        handshakes["workspace"],
        {
            "inherited.yaml": McpTranscript(handshakes["inherit_codex"]),
            "failed-control.yaml": observations["failed"],
            "pending-control.yaml": observations["starting"],
        },
    )


def assert_prelaunch_failure(
    client: McpClient,
    control: ControlClient,
    root: Path,
    *,
    startup_release: FifoCheckpoint,
    language: str,
    source: str,
) -> str:
    recordings = root / ".agents/console/sessions"

    def recorded_event(name: str) -> Path | None:
        for path in recordings.glob("*/capture/events.jsonl"):
            events = [
                json.loads(line)
                for line in path.read_bytes().splitlines(keepends=True)
                if line.endswith(b"\n")
            ]
            if any(
                event["event"] == name
                and (
                    name != "tool_call"
                    or event["request"]["arguments"] == {language: source}
                )
                for event in events
            ):
                return path
        return None

    starting = control.request(op="status")
    assert starting["result"] == {
        "state": "starting",
        "idle": False,
        "evaluation": None,
    }, starting
    wait_for_checkpoint(
        lambda: recorded_event("startup_failed"),
        "worker prelaunch failed before the timed integrator submission",
        root=recordings,
        recursive=True,
        watch_files=lambda: recordings.glob("*/capture/events.jsonl"),
        client=client,
    )

    for policy in ({"busy": "wait", "wait_ms": 30000}, {}):
        pending = control.start(op="evaluate", language=language, code=source, **policy)
        if policy:
            # Preparation and prelaunch have finished. Keep readiness publication
            # gated until this request is recorded, so its admission deadline
            # measures waiting for that outcome instead of dependency preparation.
            wait_for_checkpoint(
                lambda: recorded_event("tool_call"),
                "integrator evaluation recorded while startup is held",
                root=recordings,
                recursive=True,
                watch_files=lambda: recordings.glob("*/capture/events.jsonl"),
                client=client,
            )
            startup_release.release()
        result = control.receive(pending)
        assert "error" in result, result
        assert result["error"]["code"] == "execution_failed", result
    status = control.request(op="status")
    assert status["result"] == {
        "state": "failed",
        "idle": False,
        "evaluation": None,
    }, status
    preview = control.request(op="preview")["result"]["content"]
    failure = client.send(session="default")
    assert failure["isError"], failure
    assert failure["content"] == preview, (failure, preview)
    client.expect("\n[idle]")
    return "".join(block["text"] for block in preview)


@requires(MACOS_SANDBOX, NATIVE_FIXTURES, PTHREAD_RUNTIME_PARKING, R)
@executions(SANDBOXED)
def test_failed_prelaunch_rejects_code_without_consuming_mcp_error(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with (
        tempfile.TemporaryDirectory(dir="/tmp", prefix="console-control-") as directory,
        ExitStack() as resources,
    ):
        root = Path(directory)
        endpoint = root / "control.sock"
        checkpoints = {
            name: resources.enter_context(closing(FifoCheckpoint.create(root / name)))
            for name in ("reached", "release", "parked")
        }
        armed = root / "armed"
        armed.touch()
        environment, rscript = r_test_environment()
        environment["RETICULATE_PYTHON"] = sys.executable
        environment.update(
            {
                LOADER_VARIABLE: str(
                    build_interposer(root, "startup_return_interposer")
                ),
                "MCP_CONSOLE_TEST_COMPLETION_ARMED": str(armed),
                "MCP_CONSOLE_TEST_COMPLETION_STARTED": str(checkpoints["reached"].path),
                "MCP_CONSOLE_TEST_COMPLETION_RELEASE": str(checkpoints["release"].path),
                "MCP_CONSOLE_TEST_COMPLETION_PARKED": str(checkpoints["parked"].path),
            }
        )
        denied = (rscript.parent.parent / "etc/Renviron").resolve()
        assert denied.is_file(), denied
        with McpClient(
            binary,
            execution.serve(
                "--control-socket",
                str(endpoint),
                "-c",
                "r.packages=[]",
                "-c",
                f"sandbox.filesystem.deny={json.dumps([str(denied)])}",
            ),
            environment,
            root,
        ) as client:
            try:
                client.initialize_and_list_tools()
                checkpoints["reached"].wait(
                    "prelaunch finished before startup readiness publication",
                    timeout=client.response_timeout,
                    client=client,
                )
                with ControlClient(endpoint) as control:
                    diagnostic = assert_prelaunch_failure(
                        client,
                        control,
                        root,
                        startup_release=checkpoints["release"],
                        language="r",
                        source='stop("failed prelaunch ran integrator code")',
                    )
                    assert "Renviron" in diagnostic, diagnostic
                    assert "failed prelaunch ran integrator code" not in diagnostic
                    transcript = normalize_recording(client.finish(), root)
            finally:
                checkpoints["release"].release()
            transcript, sideband = json.loads(
                json.dumps(
                    [transcript, normalize_recording(control.transcript, root)]
                ).replace(json.dumps(environment["R_HOME"])[1:-1], "<R_HOME>")
            )
            return TranscriptWithCompanions(
                [
                    {
                        "scenario": "Integrator admission rejects a failed worker prelaunch and leaves its diagnostic for MCP.",
                        "fixture": "macOS Seatbelt denies the selected R installation's etc/Renviron file during worker startup. A native checkpoint then holds readiness publication until the integrator's waiting evaluation is journaled, excluding dependency preparation from its admission deadline.",
                    },
                    *transcript,
                ],
                {"control.yaml": sideband},
            )


if __name__ == "__main__":
    run_this_suite(__file__)
