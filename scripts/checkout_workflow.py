"""Shared ownership and run records for commands that mutate a source checkout."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import BinaryIO

LOCKS_ENV = "MCP_CONSOLE_CHECKOUT_LOCKS"
RUN_ENV = "MCP_CONSOLE_VALIDATION_RUN"
GROUP_ENV = "MCP_CONSOLE_VALIDATION_GROUP"
WINDOWS = sys.platform == "win32"
# Plain 3.14 can select a free-threaded build, which orjson rejects.
TEST_PYTHON = sys.executable if WINDOWS else "3.14+gil"
CANCELLATION_SIGNALS = (
    (signal.SIGINT, signal.SIGTERM, signal.SIGBREAK)
    if WINDOWS
    else (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
)
FAILURE = re.compile(
    r"^((?:client_server|server_relay|relay_worker|cli)/\S+::\S+): failed(?: in .*)?$"
)


@contextmanager
def exclusive(paths: list[Path], label: str, *, wait: bool = False) -> Iterator[None]:
    """Claim ownership, optionally waiting; descendants inherit the active token."""
    # Ownership and cleanup require this process to stay alive. The inherited
    # token admits synchronous children; it is not recovery after owner death.
    inherited = os.environ.get(LOCKS_ENV, "{}")
    tokens = json.loads(inherited)
    owner = ""
    # A nested owner must find its inherited lock before claiming a free one.
    for path in sorted(paths, key=lambda path: str(path) not in tokens):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+") as lock:
            try:
                lock_file(lock, wait=False)
            except BlockingIOError:
                # Windows byte-range locks also exclude diagnostic reads. Keep
                # the owner record after the locked byte, including for nested
                # packaging hooks using the same inherited ownership token.
                lock.seek(1 if WINDOWS else 0)
                # flock decides admission. Its separately published diagnostic
                # can be empty or stale while ownership changes hands.
                owner = lock.read()
                if (
                    str(path) in tokens
                    and owner
                    and json.loads(owner)["token"] == tokens[str(path)]
                ):
                    yield
                    return
                if not wait:
                    continue
                print(f"waiting for {label}", file=sys.stderr, flush=True)
                lock_file(lock, wait=True)
            token = uuid.uuid4().hex
            lock.seek(1 if WINDOWS else 0)
            lock.truncate()
            json.dump({"pid": os.getpid(), "command": sys.argv, "token": token}, lock)
            lock.flush()
            os.environ[LOCKS_ENV] = json.dumps(tokens | {str(path): token})
            try:
                yield
            finally:
                os.environ[LOCKS_ENV] = inherited
            return
    raise SystemExit(
        f"{label} is busy; retry after its owner finishes. Lock: {path}\n"
        f"Last recorded owner (may be stale): {owner or 'not yet recorded'}"
    )


@contextmanager
def checkout_owner(root: Path, *, wait: bool = False) -> Iterator[None]:
    # Installation tests rename target, so ownership must live outside it.
    with exclusive(
        [root.resolve() / ".dev-workflow/checkout.lock"], "checkout", wait=wait
    ):
        yield


def lock_file(lock, *, wait: bool) -> None:
    if WINDOWS:
        from checkout_windows import lock_file as native_lock

        native_lock(lock.fileno(), wait=wait)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


@contextmanager
def cancellation_blocked() -> Iterator[None]:
    if WINDOWS:
        previous = {
            number: signal.signal(number, signal.SIG_IGN)
            for number in CANCELLATION_SIGNALS
        }
        try:
            yield
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    else:
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def uv_test_script(script: str, *arguments: str) -> list[str]:
    return ["uv", "run", "--python", TEST_PYTHON, "--script", script, *arguments]


def r_executable(name: str) -> str | None:
    if home := os.environ.get("R_HOME"):
        executable = name + (".exe" if WINDOWS else "")
        candidates = [
            Path(home) / "bin" / executable,
            Path(home) / "bin/x64" / executable,
        ]
        return str(next((path for path in candidates if path.is_file()), candidates[0]))
    return shutil.which(name)


def wait_process(process: subprocess.Popen) -> int:
    if WINDOWS:
        from checkout_windows import wait_process as native_wait

        return native_wait(process)
    return process.wait()


def cache_directory() -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache"))
    if not cache.is_absolute():
        raise SystemExit("XDG_CACHE_HOME must be an absolute path")
    return cache.resolve()


def stop_phase(process: subprocess.Popen, *, owns_group: bool) -> None:
    def deliver(number: int) -> bool:
        try:
            if owns_group:
                os.killpg(process.pid, number)
            else:
                # Popen checks whether the child has been reaped. Its numeric
                # PID alone may already identify another process.
                process.send_signal(number)
        except ProcessLookupError:
            return False
        except PermissionError:
            if not owns_group:
                raise
            # macOS can deny signaling a group containing only zombies.
            # Confirm that no live member remains; other denials still fail.
            members = subprocess.check_output(
                ["/bin/ps", "-eo", "pgid=,stat="], text=True, timeout=5
            )
            if any(
                int(group) == process.pid and not state.startswith("Z")
                for group, state in (line.split() for line in members.splitlines())
            ):
                raise
            return False
        return True

    deadline = time.monotonic() + 5
    deliver(signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if owns_group:
        if not deliver(0):
            return
        # Group membership has no portable wait primitive once the leader exits.
        # Give remaining members the rest of the grace period without polling.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            print(
                "[cleanup] waiting for phase descendants", file=sys.stderr, flush=True
            )
            time.sleep(remaining)
        deliver(signal.SIGKILL)
    elif process.poll() is None:
        deliver(signal.SIGKILL)
    process.wait()


@contextmanager
def command_process(
    command: list[str],
    *,
    log: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    environment: dict[str, str] | None = None,
) -> Iterator[subprocess.Popen]:
    """Own command lifetime without intercepting its standard streams."""
    if WINDOWS:
        from checkout_windows import command_process as native_command

        command = [shutil.which(command[0]) or command[0], *command[1:]]
        with ExitStack() as stack:
            process = stack.enter_context(
                native_command(command, log=log, environment=environment)
            )
            try:
                yield process
            finally:
                with cancellation_blocked():
                    stack.close()
        return
    owns_group = os.environ.get(GROUP_ENV) != str(os.getpgrp())
    launch = (
        [sys.executable, str(Path(__file__).resolve()), "phase", *command]
        if owns_group
        else command
    )
    with subprocess.Popen(
        launch,
        stdout=stdout if stdout is not None else log,
        stderr=log,
        env=environment,
        start_new_session=owns_group,
    ) as process:
        try:
            yield process
        finally:
            # Cleanup is one critical section, including after normal exit.
            # Deliver pending cancellation only after retirement has finished.
            with cancellation_blocked():
                stop_phase(process, owns_group=owns_group)


def dev_executable(artifacts: BinaryIO) -> str:
    # Cargo can place a configured target under a triple. Never run a stale
    # executable left in the default directory.
    artifacts.seek(0)
    binaries = [
        message["executable"]
        for message in map(json.loads, artifacts)
        if message["reason"] == "compiler-artifact"
        and message["target"]["name"] == "mcp-console"
        and message["executable"]
    ]
    if len(binaries) != 1:
        raise RuntimeError("expected one mcp-console executable from Cargo")
    return binaries[0]


class Run:
    def __init__(self, root: Path, command: list[str]) -> None:
        runs = root / ".dev-workflow/runs"
        runs.mkdir(parents=True, exist_ok=True)
        self.directory = Path(
            tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=runs)
        )
        self.path = self.directory / "result.json"
        self.phase_number = 0
        self.started = time.monotonic()
        self.record = {
            "checkout": str(root),
            "command": command,
            "revision": None,
            "worktree_status": None,
            "parent_record": os.environ.get(RUN_ENV),
            "phases": [],
            "failing_selectors": [],
            "exit_status": None,
        }
        self.save()

    def capture_checkout(self) -> None:
        root = Path(self.record["checkout"])
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        revision = status = None
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() == root.resolve():
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True
            )
            changes = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=root,
                capture_output=True,
                text=True,
            )
            revision = head.stdout.strip() if head.returncode == 0 else None
            status = changes.stdout if changes.returncode == 0 else None
        self.record.update(revision=revision, worktree_status=status)
        self.save()

    def save(self) -> None:
        self.record["elapsed_seconds"] = time.monotonic() - self.started
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.record, indent=2) + "\n")
        for attempt in range(8):
            try:
                temporary.replace(self.path)
                break
            except PermissionError as error:
                if not WINDOWS or error.winerror not in {5, 32} or attempt == 7:
                    raise
                # Windows readers may briefly exclude deletion. There is no
                # notification when such a handle closes; bound the retries
                # and keep the preceding complete record until replacement.
                time.sleep(0.01 * 2**attempt)

    @contextmanager
    def phase(self, name: str, command: list[str]) -> Iterator[subprocess.Popen]:
        self.phase_number += 1
        log_path = self.directory / f"{self.phase_number:02}-{name}.log"
        environment = os.environ | {RUN_ENV: str(self.path)}
        timings = None
        if self.record["command"][0] == "test" and name == "transcripts":
            if binary := self.record.get("test_binary"):
                environment["MCP_CONSOLE_TEST_BINARY"] = binary
            timings = self.directory / "case-timings.jsonl"
            timings.touch()
            environment["MCP_CONSOLE_TEST_TIMINGS"] = str(timings)
            if WINDOWS:
                environment["PYTHONUTF8"] = "1"
        started = time.monotonic()
        status = 1
        process = None
        print(
            f"[{name}] {' '.join(command)}\nLog: {log_path}",
            file=sys.stderr,
            flush=True,
        )
        dev_build = name == "build" and self.record.get("build_profile") == "dev"
        try:
            with (
                log_path.open("wb") as log,
                tempfile.TemporaryFile() if dev_build else nullcontext() as artifacts,
                command_process(
                    command, log=log, stdout=artifacts, environment=environment
                ) as process,
            ):
                yield process
                if artifacts is not None and process.returncode == 0:
                    self.record["test_binary"] = dev_executable(artifacts)
        finally:
            if process is not None:
                status = process.returncode
            # Persist the completed phase before scanning or replaying its log.
            # Cancelling diagnostics must not erase the underlying result.
            self.record["phases"].append(
                {
                    "name": name,
                    "command": command,
                    "log": str(log_path),
                    "elapsed_seconds": time.monotonic() - started,
                    "exit_status": status,
                    **({"case_timings": str(timings)} if timings else {}),
                }
            )
            self.record["phases"].sort(key=lambda phase: phase["log"])
            self.save()
            failures = []
            rerun_seen = False
            with log_path.open(errors="replace") as log:
                for line in log:
                    if match := FAILURE.fullmatch(line.strip()):
                        failures.append(match[1])
                    elif line.startswith("rerun: scripts/test "):
                        rerun_seen = True
            self.record["failing_selectors"] = sorted(
                set(self.record["failing_selectors"] + failures)
            )
            self.save()
            if status:
                with log_path.open(errors="replace") as log:
                    for line in log:
                        sys.stderr.write(line)
            if not rerun_seen:
                for case in failures:
                    print(f"rerun: scripts/test {case}", file=sys.stderr)
            print(
                f"[{name}] exit {status}; log: {log_path}", file=sys.stderr, flush=True
            )

    def parallel(self, suites: list[tuple[str, list[str]]]) -> int:
        with ExitStack() as active:
            children = []
            pending = {}
            for name, command in suites:
                scope = active.enter_context(ExitStack())
                process = scope.enter_context(self.phase(name, command))
                children.append(process)
                pending[process.pid] = scope
            # These suites are the checker's only children. Observe exits in
            # completion order, leaving each PID claimed until its phase closes.
            while pending:
                exited = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT)
                pending.pop(exited.si_pid).close()
        # Keep the serial check's exit code regardless of completion order.
        return next((child.returncode for child in children if child.returncode), 0)


def main(
    *, native_selectors: list[str] | None = None, run_transcripts: bool = True
) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("mode", choices=("check", "check-core", "test", "run", "phase"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.mode in {"check", "check-core"} and options.arguments not in (
        [],
        ["--quick"],
        ["--pr"],
        ["--full"],
    ):
        parser.error(f"{options.mode} accepts --full, --pr or --quick (the default)")
    full = options.arguments == ["--full"]
    profile = options.arguments if full or options.arguments == ["--pr"] else []
    if options.mode in {"run", "phase"} and not options.arguments:
        parser.error("run requires a command")
    root = Path(__file__).resolve().parent.parent
    os.chdir(root)
    if options.mode == "phase":
        # The new session has its final group identity here, before exec.
        # Nested workflows keep this group so the outer owner can retire it.
        os.environ[GROUP_ENV] = str(os.getpgrp())
        os.execvp(options.arguments[0], options.arguments)
    tooling = [
        ("build-version-tests", [sys.executable, "tests/build_version.py"]),
        ("release-tests", [sys.executable, "tests/release.py"]),
        ("staging-tests", [sys.executable, "tests/staging.py"]),
        ("runner-tests", uv_test_script("tests/transcript_runner.py")),
        ("workflow-tests", [sys.executable, "tests/workflow.py"]),
        ("format-tests", [sys.executable, "tests/format.py"]),
        ("development-tests", [sys.executable, "tests/development.py"]),
        ("client-tests", uv_test_script("tests/mcp_client.py")),
    ]
    if WINDOWS:
        tooling = [
            ("build-version-tests", [sys.executable, "tests/build_version.py"]),
            ("workflow-tests", [sys.executable, "tests/windows_workflow.py"]),
            ("format-tests", [sys.executable, "tests/format.py"]),
            ("development-tests", [sys.executable, "tests/development.py"]),
            ("runner-tests", ["uv", "run", "--script", "tests/transcript_runner.py"]),
            ("client-tests", ["uv", "run", "--script", "tests/mcp_client.py"]),
            ("release-tests", [sys.executable, "tests/release.py"]),
        ]
    # Windows and Python before 3.13 on macOS lack non-reaping waitid.
    tooling_steps = [tooling] if hasattr(os, "waitid") else tooling
    core = [
        ("runtime-sources", [sys.executable, "scripts/validate_runtime_sources.py"]),
        *(tooling_steps if full else []),
        (
            "architecture",
            [
                sys.executable,
                "tests/architecture.py",
                *([] if profile or WINDOWS else ["SandboxProcessBoundaryTests"]),
            ],
        ),
        ("rust-format", ["cargo", "fmt", "--all", "--check"]),
        (
            "clippy",
            [
                "cargo",
                "clippy",
                "--all-targets",
                "--all-features",
                "--",
                "-D",
                "warnings",
            ],
        ),
        ("rust-tests", ["cargo", "test", "--all-targets", "--all-features"]),
    ]
    plans = {
        "check": [
            *(
                []
                if WINDOWS
                else [("stage", [sys.executable, "scripts/stage-sandbox-runner"])]
            ),
            (
                "core",
                [sys.executable, "scripts/check-core", *profile],
            ),
            (
                "native-tests" if WINDOWS else "transcripts",
                [sys.executable, "scripts/test", *profile],
            ),
            *(
                [
                    (
                        "installation",
                        [
                            sys.executable,
                            "tests/windows_install.py"
                            if WINDOWS
                            else "tests/install.py",
                        ],
                    )
                ]
                if full
                else []
            ),
        ],
        "check-core": core,
        "test": [],
    }

    if options.mode == "test":
        tests = plans["test"]
        if not os.environ.get("MCP_CONSOLE_TEST_BINARY"):
            flags = [] if WINDOWS else ["--release"]
            if options.dev:
                flags = [
                    "--locked",
                    "--config",
                    "profile.dev.debug=0",
                    "--message-format=json-render-diagnostics",
                ]
            tests.append(
                (
                    "build",
                    [
                        "cargo",
                        "build",
                        *flags,
                        "--target-dir",
                        "target",
                    ],
                )
            )
        # The Windows runner owns native selection. An empty list runs all
        # native tests. Boundary selectors enter here via the shared runner.
        if native_selectors is not None:
            tests.append(
                (
                    "native-tests",
                    [sys.executable, "tests/windows.py", "-v", *native_selectors],
                )
            )
        if run_transcripts:
            tests.append(
                (
                    "transcripts",
                    uv_test_script("tests/boundaries/_run.py", *options.arguments),
                )
            )

    cancelling = False

    def interrupted(number: int, _frame: object) -> None:
        nonlocal cancelling
        if not cancelling:
            cancelling = True
            raise SystemExit(128 + number)

    with ExitStack() as stack:
        stack.enter_context(checkout_owner(root))
        run = (
            None
            if options.mode == "run"
            else Run(root, [options.mode, *options.arguments])
        )
        status = 1
        try:
            # Arm cancellation only inside the initial record's finalization
            # scope. Git metadata collection can block or be interrupted.
            for number in CANCELLATION_SIGNALS:
                previous = signal.signal(number, interrupted)
                stack.callback(signal.signal, number, previous)
            if run is None:
                with command_process(options.arguments) as process:
                    status = wait_process(process)
                raise SystemExit(128 - status if status < 0 else status)
            if options.dev:
                run.record["build_profile"] = "dev"
            run.capture_checkout()
            for step in plans[options.mode]:
                if isinstance(step, list):
                    result = run.parallel(step)
                else:
                    with run.phase(*step) as process:
                        result = wait_process(process)
                if result:
                    status = 128 - result if result < 0 else result
                    break
            else:
                # A successful child can still be followed by a failure in
                # cleanup or diagnostics. Only a completed plan has passed.
                status = 0
        except SystemExit as error:
            status = error.code
            raise
        except KeyboardInterrupt:
            status = 130
            raise
        finally:
            if run is not None:
                # Work and retirement have ended. Freeze their status through
                # publication and process exit; a late signal cannot contradict
                # the completed record. Deliberately do not unblock before exit.
                if WINDOWS:
                    for number in CANCELLATION_SIGNALS:
                        signal.signal(number, signal.SIG_IGN)
                else:
                    signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
                run.record["exit_status"] = status
                run.save()
                print(f"Validation record: {run.path}", file=sys.stderr, flush=True)
        raise SystemExit(status)


if __name__ == "__main__":
    main()
