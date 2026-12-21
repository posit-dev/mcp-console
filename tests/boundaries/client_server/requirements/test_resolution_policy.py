"""Independent dependency policies at the public MCP boundary."""

import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from boundaries.client_server.lifecycle.test_control_admission import (
    gate_initial_admission,
)
from boundaries.client_server.output.test_recovery import cancel_held_result
from boundaries.client_server.python.test_selection import configure, venv
from boundaries.client_server.python.test_without_r import environment
from boundaries.client_server.recording.test_boundaries import await_event
from boundaries.client_server.requirements.test_actions import inspect
from boundaries.client_server.requirements.test_r_automatic import (
    recording_fixture_r_environment,
)
from support.allocations import AllocationProfile
from support.assertions import last_tool_text
from support.checkpoints import FifoCheckpoint
from support.client import McpClient
from support.control import ControlClient
from support.execution import DIRECT, RUNTIME, Execution, executions
from support.native import LOADER_VARIABLE, build_interposer
from support.normalization import (
    code,
    normalize_python_traceback_paths,
    normalize_trailing_spaces,
)
from support.records import Transcript, TranscriptWithCompanions
from support.requirements import (
    NATIVE_FIXTURES,
    POSIX,
    PTHREAD_RUNTIME_PARKING,
    R,
    command,
    requires,
)
from support.r import r_test_environment
from support.resolvers import (
    bare_runtime_environment,
    checkpoint_uv_environment,
    environment_without_r_preparation,
    ir_run_records,
    recording_ir_environment,
    recording_uv_environment,
    uv_tool_run_requirements,
)

NATIVE_IMPORT_ERRORS = (
    Path(__file__).parents[3] / "fixtures" / "native_import_errors.py"
).read_text()


