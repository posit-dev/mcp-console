"""Public Windows configuration and capability-selected MXC acceptance."""

import ctypes
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from functools import cache
from pathlib import Path
from textwrap import dedent
from support.installation import native_console
from support.normalization import code
from support.public_configuration import INVALID_CONFIGURATIONS
from support.r import r_duckdb_snapshot_environment
from support.windows_mxc import requires_mxc
from support.windows_firewall import application_rules

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(
    os.environ.get("MCP_CONSOLE_TEST_BINARY", ROOT / "target/debug/mcp-console.exe")
)


@contextmanager
def workspace(parent: Path | None = None):
    # Use ordinary inherited ACLs so filesystem-policy tests are independent
    # of Python's version-specific temporary-directory hardening.
    root = (
        parent or Path(tempfile.gettempdir())
    ) / f"console sandbox {uuid.uuid4().hex}"
    root.mkdir()

    def remove_completed_file(function, path, error):
        # Completed recording files are deliberately read-only. Clear that
        # attribute only when deleting a regular file in this owned fixture.
        mode = os.lstat(path).st_mode
        if (
            isinstance(error, PermissionError)
            and function is os.unlink
            and stat.S_ISREG(mode)
            and not mode & stat.S_IWRITE
        ):
            os.chmod(path, mode | stat.S_IWRITE)
            function(path)
        else:
            raise error

    try:
        yield root
    finally:
        # Windows can retain an executable's image mapping briefly after its
        # waited-for process exits. Retry only that sharing violation.
        deadline = time.monotonic() + 5
        while True:
            try:
                shutil.rmtree(root, onexc=remove_completed_file)
                break
            except OSError as error:
                if error.winerror != 32 or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


@contextmanager
def without_backup_privileges():
    # Elevated test hosts can otherwise bypass the fixture's directory ACL.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.c_void_p

    class Luid(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]

    class Privilege(ctypes.Structure):
        _fields_ = [("luid", Luid), ("attributes", wintypes.DWORD)]

    class Privileges(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("entries", Privilege * 2)]

    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    security.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    security.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        pointer,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    security.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE,
        wintypes.BOOL,
        pointer,
        wintypes.DWORD,
        pointer,
        pointer,
    ]
    security.LookupPrivilegeValueW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(Luid),
    ]
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(
        kernel.GetCurrentProcess(), 0x28, ctypes.byref(token)
    ):
        raise ctypes.WinError()
    previous = None
    try:
        size = wintypes.DWORD()
        security.GetTokenInformation(token, 3, None, 0, ctypes.byref(size))
        state = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 3, state, size, ctypes.byref(size)):
            raise ctypes.WinError()
        previous = state
        requested = Privileges(count=2)
        for entry, name in zip(
            requested.entries, ("SeBackupPrivilege", "SeRestorePrivilege")
        ):
            if not security.LookupPrivilegeValueW(None, name, ctypes.byref(entry.luid)):
                raise ctypes.WinError()
        if not security.AdjustTokenPrivileges(
            token, False, ctypes.byref(requested), 0, None, None
        ):
            raise ctypes.WinError()
        yield
    finally:
        if previous is not None:
            if not security.AdjustTokenPrivileges(
                token, False, previous, 0, None, None
            ):
                raise ctypes.WinError()
        kernel.CloseHandle(token)


@contextmanager
def deny_directory_access(directory: Path, rights: str):
    # Retain ACL access before the fixture denies metadata reads.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        pointer,
        wintypes.DWORD,
        wintypes.DWORD,
        pointer,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [pointer]
    security.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        pointer,
        pointer,
        ctypes.POINTER(pointer),
        pointer,
        ctypes.POINTER(pointer),
    ]
    security.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        pointer,
        pointer,
        pointer,
        pointer,
    ]
    handle = kernel.CreateFileW(str(directory), 0x60000, 7, None, 3, 0x02000000, None)
    if handle == pointer(-1).value:
        raise ctypes.WinError()
    original_acl, original_descriptor = pointer(), pointer()
    try:
        status = security.GetSecurityInfo(
            handle,
            1,
            4,
            None,
            None,
            ctypes.byref(original_acl),
            None,
            ctypes.byref(original_descriptor),
        )
        if status:
            raise ctypes.WinError(status)
        subprocess.run(
            ["icacls", str(directory), "/deny", f"*S-1-1-0:({rights})"],
            check=True,
            capture_output=True,
            timeout=30,
        )
        yield kernel
    finally:
        status = 0
        if original_descriptor.value:
            status = security.SetSecurityInfo(
                handle, 1, 4, None, None, original_acl, None
            )
            kernel.LocalFree(original_descriptor)
        kernel.CloseHandle(handle)
        if status:
            raise ctypes.WinError(status)


@cache
def worker_dependency_cache():
    return tempfile.TemporaryDirectory(prefix="console-worker-cache-")


def worker_session(environment=None, *, overrides=(), **options):
    """Select required R providers for the worker permission contracts."""
    from windows import Session

    environment = dict(os.environ if environment is None else environment)
    environment.setdefault("MCP_CONSOLE_CACHE_DIR", worker_dependency_cache().name)
    # Keep explicit compatibility selections, including managed Python.
    python_default = (
        ()
        if environment.get("RETICULATE_PYTHON")
        else ("python=" + json.dumps(sys.executable),)
    )
    return Session(
        environment,
        overrides=("r.packages=[]", *python_default, *overrides),
        **options,
    )


def python_sandbox_session(temporary_root: Path):
    # Exercise the installed Python worker even on hosts with discoverable R.
    environment = dict(
        os.environ,
        PATH=str(Path(os.environ["SystemRoot"]) / "System32"),
        RETICULATE_PYTHON=sys.executable,
    )
    environment.pop("R_HOME", None)
    return worker_session(
        environment,
        sandbox=True,
        temporary_root=temporary_root,
        overrides=['sandbox.network="enabled"'],
    )


@unittest.skipUnless(os.name == "nt", "native Windows sandbox")
class WindowsSandbox(unittest.TestCase):
    @requires_mxc(BINARY)
    def test_command_prompt_metadata_does_not_prevent_launch(self):
        with workspace() as root:
            script = root / "launch.cmd"
            # An external command makes CMD add hidden =ExitCode metadata.
            script.write_bytes(
                b"@echo off\r\n"
                b'"%CONSOLE_COMMAND%" --version >nul\r\n'
                b"if errorlevel 1 exit /b %errorlevel%\r\n"
                b'"%CONSOLE_COMMAND%" sandbox --runner-config-env TEST_POLICY -- '
                b'"%CONSOLE_NATIVE%" --version\r\n'
            )
            result = subprocess.run(
                [
                    str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
                    "/d",
                    "/c",
                    str(script),
                ],
                cwd=root,
                env=os.environ
                | {
                    "CONSOLE_COMMAND": str(BINARY),
                    "CONSOLE_NATIVE": str(native_console(BINARY)),
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_POLICY": json.dumps(
                        {"extends": ":read-only", "network": "enabled"}
                    ),
                },
                capture_output=True,
                timeout=30,
            )
            self.assertEqual((result.returncode, result.stderr), (0, b""))
            self.assertEqual(
                result.stdout, subprocess.check_output([str(BINARY), "--version"])
            )

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_native_r_startup_is_contained_and_reread_on_restart(self):
        with workspace() as root:
            home = root / "home"
            home.mkdir()
            environ = home / ".Renviron"
            environ.write_text("CONSOLE_NATIVE_STARTUP=first\n")
            profile = home / ".Rprofile"
            profile.write_text(
                # fmt: r
                code("""
                    native_value <- Sys.getenv("CONSOLE_NATIVE_STARTUP")
                    native_allowed <- file.path(tempdir(), "native-allowed")
                    writeLines(native_value, native_allowed)
                    native_blocked <- tryCatch(
                      {
                        suppressWarnings(writeLines(
                          "forbidden",
                          Sys.getenv("CONSOLE_NATIVE_FORBIDDEN")
                        ))
                        FALSE
                      },
                      error = function(error) TRUE
                    )
                    stopifnot(native_blocked)
                    options(width = 73L)
                    .First <- function() cat("native Windows startup\\n")
                    """)
            )
            environment = dict(
                os.environ,
                HOME=str(home),
                R_USER=str(home),
                R_ENVIRON=os.devnull,
                R_PROFILE=os.devnull,
                R_ENVIRON_USER=str(environ),
                R_PROFILE_USER=str(profile),
                MCP_CONSOLE_LANGUAGES="r",
                CONSOLE_NATIVE_FORBIDDEN=str(root / "forbidden"),
            )
            session = worker_session(
                environment, sandbox=True, use_r_startup_files=True
            )
            try:
                session.initialize()
                # fmt: r
                check = code("""
                    stopifnot(
                      native_blocked,
                      file.exists(native_allowed),
                      identical(getOption("width"), 73L),
                      identical(readLines(native_allowed), native_value)
                    )
                    cat(native_value)
                    """)
                self.assertIn("first", json.dumps(session.send(r=check)))
                self.assertFalse((root / "forbidden").exists())
                environ.write_text("CONSOLE_NATIVE_STARTUP=edited\n")
                result = session.send(control="restart", r=check)
                self.assertIn("edited", json.dumps(result))
                self.assertFalse((root / "forbidden").exists())
            finally:
                session.close()

    @unittest.skipUnless(shutil.which("uv"), "requires uv")
    @requires_mxc(BINARY)
    def test_console_cache_paths_reach_resolver_and_worker(self):
        self.console_cache_paths(profile_fallback=False)

    @unittest.skipUnless(shutil.which("uv"), "requires uv")
    @requires_mxc(BINARY)
    def test_console_cache_falls_back_to_userprofile_after_relative_home(self):
        self.console_cache_paths(profile_fallback=True)

    def console_cache_paths(self, *, profile_fallback: bool):
        from support.resolvers import preseeded_duckdb_python

        with workspace() as root:
            python = preseeded_duckdb_python(root)
            # Probe preparation and inspection under their resolver grants.
            subprocess.run(
                [
                    "rustc",
                    str(ROOT / "tests/fixtures/windows_resolver.rs"),
                    "-o",
                    str(root / "uv.exe"),
                ],
                check=True,
            )
            local = (
                root / "account/AppData/Local" if profile_fallback else root / "local"
            )
            cache = local / "mcp-console/cache/dependencies"
            environment = dict(
                os.environ,
                PATH=str(root),
                LOCALAPPDATA=str(local),
                UV_CACHE_DIR=str(root / "host-uv"),
                IR_CACHE_DIR=str(root / "host-ir"),
                CACHE_TEST_ROOT=str(cache),
                TEST_RESOLVER_CACHE_PROBE="1",
                TEST_RESOLVER_RECORD=str(cache / "resolver-commands.jsonl"),
                TEST_RESOLVER_PYTHON=str(python),
            )
            for name in (
                "XDG_CACHE_HOME",
                "R_HOME",
                "RETICULATE_PYTHON",
                "RETICULATE_UV",
            ):
                environment.pop(name, None)
            if profile_fallback:
                environment.pop("LOCALAPPDATA")
                environment.update(
                    HOME="relative-home", USERPROFILE=str(root / "account")
                )
            session = worker_session(
                os.environ,
                sandbox=True,
                temporary_root=root,
                overrides=[
                    'python={"managed":{}}',
                    'sandbox.network="enabled"',
                    "inherit_environment=false",
                    "environment=" + json.dumps(environment),
                ],
            )
            try:
                session.initialize()
                result = session.send(
                    python=dedent("""
                        import os
                        from pathlib import Path

                        root = Path(os.environ["CACHE_TEST_ROOT"])
                        for name in ("UV_CACHE_DIR", "IR_CACHE_DIR", "R_USER_CACHE_DIR", "RENV_PATHS_CACHE", "PYTHONUSERBASE"):
                            assert Path(os.environ[name]).is_relative_to(root)
                        assert Path(os.environ["UV_CACHE_DIR"]).joinpath("resolver-probe").read_text() == "prepared"
                        print("Console caches retained")
                        """)
                )
                self.assertIn("Console caches retained", json.dumps(result), result)
            finally:
                session.close()
            self.assertFalse((root / "host-uv").exists())
            self.assertFalse((root / "host-ir").exists())

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_network_enabled_sql(self):
        from windows import exercise_r_sql

        session = worker_session(
            r_duckdb_snapshot_environment(),
            sandbox=True,
            overrides=['sandbox.network="enabled"'],
        )
        try:
            session.initialize()
            exercise_r_sql(session)
        finally:
            session.close()

    @requires_mxc(BINARY)
    def test_network_enabled_python_sql(self):
        from windows import exercise_sql_interrupt
        from support.resolvers import expose_uv

        with workspace() as root:
            expose_uv(root)
            environment = dict(
                os.environ,
                PATH=os.pathsep.join(
                    [
                        str(root),
                        str(Path(sys.executable).parent),
                        str(Path(os.environ["SystemRoot"]) / "System32"),
                    ]
                ),
                RETICULATE_PYTHON="managed",
            )
            environment.pop("R_HOME", None)
            session = worker_session(
                environment,
                sandbox=True,
                overrides=[
                    'python={packages: ["duckdb==1.5.6"], version: "3.14"}',
                    'sandbox.network="enabled"',
                    'environment={mcp_console_managed_tempdir: "0", mcp_console_matplotlib_cache: "project"}',
                ],
            )
            try:
                session.initialize()
                session.request("tools/list", {})
                session.expect(
                    "managed SQL storage retained",
                    # fmt: python
                    python=code("""
                        import os
                        from pathlib import Path

                        assert os.environ["MCP_CONSOLE_MANAGED_TEMPDIR"] == "1"
                        assert "MCP_CONSOLE_MATPLOTLIB_CACHE" not in os.environ
                        connection = _console.sql_connection()
                        storage = Path(os.environ["TMPDIR"]) / "mcp-console-duckdb"
                        for setting, child in (
                            ("temp_directory", "spill"),
                            ("secret_directory", "stored-secrets"),
                        ):
                            selected = connection.execute(f"SELECT current_setting('{setting}')").fetchone()[0]
                            assert Path(selected) == storage / child, selected
                        print("managed SQL storage retained")
                        """),
                )
                session.expect("1234567", sql="SELECT 1234567 AS answer")
                session.expect(
                    "Count", sql="CREATE TABLE retained AS SELECT 1234567 AS answer"
                )
                exercise_sql_interrupt(session)
                session.expect(
                    "1234567", control="restart", sql="SELECT 1234567 AS answer"
                )
            finally:
                session.close()

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_network_enabled_input_and_interrupt(self):
        from windows import exercise_input_and_interrupt

        with workspace():
            session = worker_session(
                sandbox=True,
                overrides=[
                    'sandbox.network="enabled"',
                ],
            )
            try:
                session.initialize()
                exercise_input_and_interrupt(session)
            finally:
                session.close()

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_network_enabled_idle_later_callbacks(self):
        from windows import exercise_later_callbacks

        with workspace():
            session = worker_session(
                sandbox=True,
                overrides=[
                    'sandbox.network="enabled"',
                ],
            )
            try:
                session.initialize()
                exercise_later_callbacks(session)
            finally:
                session.close()

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_input_and_interrupt_with_private_installation(self):
        # A private bundle outside the user's profile models hosted CI's
        # nonstandard installation paths, without relying on another drive.
        public = Path(os.environ["PUBLIC"]).resolve()
        with tempfile.TemporaryDirectory(
            prefix="console-ci-assets-", dir=public
        ) as directory:
            prefix = Path(directory).resolve()
            self.assertTrue(prefix.is_relative_to(public))
            owner = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
            subprocess.run(
                [
                    "icacls",
                    str(prefix),
                    "/inheritance:r",
                    "/grant:r",
                    f"{owner}:(OI)(CI)F",
                    "*S-1-5-18:(OI)(CI)F",
                    "*S-1-5-32-544:(OI)(CI)F",
                ],
                check=True,
                capture_output=True,
            )
            source = native_console(BINARY)
            (prefix / "bin").mkdir()
            binary = prefix / "bin/mcp-console.exe"
            shutil.copy2(source, binary)
            for relative in ("libexec", "share"):
                assets = source.resolve().parent.parent / relative
                if assets.exists():
                    shutil.copytree(assets, prefix / relative)
            companions = list(prefix.rglob("mcp-console-sandbox.exe"))
            self.assertEqual(application_rules(companions), {})
            result = subprocess.run(
                [
                    sys.executable,
                    ROOT / "tests/windows.py",
                    "WindowsSandbox.test_network_restricted_input_and_interrupt",
                ],
                cwd=ROOT,
                env=os.environ
                | {
                    "MCP_CONSOLE_TEST_BINARY": str(binary),
                    "MCP_CONSOLE_TEST_NATIVE_BINARY": str(binary),
                    "MCP_CONSOLE_CACHE_DIR": worker_dependency_cache().name,
                },
                capture_output=True,
                timeout=240,
            )
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            self.assertEqual(application_rules(companions), {})

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_network_restricted_input_and_interrupt(self):
        from windows import exercise_input_and_interrupt

        session = worker_session(
            sandbox=True,
            overrides=[
                'sandbox.network="restricted"',
            ],
        )
        try:
            session.initialize()
            exercise_input_and_interrupt(session)
        finally:
            session.close()

    @requires_mxc(BINARY)
    def test_network_enabled_allows_loopback_exchange(self):
        with workspace():
            session = worker_session(
                sandbox=True,
                overrides=[
                    'sandbox.network="enabled"',
                ],
            )
            try:
                session.initialize()
                # Complete runtime startup before starting the networking deadline.
                session.expect("[done]", python="pass")
                # This socket tests networking itself; ordinary sequencing uses
                # public stdin or host-only named pipes.
                with socket.create_server(("127.0.0.1", 0)) as listener:
                    listener.settimeout(10)
                    session.send(
                        # fmt: python
                        python=dedent(f"""
                            import socket

                            with socket.create_connection(
                                ("127.0.0.1", {listener.getsockname()[1]}), timeout=10
                            ) as peer:
                                peer.sendall(b"loopback request")
                                with peer.makefile("rb") as response:
                                    print(response.read().decode())
                            """),
                        timeout_ms=0,
                    )
                    with listener.accept()[0] as peer:
                        peer.settimeout(10)
                        request = peer.makefile("rb")
                        with request:
                            self.assertEqual(request.read(16), b"loopback request")
                        peer.sendall(b"loopback reply")
                    result = session.expect("loopback reply")
                    self.assertFalse(result.get("isError"), result)
            finally:
                session.close()

    @unittest.skipUnless(os.environ.get("R_HOME"), "configured R runtime")
    @requires_mxc(BINARY)
    def test_r_uses_private_storage_and_preserves_state(self):
        with workspace():
            session = worker_session(
                sandbox=True,
                overrides=[
                    'sandbox.network="enabled"',
                ],
            )
            try:
                session.initialize()
                result = session.send(
                    r=dedent("""
                        value <- 40L
                        path <- file.path(tempdir(), "allowed.txt")
                        writeLines("private", path)
                        cat(value + 2L, readLines(path))
                        """)
                )
                self.assertIn("42 private", json.dumps(result), result)
                result = session.send(r="value + 3L")
                self.assertIn("43", json.dumps(result))
                result = session.send(control="restart", r='exists("value")')
                self.assertIn("FALSE", json.dumps(result))
            finally:
                session.close()

    def test_modified_companion_is_rejected_before_execution(self):
        with workspace() as root:
            native = native_console(BINARY)
            source = native.resolve().parent.parent
            (root / "bin").mkdir()
            shutil.copy2(native, root / "bin/mcp-console.exe")
            for directory in ("libexec", "share"):
                if (source / directory).exists():
                    shutil.copytree(source / directory, root / directory)
            helpers = list((root / "libexec").rglob("mcp-console-sandbox.exe"))
            self.assertTrue(helpers)
            for helper in helpers:
                with helper.open("ab") as stream:
                    stream.write(b"modified")
            result = subprocess.run(
                [
                    str(root / "bin/mcp-console.exe"),
                    "sandbox",
                    "--no-config",
                    "--",
                    "cmd.exe",
                    "/c",
                    "echo launched",
                ],
                check=False,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertIn(
                b"private artifact does not match this installation", result.stderr
            )

    @requires_mxc(BINARY)
    def test_first_python_send_from_short_profile_directory(self):
        profile = Path(os.environ["USERPROFILE"])
        short_name = ctypes.create_unicode_buffer(32768)
        get_short_name = ctypes.windll.kernel32.GetShortPathNameW
        get_short_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        get_short_name.restype = wintypes.DWORD
        length = get_short_name(str(profile), short_name, len(short_name))
        self.assertGreater(length, 0, ctypes.WinError())
        self.assertLess(length, len(short_name))
        if short_name.value.casefold() == str(profile).casefold():
            self.skipTest("user profile has no 8.3 alias")
        temporary = Path(short_name.value) / "AppData/Local/Temp"
        session = python_sandbox_session(temporary)
        try:
            session.initialize()
            result = session.send(python="print(6 * 7)")
            self.assertFalse(result.get("isError"), result)
            self.assertIn("42", json.dumps(result))
        except Exception:
            # Keep the failed cold startup's journal before fixture cleanup.
            recordings = Path(session.directory.name) / ".agents/console/sessions"
            for recording in sorted(recordings.glob("*")):
                for path in [
                    recording / "capture/events.jsonl",
                    *sorted(recording.glob("capture/sessions/*/*.txt")),
                ]:
                    if path.is_file():
                        sys.stderr.write(
                            f"\n{path}\n{path.read_text(encoding='utf-8')}\n"
                        )
            raise
        finally:
            session.close()

    @requires_mxc(BINARY)
    def test_python_state_and_restart_with_private_temporary_storage(self):
        with workspace() as root:
            session = python_sandbox_session(root)
            try:
                session.initialize()
                result = session.send(
                    python=dedent("""
                        import os, tempfile
                        answer = 41
                        print(answer + 1, os.environ['MCP_CONSOLE_SANDBOX'])
                        print(tempfile.gettempdir())
                        """)
                )
                self.assertNotIn('"isError": true', json.dumps(result), result)
                self.assertIn("42 1", json.dumps(result))
                result = session.send(
                    python=dedent("""
                    print(answer + 2)
                    open('denied.txt', 'w')
                    """)
                )
                self.assertIn("43", json.dumps(result))
                self.assertIn("PermissionError", json.dumps(result))
                self.assertFalse((Path(session.directory.name) / "denied.txt").exists())
                result = session.send(
                    python=dedent("""
                        import subprocess, sys
                        child = subprocess.Popen(
                            [sys.executable, '-c', 'import time; time.sleep(120)'],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        print('DESCENDANT', child.pid)
                        """)
                )
                import re

                pid = int(re.search(r"DESCENDANT (\d+)", json.dumps(result)).group(1))
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [
                    wintypes.DWORD,
                    wintypes.BOOL,
                    wintypes.DWORD,
                ]
                kernel.OpenProcess.restype = wintypes.HANDLE
                kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                handle = kernel.OpenProcess(0x100000, False, pid)
                self.assertTrue(handle)
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258)
                    result = session.send(
                        control="restart", python="print('answer' in globals())"
                    )
                    self.assertIn("False", json.dumps(result))
                    self.assertEqual(
                        kernel.WaitForSingleObject(handle, 0),
                        0,
                        "restart preceded descendant retirement",
                    )
                finally:
                    kernel.CloseHandle(handle)
            finally:
                session.close()

    @requires_mxc(BINARY)
    def test_writable_junction_grants_its_target(self):
        # fmt: python
        program = code("""
            import errno
            from pathlib import Path

            _ = Path("direct").write_text("allowed")
            _ = Path("../shortcut/through-junction").write_text("allowed")
            for operation, arguments in (
                (Path("locked").write_text, ("blocked",)),
                (Path("../shortcut/locked").write_text, ("blocked",)),
                (Path("pending").write_text, ("blocked",)),
                (Path("../shortcut/pending").write_text, ("blocked",)),
                (Path("secret").read_text, ()),
                (Path("../shortcut/secret").read_text, ()),
                (Path("../outside").write_text, ("blocked",)),
            ):
                try:
                    _ = operation(*arguments)
                except OSError as error:
                    assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
                else:
                    raise AssertionError(operation)
            print("junction alone grants target writes; target restrictions retained")
            """)
        with workspace() as root:
            root = root.resolve(strict=True)
            target = root / "real"
            target.mkdir()
            (target / "locked").write_text("original")
            (target / "secret").write_text("private")
            alias = root / "shortcut"
            subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c", "mklink", "/j", alias, target],
                check=True,
                capture_output=True,
            )
            for source in ("filesystem.read_write", "--writable-root"):
                with self.subTest(source=source):
                    filesystem = {
                        "read_only": [str(target / "locked"), str(target / "pending")],
                        "deny": [str(target / "secret")],
                    }
                    options = []
                    if source == "filesystem.read_write":
                        filesystem["read_write"] = [str(alias)]
                    else:
                        options = ["--writable-root", str(alias)]
                    policy = {
                        "sandbox": {
                            "profile": "read_only",
                            "filesystem": filesystem,
                            "network": "enabled",
                        }
                    }
                    result = subprocess.run(
                        [
                            str(BINARY),
                            "sandbox",
                            "--config-env",
                            "TEST_POLICY",
                            *options,
                            "--",
                            sys.executable,
                            "-c",
                            program,
                        ],
                        cwd=target,
                        env=dict(os.environ, TEST_POLICY=json.dumps(policy)),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result)
                    self.assertEqual(result.stderr, "", result)
                    self.assertEqual((target / "direct").read_text(), "allowed")
                    self.assertEqual(
                        (target / "through-junction").read_text(), "allowed"
                    )
                    self.assertEqual((target / "locked").read_text(), "original")
                    self.assertEqual((target / "secret").read_text(), "private")
                    self.assertFalse((target / "pending").exists())
                    self.assertFalse((root / "outside").exists())

            for name, filesystem, diagnostic in (
                (
                    "restriction through junction",
                    {
                        "read_write": [str(alias)],
                        "read_only": [str(alias / "locked")],
                    },
                    "target path",
                ),
                (
                    "parent traversal through junction",
                    {"read_write": [str(alias / ".." / "real")]},
                    "parent traversal",
                ),
            ):
                with self.subTest(scenario=name):
                    policy["sandbox"]["filesystem"] = filesystem
                    rejected = subprocess.run(
                        [
                            str(BINARY),
                            "sandbox",
                            "--config-env",
                            "TEST_POLICY",
                            "--",
                            sys.executable,
                            "-c",
                            "print('unexpectedly started')",
                        ],
                        cwd=target,
                        env=dict(os.environ, TEST_POLICY=json.dumps(policy)),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertNotEqual(rejected.returncode, 0, rejected)
                    self.assertEqual(rejected.stdout, "", rejected)
                    self.assertIn(diagnostic, rejected.stderr)

    def test_direct_alias_restriction_needs_no_attributes_above_target(self):
        with workspace() as root, without_backup_privileges():
            root = root.resolve(strict=True)
            parent = root / "blocked"
            target = parent / "target"
            target.mkdir(parents=True)
            alias = root / "shortcut"
            other = root / "other-target"
            other.mkdir()
            other_alias = root / "other-shortcut"
            for junction, destination in ((alias, target), (other_alias, other)):
                subprocess.run(
                    [
                        os.environ["COMSPEC"],
                        "/d",
                        "/c",
                        "mklink",
                        "/j",
                        junction,
                        destination,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
            config = root / "settings.json"
            config.write_text(
                json.dumps(
                    {
                        "sandbox": {
                            "filesystem": {
                                "read_write": [str(alias), str(other_alias)],
                                "read_only": [str(target / "pending")],
                            }
                        }
                    }
                )
            )
            with deny_directory_access(parent, "RA") as kernel:
                # Confirm the parent denies attribute reads.
                handle = kernel.CreateFileW(
                    str(parent), 0x80, 7, None, 3, 0x02000000, None
                )
                error = ctypes.get_last_error()
                invalid_handle = ctypes.c_void_p(-1).value
                if handle != invalid_handle:
                    kernel.CloseHandle(handle)
                self.assertEqual(handle, invalid_handle)
                self.assertEqual(error, 5)
                result = subprocess.run(
                    [str(BINARY), "config", "resolve", "--config-file", config],
                    cwd=root,
                    env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stderr, "", result)

    def test_rejects_ambiguous_writable_junction_policy(self):
        with workspace() as root:
            config = root / "settings.json"
            target = root / "real"
            target.mkdir()
            alias = root / "shortcut"
            alternate = root / "REAL"
            for directory, read_only, diagnostic in (
                (target, [str(alternate / "pending")], "use the captured target path"),
                (
                    Path("\\\\?\\" + str(root / "real.")),
                    [],
                    "cannot be represented by the Windows runner",
                ),
                (
                    Path("\\\\?\\" + str(root / "real ")),
                    [],
                    "cannot be represented by the Windows runner",
                ),
            ):
                with self.subTest(target=directory):
                    verbatim = directory != target
                    if verbatim:
                        directory.mkdir()
                    else:
                        if not alternate.exists():
                            self.skipTest(
                                "requires a case-insensitive fixture directory"
                            )
                        self.assertTrue(alternate.samefile(target))
                    linked = False
                    try:
                        subprocess.run(
                            [
                                os.environ["COMSPEC"],
                                "/d",
                                "/c",
                                "mklink",
                                "/j",
                                alias,
                                directory,
                            ],
                            check=True,
                            capture_output=True,
                            timeout=30,
                        )
                        linked = True
                        self.assertTrue(alias.samefile(directory))
                        if verbatim:
                            self.assertFalse(alias.samefile(target))
                        config.write_text(
                            json.dumps(
                                {
                                    "sandbox": {
                                        "filesystem": {
                                            "read_write": [str(alias)],
                                            "read_only": read_only,
                                        }
                                    }
                                }
                            )
                        )
                        result = subprocess.run(
                            [str(BINARY), "config", "resolve", "--config-file", config],
                            cwd=root,
                            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        self.assertEqual(
                            (result.returncode, result.stdout), (1, ""), result
                        )
                        self.assertIn(diagnostic, result.stderr)
                    finally:
                        if linked:
                            alias.rmdir()
                        if verbatim:
                            directory.rmdir()

    def test_rejects_restrictions_that_change_windows_spelling(self):
        with workspace() as root:
            target = root / "target"
            target.mkdir()
            alias = root / "shortcut"
            subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c", "mklink", "/j", alias, target],
                check=True,
                capture_output=True,
                timeout=30,
            )
            verbatim = Path("\\\\?\\" + str(target))
            ordinary = target / "locked"
            ordinary.write_text("ordinary")
            existing = verbatim / "locked."
            existing.write_text("verbatim")
            missing = verbatim / "pending "
            config = root / "settings.json"
            try:
                self.assertFalse(existing.samefile(ordinary))
                self.assertFalse(missing.exists())
                self.assertFalse((target / "pending").exists())
                for access, restriction in (
                    ("read_only", existing),
                    ("deny", missing),
                    ("read_only", missing / "child"),
                ):
                    with self.subTest(access=access, restriction=restriction):
                        config.write_text(
                            json.dumps(
                                {
                                    "sandbox": {
                                        "filesystem": {
                                            "read_write": [str(alias)],
                                            access: [str(restriction)],
                                        }
                                    }
                                }
                            )
                        )
                        result = subprocess.run(
                            [str(BINARY), "config", "resolve", "--config-file", config],
                            cwd=root,
                            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        self.assertEqual(
                            (result.returncode, result.stdout), (1, ""), result
                        )
                        self.assertIn(
                            "cannot be represented by the Windows runner", result.stderr
                        )
            finally:
                existing.unlink()
                alias.rmdir()

    @requires_mxc(BINARY)
    def test_shared_public_policies(self):
        from support.public_configuration import CONFIGURATION_EXAMPLES

        with workspace() as root:
            for name in ("data", "secrets"):
                (root / name).mkdir()
            config = root / ".agents/console/config.yaml"
            config.parent.mkdir(parents=True)
            for name, document in CONFIGURATION_EXAMPLES.items():
                with self.subTest(name=name):
                    config.write_text(json.dumps(document))
                    result = subprocess.run(
                        [
                            str(BINARY),
                            "sandbox",
                            "--",
                            sys.executable,
                            "-c",
                            "print('launched')",
                        ],
                        cwd=root,
                        env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), "launched")

    @requires_mxc(BINARY)
    def test_tempdir_modes(self):
        # fmt: python
        program = code(r"""
            import errno
            import json
            import os
            from pathlib import Path

            temporary = Path(os.environ["TMPDIR"])
            mode = os.environ["EXPECTED_MODE"]
            assert (temporary == Path(os.environ["EXPECTED_TEMP"])) is (mode != "managed")
            try:
                _ = (temporary / "probe").write_text("temporary")
            except OSError as error:
                assert mode == "read_only" and error.errno in (
                    errno.EACCES,
                    errno.EPERM,
                    errno.EROFS,
                ), error
            else:
                assert mode != "read_only"
            print(json.dumps({"temporary": str(temporary)}))
            """)
        for mode in ("managed", "read_write", "read_only"):
            with self.subTest(mode=mode), workspace() as root:
                temporary = root / "host-temp"
                temporary.mkdir()
                config = root / ".agents/console/config.yaml"
                config.parent.mkdir(parents=True)
                config.write_text(
                    json.dumps(
                        {
                            "sandbox": {"tempdir": mode},
                            "environment": {"TmpDir": str(temporary)},
                        }
                    )
                )
                result = subprocess.run(
                    [str(BINARY), "sandbox", "--", sys.executable, "-c", program],
                    cwd=root,
                    env=dict(
                        os.environ,
                        MCP_CONSOLE_HOME=str(root / "home"),
                        EXPECTED_TEMP=str(temporary),
                        EXPECTED_MODE=mode,
                    ),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                selected = Path(json.loads(result.stdout)["temporary"])
                self.assertTrue(temporary.is_dir())
                if mode == "managed":
                    self.assertFalse(selected.exists())

    @requires_mxc(BINARY)
    def test_read_write_supplies_tempdir_when_child_has_no_selection(self):
        for inherit in (False, True):
            with self.subTest(inherit=inherit), workspace() as root:
                temporary = root / "supervisor-temp"
                temporary.mkdir()
                (temporary / "keep").write_text("caller-owned")
                environment = os.environ | {
                    "PATH": str(Path(os.environ["SystemRoot"]) / "System32"),
                    **{name: str(temporary) for name in ("TMPDIR", "TEMP", "TMP")},
                    "MCP_CONSOLE_HOME": str(root / "home"),
                }
                environment.pop("R_HOME", None)
                settings = {
                    "sandbox": {"tempdir": "read_write"},
                    "inherit_environment": inherit,
                    "resolver": {"inherit_environment": True},
                    "environment": {
                        "SystemRoot": os.environ["SystemRoot"],
                        **({"tmpdir": "", "Temp": "", "tMp": ""} if inherit else {}),
                    },
                    "python": sys.executable,
                    "languages": ["python"],
                }
                # fmt: python
                program = code("""
                    import os
                    import tempfile
                    from pathlib import Path

                    selected = Path(os.environ["TMPDIR"])
                    assert selected.is_absolute()
                    for name in ("TEMP", "TMP"):
                        assert Path(os.environ[name]).samefile(selected), (name, os.environ.get(name))
                    with tempfile.NamedTemporaryFile() as stream:
                        assert Path(stream.name).parent.samefile(selected)
                        _ = stream.write(b"temporary write")
                        stream.flush()
                    print("Windows temp fallback is writable")
                    """)
                config = root / "config.json"
                config.write_text(json.dumps(settings))
                result = subprocess.run(
                    [
                        str(BINARY),
                        "sandbox",
                        "--config-file",
                        str(config),
                        "--",
                        sys.executable,
                        "-c",
                        program,
                    ],
                    cwd=root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.strip(), "Windows temp fallback is writable"
                )
                session = worker_session(
                    environment,
                    sandbox=True,
                    temporary_root=root,
                    overrides=tuple(
                        f"{key}={json.dumps(value)}" for key, value in settings.items()
                    ),
                )
                try:
                    session.initialize()
                    session.expect("Windows temp fallback is writable", python=program)
                finally:
                    session.close()
                self.assertEqual((temporary / "keep").read_text(), "caller-owned")

    def test_rejects_case_colliding_environment_keys(self):
        cases = (
            ({"environment": {"TEMP": "first-value", "temp": "last-value"}}, ()),
            (
                {"environment": {"TEMP": "first-value"}},
                ("environment.temp=last-value",),
            ),
            (
                {
                    "resolver": {
                        "environment": {"TEMP": "first-value", "temp": "last-value"}
                    }
                },
                (),
            ),
            (
                {
                    "environment": {"TEMP": "first-value"},
                    "resolver": {"environment": {"temp": "last-value"}},
                },
                (),
            ),
            ({"environment": {"TÉMP": "first-value", "témp": "last-value"}}, ()),
        )
        with workspace() as root:
            config = root / "config.json"
            for settings, overrides in cases:
                with self.subTest(settings=settings, overrides=overrides):
                    config.write_text(json.dumps(settings))
                    command = [
                        str(BINARY),
                        "config",
                        "resolve",
                        "--config-file",
                        str(config),
                        "--full",
                        "--format",
                        "json",
                    ]
                    for override in overrides:
                        command.extend(["-c", override])
                    result = subprocess.run(
                        command,
                        cwd=root,
                        env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("case-insensitive", result.stderr)
                    self.assertIn("environment", result.stderr)
                    self.assertNotIn("first-value", result.stderr)
                    self.assertNotIn("last-value", result.stderr)
            config.write_text(
                json.dumps(
                    {
                        "environment": {"TEMP": "first-value"},
                        "resolver": {"environment": {"TEMP": "resolver-value"}},
                    }
                )
            )
            result = subprocess.run(
                [
                    str(BINARY),
                    "config",
                    "resolve",
                    "--config-file",
                    str(config),
                    "--full",
                    "--format",
                    "json",
                    "-c",
                    "environment.TEMP=last-value",
                ],
                cwd=root,
                env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            settings = json.loads(result.stdout)
            self.assertEqual(settings["environment"], {"TEMP": "last-value"})
            self.assertEqual(
                settings["resolver"]["environment"], {"TEMP": "resolver-value"}
            )

    def test_mxc_proxy_configuration_round_trips(self):
        with workspace() as root:
            for proxy in ({}, {"socks5": "disabled"}, {"mode": "limited"}):
                with self.subTest(proxy=proxy):
                    network = {"proxy": proxy, "allow_local_binding": True}
                    result = subprocess.run(
                        [
                            str(BINARY),
                            "config",
                            "resolve",
                            "--no-config",
                            "--full",
                            "--format",
                            "json",
                            "-c",
                            "sandbox.network=" + json.dumps(network),
                        ],
                        cwd=root,
                        env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    settings = json.loads(result.stdout)
                    selected = settings["sandbox"]["network"]
                    self.assertIs(selected["allow_local_binding"], True)
                    self.assertEqual(
                        selected["proxy"]["mode"], proxy.get("mode", "full")
                    )
                    self.assertEqual(selected["sockets"]["unix_sockets"], [])
                    if selected["proxy"]["mode"] == "full":
                        self.assertEqual(
                            selected["proxy"]["socks5"], proxy.get("socks5", "tcp")
                        )
                    resolver = settings["resolver"]["sandbox"]["network"]
                    self.assertTrue(resolver["allow_local_binding"])
                    self.assertEqual(resolver["proxy"]["mode"], "full")
                    self.assertIn("pypi.org", resolver["proxy"]["domains"]["allow"])
                    config = root / "resolved.json"
                    config.write_text(result.stdout, encoding="utf-8")
                    again = subprocess.run(
                        [
                            str(BINARY),
                            "config",
                            "resolve",
                            "--config-file",
                            str(config),
                            "--full",
                            "--format",
                            "json",
                        ],
                        cwd=root,
                        env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(again.returncode, 0, again.stderr)
                    self.assertEqual(json.loads(again.stdout), settings)

    def test_rejects_unsupported_public_permissions(self):
        with workspace() as root:
            for path, value in INVALID_CONFIGURATIONS:
                with self.subTest(path=path):
                    result = subprocess.run(
                        [
                            str(BINARY),
                            "sandbox",
                            "-c",
                            path + "=" + json.dumps(value),
                            "--",
                            "unused",
                        ],
                        cwd=root,
                        env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("configuration", result.stderr)
                    self.assertNotIn("secret sentinel", result.stderr)
                    self.assertNotIn("654987123", result.stderr)
            for override, diagnostic in (
                (
                    "sandbox.network={proxy: {}, allow_local_binding: false}",
                    "false cannot be enforced",
                ),
                (
                    "sandbox.network={proxy: {socks5: tcp_udp}, allow_local_binding: true}",
                    "SOCKS5 UDP is not supported on Windows",
                ),
                (
                    "sandbox.network={proxy: {}, allow_local_binding: true, sockets: {unix_sockets: dangerously_allow_all}}",
                    "Unix sockets are not supported on Windows",
                ),
                (
                    "sandbox.network={proxy: {}, allow_local_binding: true, sockets: {unix_sockets: [relative.sock]}}",
                    "Unix sockets are not supported on Windows",
                ),
                (
                    "sandbox.network={proxy: {}, allow_local_binding: true, sockets: {unix_sockets: [C:/service.sock]}}",
                    "Unix sockets are not supported on Windows",
                ),
                (
                    "resolver.sandbox.network={proxy: {}, allow_local_binding: false}",
                    "resolver.sandbox.network.allow_local_binding: false cannot be enforced",
                ),
                (
                    "resolver.sandbox.network={proxy: {socks5: tcp_udp}}",
                    "resolver.sandbox.network.proxy.socks5: SOCKS5 UDP is not supported on Windows",
                ),
                (
                    "resolver.sandbox.network={proxy: {}, sockets: {unix_sockets: [C:/service.sock]}}",
                    "resolver.sandbox.network.sockets.unix_sockets: Unix sockets are not supported on Windows",
                ),
                ("sandbox.unsupported=true", "unsupported"),
            ):
                with self.subTest(override=override):
                    result = subprocess.run(
                        [
                            str(BINARY),
                            "sandbox",
                            "-c",
                            override,
                            "--",
                            "cmd.exe",
                            "/c",
                            "echo launched",
                        ],
                        cwd=root,
                        env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(diagnostic, result.stderr)

    @requires_mxc(BINARY)
    def test_cwd_alias_does_not_require_parent_enumeration(self):
        with workspace() as root, without_backup_privileges():
            parent = root / "blocked"
            work = parent / "long child directory"
            work.mkdir(parents=True)
            expected = work.resolve(strict=True)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetShortPathNameW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                wintypes.DWORD,
            ]
            short_name = ctypes.create_unicode_buffer(32768)
            length = kernel.GetShortPathNameW(str(work), short_name, len(short_name))
            self.assertGreater(length, 0, ctypes.WinError())
            self.assertLess(length, len(short_name))
            short_work = Path(short_name.value)
            if short_work.name.casefold() == work.name.casefold():
                self.skipTest("working-directory filesystem has no 8.3 alias")
            with deny_directory_access(parent, "RD,RA"):
                kernel.GetLongPathNameW.argtypes = [
                    wintypes.LPCWSTR,
                    wintypes.LPWSTR,
                    wintypes.DWORD,
                ]
                self.assertEqual(kernel.GetLongPathNameW(str(short_work), None, 0), 0)
                self.assertEqual(ctypes.get_last_error(), 5)
                command = [
                    str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
                    "/d",
                    "/c",
                    "cd",
                ]
                direct = subprocess.run(
                    command, cwd=short_work, capture_output=True, text=True, timeout=30
                )
                self.assertEqual(direct.returncode, 0, direct.stderr)
                self.assertTrue(direct.stdout.strip(), direct.stdout)
                result = subprocess.run(
                    [
                        str(BINARY),
                        "sandbox",
                        "--runner-config-env",
                        "TEST_POLICY",
                        "--",
                        *command,
                    ],
                    cwd=short_work,
                    env=os.environ
                    | {
                        "MCP_CONSOLE_HOME": str(root / "home"),
                        "TEST_POLICY": json.dumps(
                            {
                                "extends": ":read-only",
                                "network": "enabled",
                            }
                        ),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(expected))

    @requires_mxc(BINARY)
    def test_stdio_write_policy_and_exit_status(self):
        with workspace() as root:
            work = root / "work"
            work.mkdir()
            (work / "input.txt").write_text("readable", encoding="utf-8")
            config = {
                "filesystem": {
                    "kind": "restricted",
                    "entries": [
                        {
                            "path": {"type": "special", "value": {"kind": "root"}},
                            "access": "read",
                        },
                        {
                            "path": {"type": "path", "path": str(work)},
                            "access": "write",
                        },
                    ],
                },
                "network": "enabled",
            }
            result = subprocess.run(
                [
                    str(BINARY),
                    "sandbox",
                    "--runner-config-env",
                    "TEST_POLICY",
                    "--",
                    str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
                    "/d",
                    "/v:on",
                    "/c",
                    "set /p INPUT=&echo !INPUT!&type input.txt&echo allowed>allowed.txt&echo denied>..\\denied.txt&exit /b 23",
                ],
                cwd=work,
                env=dict(
                    os.environ,
                    TEST_POLICY=json.dumps(config),
                    MCP_CONSOLE_HOME=str(root / "home"),
                ),
                input=b"hello from stdin\r\n",
                check=False,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                result.returncode, 23, result.stderr.decode(errors="replace")
            )
            self.assertIn(b"hello from stdin", result.stdout)
            self.assertIn(b"readable", result.stdout)
            self.assertEqual((work / "allowed.txt").read_text().strip(), "allowed")
            self.assertFalse((root / "denied.txt").exists())
            # Preserve the high bit through the installed launcher as well as
            # the native runner/frontend's full-width Windows exit status.
            result = subprocess.run(
                [
                    str(BINARY),
                    "sandbox",
                    "--runner-config-env",
                    "TEST_POLICY",
                    "--",
                    str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
                    "/d",
                    "/c",
                    "exit /b -1073741819",
                ],
                cwd=work,
                env=dict(
                    os.environ,
                    TEST_POLICY=json.dumps(config),
                    MCP_CONSOLE_HOME=str(root / "home"),
                ),
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0xC0000005, result.stderr)


if __name__ == "__main__":
    unittest.main()