def mixed_environment(root: Path) -> tuple[dict[str, str], Path, Path]:
    env, ir_record = recording_fixture_r_environment(root, ("mcpfirst", "mcpsecond"))
    # The existing fixture overlays synthetic optional packages on real infrastructure.
    base = subprocess.check_output(
        [
            env["MCP_CONSOLE_TEST_REAL_IR"],
            "run",
            "--isolated",
            "--vanilla",
            *[
                argument
                for package in (
                    "DBI",
                    "duckdb",
                    "jsonlite",
                    "nanoarrow",
                    "pillar",
                    "reticulate",
                    "tibble",
                    "utf8",
                )
                for argument in ("--with", package)
            ],
            "-e",
            "cat(normalizePath(.libPaths()[[1L]]))",
        ],
        env=env,
        text=True,
    )
    Path(env["MCP_CONSOLE_TEST_IR_BASE_LIBRARY"]).write_text(base)
    uv_env, uv_record = recording_uv_environment(root)
    env.update(
        {
            key: value
            for key, value in uv_env.items()
            if key.startswith("MCP_CONSOLE_TEST_UV")
            or key in ("RETICULATE_UV", "MCP_CONSOLE_TEST_REAL_UV")
        }
    )
    return env, ir_record, uv_record


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_requires_explicit_python_requirements_by_default(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        recorded, uv_record = recording_uv_environment(root)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        with McpClient(
            binary, execution.serve("-c", "cache=host"), env, root
        ) as client:
            client.initialize_and_list_tools()
            client.expect("Python initialized\n", python="print('Python initialized')")
            startup = inspect(client)
            baseline = uv_tool_run_requirements(uv_record)
            assert baseline, "startup preparation must reach the recording resolver"
            client.send(python="import yaml12")
            assert "ModuleNotFoundError" in last_tool_text(client), last_tool_text(
                client
            )
            client.transcript[-1]["result"]["content"][0]["text"] = (
                normalize_python_traceback_paths(last_tool_text(client))
            )
            client.expect(
                "dynamic imports require declared dependencies\n",
                # fmt: python
                python=code("""
                    import importlib

                    for load in (importlib.import_module, __import__):
                        try:
                            load("yaml12")
                        except ModuleNotFoundError:
                            pass
                        else:
                            raise AssertionError("undeclared import resolved")
                    print("dynamic imports require declared dependencies")
                    """),
            )
            client.expect("native import errors\n", python=NATIVE_IMPORT_ERRORS)
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            client.expect(
                "declared Python package available\n",
                requirements={"python": ["py-yaml12"]},
                python="import yaml12; print('declared Python package available')",
            )
            assert "py-yaml12" in inspect(client)["requirements"]["python"]
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_locked_python_startup_and_fallback(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, uv_record = recording_uv_environment(root)
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = environment(tools, inherited=recorded)
        env.update(
            {
                key: value
                for key, value in recorded.items()
                if key.startswith("MCP_CONSOLE_TEST_")
                or key in ("RETICULATE_UV", "UV_TOOL_DIR")
            }
        )
        configure(
            root,
            {
                "first_available": [
                    {"existing": "missing"},
                    {
                        "managed": {
                            "version": "3.13",
                            "packages": ["packaging"],
                            "resolution": "fixed",
                        }
                    },
                ]
            },
            cache="host",
            r={"resolution": "disabled"},
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            early = client.send(
                control="restart",
                requirements={"action": "set"},
                python="raise AssertionError('must not run')",
                stdin="withheld\n",
            )
            assert early.get("isError") and "python.managed.resolution=fixed" in str(
                early
            ), early
            startup = inspect(client)
            assert startup["requirements"]["python_version"] == ["3.13"], startup
            client.expect(
                "startup available\n",
                python="import packaging, os; original_pid = os.getpid(); print('startup available')",
            )
            baseline = uv_tool_run_requirements(uv_record)
            assert baseline and all(
                packages == ["packaging"] for packages in baseline
            ), baseline
            client.expect("native import errors\n", python=NATIVE_IMPORT_ERRORS)
            assert uv_tool_run_requirements(uv_record) == baseline
            for requirements in (
                {"python": ["six"]},
                {"python_version": [">=3.12"]},
                {"exclude_newer": "2026-01-01"},
                {"action": "set"},
            ):
                result = client.send(
                    control="restart",
                    requirements=requirements,
                    python="raise AssertionError('must not run')",
                    stdin="withheld\n",
                )
                assert result.get(
                    "isError"
                ) and "python.managed.resolution=fixed" in str(result), result
                assert inspect(client) == startup
                assert uv_tool_run_requirements(uv_record) == baseline
                client.expect(
                    "worker retained\n",
                    python="assert os.getpid() == original_pid; print('worker retained')",
                )
            client.send(requirements={"python": ["packaging"]})
            client.send(requirements={"action": "set", **startup["requirements"]})
            client.expect("[prepared]", requirements={"action": "reset"})
            configure(root, {"managed": {"resolution": "implicit"}})
            result = client.send(control="restart", requirements={"action": "reset"})
            assert not result.get("isError"), result
            client.expect(
                "startup available\n",
                python="import packaging, sys; assert sys.version_info[:2] == (3, 13); print('startup available')",
            )
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            return client.finish()


@requires(POSIX, R, command("uv"), command("ir"))
@executions(DIRECT)
def test_locked_r_admission_and_deferred_interrupt(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, ir_record, uv_record = mixed_environment(root)
        configure(
            root,
            {"managed": {"version": "3.13", "packages": [], "resolution": "explicit"}},
            cache="host",
            r={"packages": ["mcpfirst"], "resolution": "fixed"},
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            early = client.send(requirements={"action": "set"})
            assert early.get("isError") and "r.resolution=fixed" in str(early), early
            startup = inspect(client)
            client.expect(
                "startup available\n",
                r="stopifnot(mcpfirst::fixture()); original_pid <- Sys.getpid(); cat('startup available\\n')",
            )
            client.expect("Python available\n", python="print('Python available')")
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            for control in (None, "restart"):
                for requirements in (
                    {"r": ["mcpsecond"], "python": ["packaging"]},
                    {"action": "set", "python": ["packaging"]},
                ):
                    args = {} if control is None else {"control": control}
                    result = client.send(
                        **args,
                        requirements=requirements,
                        r="stop('must not run')",
                        stdin="withheld\n",
                    )
                    assert result.get("isError") and "r.resolution=fixed" in str(
                        result
                    ), result
                    assert inspect(client) == startup
                    assert (
                        ir_run_records(ir_record),
                        uv_tool_run_requirements(uv_record),
                    ) == baseline
                    client.expect(
                        "worker retained\n",
                        r="stopifnot(Sys.getpid() == original_pid); cat('worker retained\\n')",
                    )
            client.send(requirements={"python": ["packaging"]})
            client.expect(
                "deliberate Python available\n",
                python="import packaging; print('deliberate Python available')",
            )
            accepted = inspect(client)
            assert accepted["requirements"]["r"] == ["mcpfirst"], accepted
            assert accepted["requirements"]["python"] == ["packaging"], accepted
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            with closing(FifoCheckpoint.create(root / "active")) as active:
                # Publish readiness only after the interrupt handler is installed.
                client.send(
                    # fmt: r
                    r=code(f"""
                        tryCatch({{
                          local({{
                            checkpoint <- file({json.dumps(str(active.path))}, "wb", raw = TRUE)
                            on.exit(close(checkpoint))
                            writeChar("1", checkpoint, eos = NULL)
                          }})
                          Sys.sleep(60)
                        }}, interrupt = function(e) cat("active interrupted\\n"))
                        """),
                    timeout_ms=0,
                )
                active.wait("active R cell")
                result = client.send(
                    control="interrupt",
                    requirements={"r": ["mcpsecond"]},
                    r="followup_ran <- TRUE",
                    timeout_ms=10_000,
                )
                assert result.get("isError") and "r.resolution=fixed" in str(result), (
                    result
                )
                assert "active interrupted" in str(result), result
            client.expect(
                "worker retained\n",
                r="stopifnot(!exists('followup_ran'), Sys.getpid() == original_pid); cat('worker retained\\n')",
            )
            assert inspect(client) == accepted
            assert (
                ir_run_records(ir_record),
                uv_tool_run_requirements(uv_record),
            ) == baseline
            return json.loads(
                json.dumps(client.finish()).replace(str(root), "<fixture>")
            )


@requires(POSIX, R, command("uv"), command("ir"))
@executions(DIRECT)
def test_explicit_runtime_requests_and_deliberate_additions(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, ir_record, uv_record = mixed_environment(root)
        configure(
            root,
            {
                "first_available": [
                    {"existing": "missing"},
                    {"managed": {"version": "3.13", "packages": []}},
                ]
            },
            cache="host",
            r={"packages": ["mcpfirst"], "resolution": "explicit"},
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            client.send(r="mcpsecond::fixture()")
            assert "there is no package called" in last_tool_text(client), (
                last_tool_text(client)
            )
            assert inspect(client) == startup
            assert (
                ir_run_records(ir_record),
                uv_tool_run_requirements(uv_record),
            ) == baseline
            client.expect(
                "Python initialized\n",
                python="import os; marker = object(); marker_id = id(marker); original_pid = os.getpid(); print('Python initialized')",
            )
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            client.send(python="import six")
            assert "ModuleNotFoundError" in last_tool_text(client), last_tool_text(
                client
            )
            client.transcript[-1]["result"]["content"][0]["text"] = (
                normalize_python_traceback_paths(last_tool_text(client))
            )
            assert inspect(client) == startup
            assert (
                ir_run_records(ir_record),
                uv_tool_run_requirements(uv_record),
            ) == baseline
            client.expect(
                r="reticulate::py_require('six>=1.16,<2', python_version = '<3.14')"
            )
            accepted = inspect(client)
            assert accepted["requirements"]["python"] == ["six>=1.16,<2"]
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            client.expect("native import errors\n", python=NATIVE_IMPORT_ERRORS)
            client.send(python="import yaml12")
            assert "ModuleNotFoundError" in last_tool_text(client), last_tool_text(
                client
            )
            client.transcript[-1]["result"]["content"][0]["text"] = (
                normalize_python_traceback_paths(last_tool_text(client))
            )
            assert inspect(client) == accepted
            assert (
                ir_run_records(ir_record),
                uv_tool_run_requirements(uv_record),
            ) == baseline
            client.send(requirements={"r": ["mcpsecond"], "python": ["packaging"]})
            client.expect(
                "deliberate packages available\n",
                r="stopifnot(mcpsecond::fixture()); cat('deliberate packages available\\n')",
            )
            client.expect(
                "deliberate Python available\n",
                python="import six, packaging; assert id(marker) == marker_id and os.getpid() == original_pid; print('deliberate Python available')",
            )
            assert inspect(client)["requirements"]["python"] == [
                "packaging",
                "six>=1.16,<2",
            ]
            return client.finish()


@requires(POSIX, R, command("uv"), command("ir"))
@executions(DIRECT)
def test_fixed_rejects_py_require_preparation(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, _, uv_record = mixed_environment(root)
        env["MCP_CONSOLE_LANGUAGES"] = "r"
        configure(
            root,
            {"managed": {"version": "3.13", "packages": [], "resolution": "fixed"}},
            languages=["r"],
            cache="host",
            r={"packages": [], "resolution": "fixed"},
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            baseline = uv_tool_run_requirements(uv_record)
            assert baseline, (
                "an explicit managed Python selection must still prepare Python"
            )
            client.expect(
                # fmt: r
                r=code("""
                    before <- reticulate::py_require()
                    reticulate::py_require("six", python_version = ">=3.13")
                    failure <- tryCatch(
                      reticulate::py_write_requirements(NULL, NULL, freeze = FALSE, python = NULL),
                      error = conditionMessage
                    )
                    stopifnot(grepl("python.managed.resolution=fixed", failure, fixed = TRUE))
                    reticulate::py_require(
                      as.character(before$packages),
                      python_version = as.character(before$python_version),
                      action = "set"
                    )
                    """),
            )
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            client.expect(r="invisible(reticulate::py_config())")
            baseline = uv_tool_run_requirements(uv_record)
            client.expect(
                "native import errors\n",
                r=f'reticulate::py_run_string(r"(\n{NATIVE_IMPORT_ERRORS})")',
            )
            client.expect(
                # fmt: r
                r=code("""
                    before <- reticulate::py_require()
                    failure <- tryCatch(reticulate::py_require("six"), error = conditionMessage)
                    stopifnot(
                      grepl("python.managed.resolution=fixed", failure, fixed = TRUE),
                      identical(reticulate::py_require(), before)
                    )
                    """),
            )
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            return client.finish()


@requires(R, command("uv"))
@executions(RUNTIME)
def test_r_only_uses_preinstalled_r_without_preparing_python(
    binary: Path, execution: Execution
) -> Transcript:
    env, _ = r_test_environment()
    env.pop("RETICULATE_PYTHON", None)
    args = execution.serve("-c", "languages=[r]", "-c", "r.resolution=disabled")
    with McpClient(binary, args, env) as client:
        client.initialize_and_list_tools()
        client.expect("[1] 42\n", r="sum(40, 2)")
        startup = inspect(client)
        assert not startup["prepared"] and startup["requirements"]["python"] == []
        return client.finish()


@requires(R)
@executions(DIRECT)
def test_disabled_r_does_not_probe_ambient_reticulate(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        selected = venv(root)
        env, rscript = r_test_environment()
        package = root / "reticulate"
        (package / "R").mkdir(parents=True)
        library = root / "library"
        library.mkdir()
        (package / "DESCRIPTION").write_text(
            "Package: reticulate\nVersion: 0.0.1\nTitle: Preparation probe fixture\n"
            "Description: Rejects unused preparation discovery.\nLicense: MIT\n"
            "Author: Test\nMaintainer: Test <test@example.org>\n"
        )
        (package / "NAMESPACE").write_text("")
        (package / "R/probe.R").write_text(
            # fmt: r
            code("""
                .onLoad <- function(...) {
                  if (!nzchar(Sys.getenv("MCP_CONSOLE_LOCAL_RUNTIME"))) {
                    file.create(Sys.getenv("CONSOLE_PROBE_RECORD"))
                  }
                  stop("unused reticulate preparation probe")
                }
                """)
        )
        subprocess.run(
            [
                rscript.with_name("R.exe" if os.name == "nt" else "R"),
                "CMD",
                "INSTALL",
                "--no-test-load",
                f"--library={library}",
                package,
            ],
            env=env,
            check=True,
            capture_output=True,
        )
        env = bare_runtime_environment(env, library)
        probe = root / "probe"
        env["CONSOLE_PROBE_RECORD"] = str(probe)
        configure(root, {"existing": str(selected)}, r={"resolution": "disabled"})
        with McpClient(binary, execution.serve(), env, root) as client:
            client.transcript.append(
                {
                    "scenario": "Disabled R preparation does not load ambient reticulate to discover uv.",
                    "fixture": "No ir or uv on PATH; existing Python and an R reticulate package that fails on load.",
                }
            )
            client.initialize_and_list_tools()
            client.expect("[1] 2\n", r="1 + 1")
            assert not probe.exists(), "disabled preparation probed reticulate"
            client.expect("Python available\n", python="print('Python available')")
            client.send(control="restart")
            client.expect("[1] 4\n", r="2 + 2")
            return client.finish()


@requires(POSIX, R, command("uv"), command("ir"))
@executions(DIRECT)
def test_disabled_r_keeps_independent_managed_python(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, ir_record = recording_ir_environment(root)
        uv_env, uv_record = recording_uv_environment(root)
        env.update(
            {
                key: value
                for key, value in uv_env.items()
                if key.startswith("MCP_CONSOLE_TEST_UV")
                or key in ("RETICULATE_UV", "MCP_CONSOLE_TEST_REAL_UV")
            }
        )
        empty = root / "empty-library"
        empty.mkdir()
        for key in ("R_LIBS", "R_LIBS_USER", "R_LIBS_SITE"):
            env[key] = str(empty)
        (root / ".Rprofile").write_text("native_startup <- 42L\n")
        env["R_PROFILE_USER"] = str(root / ".Rprofile")
        configure(
            root,
            {
                "managed": {
                    "version": "3.13",
                    "packages": ["packaging"],
                    "resolution": "explicit",
                }
            },
            cache="host",
            r={"resolution": "disabled"},
        )
        with McpClient(
            binary, execution.serve(), env, root, use_r_startup_files=True
        ) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            assert (
                startup["requirements"]["r"] == []
                and startup["runtime_requirements"]["r"] == []
            ), startup
            client.expect(
                "native R available\n",
                r="stopifnot(native_startup == 42L, nzchar(find.package('stats')), !length(.libPaths()[grepl('resolved-r', .libPaths())])); cat('native R available\\n')",
            )
            client.expect(
                "Python available\n",
                python="import packaging; print('Python available')",
            )
            baseline = uv_tool_run_requirements(uv_record)
            result = client.send(
                control="restart",
                requirements={"r": ["praise"], "python": ["six"]},
                python="raise AssertionError('must not run')",
            )
            assert result.get("isError") and "r.resolution=disabled" in str(result), (
                result
            )
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            result = client.send(requirements={"duckdb": ["fts"]})
            assert result.get("isError") and "r.resolution=disabled" in str(result), (
                result
            )
            client.send(requirements={"python": ["six"]})
            client.expect(
                "Python addition available\n",
                python="import six; print('Python addition available')",
            )
            client.send(requirements={"action": "get"})
            assert ir_run_records(ir_record) == [], ir_run_records(ir_record)
            assert not (root / "resolved-r-libraries").exists()
            return client.finish()


@requires(POSIX, R)
@executions(DIRECT)
def test_promised_r_startup_requires_tooling(
    binary: Path, execution: Execution
) -> Transcript:
    records = []
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        selected = venv(root)
        env = environment_without_r_preparation(root)
        for mode, packages in (("explicit", None), ("fixed", [])):
            r = {"resolution": mode}
            if packages is not None:
                r["packages"] = packages
            configure(root, {"existing": str(selected)}, r=r)
            with McpClient(binary, execution.serve(), env, root) as client:
                client.initialize_and_list_tools()
                result = client.send(requirements={"action": "get"})
                assert result.get("isError") and f"r.resolution={mode}" in str(
                    result
                ), result
                assert "structuredContent" not in result, result
                client.finish_with_standard_error(expected_exit_status=1)
                records.append({"mode": mode, "packages": packages, "result": result})
    return records


@requires(POSIX)
@executions(DIRECT)
def test_unreached_managed_policy_keeps_existing_python(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        selected = venv(root)
        tools = root / "tools"
        tools.mkdir()
        configure(
            root,
            {
                "first_available": [
                    {"existing": str(selected)},
                    {
                        "managed": {
                            "resolution": "fixed",
                            "packages": ["unavailable-fixture"],
                            "version": "9.99",
                        }
                    },
                ]
            },
            r={"resolution": "disabled"},
        )
        with McpClient(binary, execution.serve(), environment(tools), root) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            assert (
                startup["requirements"]["python"] == []
                and startup["requirements"]["python_version"] == []
            ), startup
            result = client.send(requirements={"python": ["six"]})
            assert result.get("isError") and "non-managed Python session" in str(
                result
            ), result
            client.expect(
                "existing Python retained\n", python="print('existing Python retained')"
            )
            client.send(control="restart")
            assert inspect(client) == startup
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_python_provider_extension_policy(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        recorded, uv_record = recording_uv_environment(root)
        (tools / "uv").symlink_to(recorded["RETICULATE_UV"])
        env = {
            **environment(tools),
            **{
                key: value
                for key, value in recorded.items()
                if key.startswith("MCP_CONSOLE_TEST_")
                or key in ("RETICULATE_UV", "UV_TOOL_DIR")
            },
        }
        configure(
            root,
            {"managed": {"packages": ["duckdb"], "resolution": "fixed"}},
            cache="host",
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            client.expect(
                "installed extension usable\n",
                python="import duckdb; duckdb.sql('LOAD json'); print('installed extension usable')",
            )
            baseline = uv_tool_run_requirements(uv_record)
            result = client.send(requirements={"duckdb": ["fts"]})
            assert result.get("isError") and "python.managed.resolution=fixed" in str(
                result
            ), result
            assert inspect(client) == startup
            assert uv_tool_run_requirements(uv_record) == baseline
            client.send(sql="SELECT 42 AS answer")
            assert not client.transcript[-1]["result"].get("isError"), (
                client.transcript[-1]
            )
            return client.finish()


@requires(POSIX, R, command("uv"), command("ir"))
@executions(DIRECT)
def test_deferred_declaration_and_mcp_requirements_prepare_together(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env, ir_record, uv_record = mixed_environment(root)
        env["MCP_CONSOLE_LANGUAGES"] = "r"
        configure(
            root,
            {"managed": {"packages": [], "resolution": "explicit"}},
            cache="host",
            r={"packages": [], "resolution": "fixed"},
        )
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            startup = inspect(client)
            baseline = (ir_run_records(ir_record), uv_tool_run_requirements(uv_record))
            client.expect(
                # fmt: r
                r=code("""
                    reticulate::py_require(
                      "requests[socks]>=2.32,<3",
                      python_version = ">=3.13, <3.14",
                      exclude_newer = "2026-01-01"
                    )
                    written <- reticulate::py_write_requirements(
                      NULL,
                      NULL,
                      freeze = FALSE,
                      python = NULL
                    )
                    stopifnot(
                      identical(written$packages, "requests[socks]>=2.32,<3"),
                      startsWith(written$python_version, "3.13."),
                      !reticulate::py_available(initialize = FALSE)
                    )
                    """),
            )
            assert inspect(client) == startup
            assert (
                ir_run_records(ir_record),
                uv_tool_run_requirements(uv_record),
            ) == baseline
            client.expect("[prepared]", requirements={"python": ["packaging"]})
            client.expect(
                "authorized Python initialized\n",
                # fmt: r
                r=code(r"""
                    stopifnot(
                      reticulate::py_eval('__import__("packaging").__name__') == "packaging",
                      reticulate::py_eval('__import__("requests").__name__') == "requests",
                      reticulate::py_eval('__import__("socks").__name__') == "socks"
                    )
                    cat("authorized Python initialized\n")
                    """),
            )
            accepted = inspect(client)["requirements"]
            assert accepted["python"] == ["packaging", "requests[socks]>=2.32,<3"]
            assert accepted["python_version"] == ["<3.14", ">=3.13"]
            assert accepted["exclude_newer"] == "2026-01-01"
            return client.finish()


def configured_python_environment(
    root: Path, fixture: dict[str, str], *, resolution: str = "fixed"
) -> dict[str, str]:
    tools = root / "tools"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    (tools / "uv").symlink_to(fixture["RETICULATE_UV"])
    configure(
        root,
        {
            "managed": {
                "version": "3.13",
                "packages": ["packaging"],
                "resolution": resolution,
            }
        },
        cache="host",
    )
    return environment(tools, inherited=fixture)


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_named_reset_requires_a_prepared_baseline(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fixture, reached, release = checkpoint_uv_environment(root, "packaging")
        fixture["MCP_CONSOLE_TEST_UV_FAIL_AT_CHECKPOINT"] = "1"
        env = configured_python_environment(root, fixture)
        with (
            closing(reached),
            closing(release),
            McpClient(binary, execution.serve(), env, root) as client,
        ):
            client.initialize_and_list_tools()
            # Leave no successful baseline for the named session to reuse.
            reached.wait("default is preparing packaging", client=client)
            release.release()
            failed = client.send(python="x = 1")
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            Path(fixture["MCP_CONSOLE_TEST_UV_CHECKPOINT_CLAIM"]).unlink()
            try:
                client.send(session="fresh", python="x = 42", timeout_ms=0)
                reached.wait("named session is preparing packaging", client=client)
                assert last_tool_text(client).endswith(
                    "[running; poll with an empty send]"
                )
                # A matching cold start can finish while fresh is still blocked.
                client.expect("42\n", session="other", python="import packaging; 6 * 7")
            finally:
                release.release()
            call = await_event(
                client,
                root,
                "tool_call",
                lambda event: event["request"]["arguments"].get("session") == "fresh",
            )
            await_event(
                client,
                root,
                "source_finished",
                lambda event: event["call_id"] == call["call_id"],
            )
            reset = client.send(session="fresh", requirements={"action": "reset"})
            assert reset["isError"] and "poll it before preparing" in str(reset), reset
            state = client.send(session="fresh", requirements={"action": "get"})
            assert not state["structuredContent"]["prepared"], state
            failed = client.send(session="fresh", control="restart", python="y = 1")
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            assert "starting new worker" not in str(failed), failed
            client.expect(
                "[prepared]", session="fresh", requirements={"action": "reset"}
            )
            client.expect(
                "False False\n",
                session="fresh",
                python="print('x' in globals(), 'y' in globals())",
            )
            return client.finish()


@requires(NATIVE_FIXTURES, PTHREAD_RUNTIME_PARKING, command("uv"))
@executions(DIRECT)
def test_early_invalid_cell_collects_preparation_failure(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as resources:
        root = Path(temporary)
        recorded, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, recorded)
        reached, release = gate_initial_admission(root, resources, env)
        with McpClient(binary, execution.serve(), env, root) as client:
            try:
                client.initialize_and_list_tools()
                reached.wait("before runtime discovery")
                client.send(
                    r="print(1)", requirements={"action": "reset"}, timeout_ms=0
                )
                assert last_tool_text(client).endswith(
                    "[running; poll with an empty send]"
                )
            finally:
                release.release()
            failed = client.send(session="default")
            assert failed["isError"] and "R cells are unavailable" in str(failed), (
                failed
            )
            assert "synthetic uv failure" in str(failed), failed
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.expect("recovered\n", python="import packaging; print('recovered')")
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_standalone_reset_collects_preparation_failure(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        recorded, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, recorded)
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            assert not inspect(client)["prepared"]
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            failed = client.send(requirements={"action": "reset"})
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            client.expect("[prepared]", requirements={"action": "reset"})
            client.expect("recovered\n", python="import packaging; print('recovered')")
            return client.finish()


def gate_startup_return(
    root: Path, resources: ExitStack, env: dict[str, str]
) -> tuple[FifoCheckpoint, FifoCheckpoint]:
    reached, release, parked = [
        resources.enter_context(closing(FifoCheckpoint.create(root / name)))
        for name in ("reached", "release", "parked")
    ]
    armed = root / "armed"
    armed.touch()
    env.update(
        {
            LOADER_VARIABLE: str(build_interposer(root, "startup_return_interposer")),
            "MCP_CONSOLE_TEST_COMPLETION_ARMED": str(armed),
            "MCP_CONSOLE_TEST_COMPLETION_STARTED": str(reached.path),
            "MCP_CONSOLE_TEST_COMPLETION_RELEASE": str(release.path),
            "MCP_CONSOLE_TEST_COMPLETION_PARKED": str(parked.path),
        }
    )
    return reached, release


@requires(NATIVE_FIXTURES, PTHREAD_RUNTIME_PARKING, command("uv"))
@executions(DIRECT)
def test_restart_withholds_payload_on_pending_preparation_failure(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as resources:
        root = Path(temporary)
        fixture, started, unblock = checkpoint_uv_environment(root, "packaging")
        resources.callback(started.close)
        resources.callback(unblock.close)
        fixture["MCP_CONSOLE_TEST_UV_FAIL_AT_CHECKPOINT"] = "1"
        env = configured_python_environment(root, fixture)
        reached, release = gate_startup_return(root, resources, env)
        with McpClient(binary, execution.serve(), env, root) as client:
            try:
                client.initialize_and_list_tools()
                started.wait("preparing configured Python packages", client=client)
                client.send(python="original = 1", timeout_ms=0)
                assert last_tool_text(client).endswith(
                    "[running; poll with an empty send]"
                )
                unblock.release()
                reached.wait("prelaunch failed before startup readiness", client=client)
                failed = client.send(
                    control="restart",
                    python="x = 42",
                    stdin="unexpected\n",
                    timeout_ms=0,
                )
                assert failed["isError"] and "synthetic uv failure" in str(failed), (
                    failed
                )
            finally:
                release.release()
            assert not inspect(client)["prepared"]
            client.expect(
                '[input requested: ""]\nexpected\n',
                python="assert 'original' not in globals() and 'x' not in globals(); print(input())",
                stdin="expected\n",
            )
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_restart_waits_for_pending_preparation_failure(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fixture, started, release = checkpoint_uv_environment(root, "packaging")
        fixture["MCP_CONSOLE_TEST_UV_FAIL_AT_CHECKPOINT"] = "1"
        env = configured_python_environment(root, fixture)
        with (
            closing(started),
            closing(release),
            McpClient(binary, execution.serve(), env, root) as client,
        ):
            client.initialize_and_list_tools()
            started.wait("configured initial Python preparation")
            pending = client.start_send(
                control="restart", requirements={"action": "reset"}, python="x = 42"
            )
            client.await_received(pending)
            release.release()
            client.receive(pending)
            failed = pending["result"]
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            assert not inspect(client)["prepared"]
            client.expect(
                "recovered\n", python="assert 'x' not in globals(); print('recovered')"
            )
            return client.finish()


@requires(NATIVE_FIXTURES, POSIX, command("uv"))
@executions(DIRECT)
def test_cancelled_poll_restores_preparation_failure(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        root = Path(temporary)
        endpoint = root / "control.sock"
        recorded, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, recorded)
        with (
            closing(FifoCheckpoint.create(root / "result-reached")) as reached,
            closing(FifoCheckpoint.create(root / "result-release")) as release,
            closing(AllocationProfile(root)) as profile,
            McpClient(
                binary,
                execution.serve("--control-socket", str(endpoint)),
                env
                | profile.environment
                | {
                    "MCP_CONSOLE_TEST_RESULT_REACHED": str(reached.path),
                    "MCP_CONSOLE_TEST_RESULT_RELEASE": str(release.path),
                },
                root,
            ) as client,
        ):
            client.initialize_and_list_tools()
            assert not inspect(client)["prepared"]
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.expect("ready\n", session="alpha", python="print('ready')")
            profile.pause_results(True)
            try:
                pending = client.start_send()
                reached.wait(
                    "MCP poll holds the failed preparation reply", client=client
                )
                with ControlClient(endpoint) as control:
                    prepared = control.request(
                        op="prepare", requirements={"python": ["packaging"]}
                    )["result"]
                    restart = control.request(op="restart")
                cancel_held_result(client, pending, release)
            finally:
                profile.pause_results(False)
                release.release()
            assert "synthetic uv failure" in str(pending["result"]), pending
            assert prepared["status"] == "failed" and not prepared["prepared"], prepared
            assert (
                "error" in restart and restart["error"]["code"] == "execution_failed"
            ), restart
            failed = client.send(python="x = 42", stdin="unexpected\n")
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            client.expect(
                '[input requested: ""]\nexpected\n',
                python="assert 'x' not in globals(); print(input())",
                stdin="expected\n",
            )
            return TranscriptWithCompanions(
                client.finish(), {"control.yaml": control.transcript}
            )


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_failed_restart_reports_prelaunch_failure_once(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        recorded, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, recorded, resolution="explicit")
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            assert not inspect(client)["prepared"]
            failed = client.send(control="restart")
            assert failed["isError"] and "synthetic uv failure" in str(failed), failed
            assert "starting new worker" not in str(failed)
            retry = client.send(control="restart")
            assert retry["isError"] and "synthetic uv failure" in str(retry), retry
            assert "starting new worker" in str(retry)
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.expect(
                "recovered\n",
                requirements={"python": ["six"]},
                python="import packaging, six; print('recovered')",
            )
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_early_locked_request_waits_for_configured_startup(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checkpoint_env, started, release = checkpoint_uv_environment(root, "packaging")
        env = configured_python_environment(root, checkpoint_env)
        with (
            closing(started),
            closing(release),
            McpClient(binary, execution.serve(), env, root) as client,
        ):
            client.initialize_and_list_tools()
            started.wait("configured initial Python preparation")
            pending = client.start_send(
                control="restart",
                requirements={"action": "set", "python": ["six"]},
                python="early_cell_ran = True",
                stdin="withheld\n",
            )
            release.release()
            client.receive(pending)
            assert pending["result"].get(
                "isError"
            ) and "python.managed.resolution=fixed" in str(pending["result"]), pending
            startup = inspect(client)
            assert startup["requirements"]["python"] == ["packaging"] and startup[
                "requirements"
            ]["python_version"] == ["3.13"], startup
            client.expect(
                "configured startup retained\n",
                python="import packaging; assert 'early_cell_ran' not in globals(); print('configured startup retained')",
            )
            client.send(requirements={"action": "set", **startup["requirements"]})
            assert inspect(client) == startup
            return client.finish()


@requires(NATIVE_FIXTURES, PTHREAD_RUNTIME_PARKING, command("uv"))
@executions(DIRECT)
def test_rejects_stdin_after_failed_startup_closes_input(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as resources:
        root = Path(temporary)
        recorded, _ = recording_uv_environment(root, fail_requirement="packaging")
        env = configured_python_environment(root, recorded)
        reached, release = gate_startup_return(root, resources, env)
        with McpClient(binary, execution.serve(), env, root) as client:
            try:
                client.initialize_and_list_tools()
                reached.wait("prelaunch failed before startup readiness", client=client)
                failed = client.send(stdin="unexpected\n", timeout_ms=0)
                assert failed["isError"] and "synthetic uv failure" in str(failed), (
                    failed
                )
                rejected = client.send(stdin="lost\n", timeout_ms=0)
                assert rejected["isError"] and "stdin" in str(rejected), rejected
            finally:
                release.release()
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            client.expect(
                '[input requested: ""]\nretry\n',
                python="print(input())",
                stdin="retry\n",
            )
            return client.finish()


@requires(POSIX, command("uv"))
@executions(DIRECT)
def test_failed_initial_preparation_retries_locked_baseline(
    binary: Path, execution: Execution
) -> Transcript:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        recorded, uv_record = recording_uv_environment(
            root, fail_requirement="packaging"
        )
        env = configured_python_environment(root, recorded)
        with McpClient(binary, execution.serve(), env, root) as client:
            client.initialize_and_list_tools()
            pending = inspect(client)["requirements"]
            assert pending["python"] == ["packaging"]
            Path(recorded["MCP_CONSOLE_TEST_UV_FAILURE_MARKER"]).unlink()
            failed = client.send(stdin="unexpected\n")
            assert failed.get("isError") and "synthetic uv failure" in str(failed), (
                failed
            )
            client.expect("[prepared]", requirements={"action": "set", **pending})
            assert inspect(client)["prepared"]
            assert uv_tool_run_requirements(uv_record) == [["packaging"], ["packaging"]]
            configure(
                root, {"managed": {"packages": ["six"], "resolution": "implicit"}}
            )
            result = client.send(
                control="restart",
                requirements={"action": "set"},
                python="raise AssertionError('must not run')",
            )
            assert result.get("isError") and "python.managed.resolution=fixed" in str(
                result
            ), result
            startup = inspect(client)
            assert startup["requirements"]["python"] == ["packaging"] and startup[
                "requirements"
            ]["python_version"] == ["3.13"], startup
            client.expect(
                '[input requested: ""]\nexpected\n',
                python="import packaging; print(input())",
                stdin="expected\n",
            )
            baseline = uv_tool_run_requirements(uv_record)
            assert baseline == [["packaging"], ["packaging"]], baseline
            client.send(control="restart")
            client.expect(
                "startup still usable\n",
                python="import packaging; print('startup still usable')",
            )
            assert uv_tool_run_requirements(uv_record) == baseline
            return client.finish()
