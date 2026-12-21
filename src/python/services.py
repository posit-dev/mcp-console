"""Managed console hooks; other contexts retain their original streams."""

from __future__ import annotations

import builtins
import json
import os
import signal
import sys
import threading
from typing import Any, Callable, TextIO

_pid = os.getpid()
_thread = threading.get_ident()
_input = builtins.input


def _managed() -> bool:
    return os.getpid() == _pid and (
        threading.get_ident() == _thread or bool(priority_active())
    )


class _Output:
    def __init__(self, target: TextIO, publish: Callable[[str], None]) -> None:
        self.target = target
        self.publish = publish

    def write(self, text: str) -> int:
        if not _managed():
            return self.target.write(text)
        self.publish(text)
        return len(text)

    def flush(self) -> None:
        if not _managed():
            return self.target.flush()

    def isatty(self) -> bool:
        return True if _managed() else self.target.isatty()

    def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.target, name)


def _console_input(prompt: object = "") -> str:
    if priority_active():
        raise RuntimeError("stdin is unavailable during priority execution")
    if not _managed():
        return _input(prompt)
    return readline(str(prompt))


def eval_priority(source: str, filename: str) -> None:
    import _mcp_console

    _mcp_console.eval_cell(source, filename, finalize=False, propagate_exit=False)


def resolve_import(module: str, distribution: str) -> str:
    return resolve_import_request(
        json.dumps({"module": module, "distribution": distribution})
    )


def report_execution_error(
    error: BaseException, message: str, traceback: list[str] | None = None
) -> None:
    # Reuse TracebackException's captured message. Calling str(error) again can
    # execute user code and replace the exception while reporting it.
    execution_error(
        json.dumps(
            {
                "ename": type(error).__name__,
                "evalue": message,
                "traceback": [] if traceback is None else traceback,
            }
        )
    )


def install_interrupt() -> None:
    signal.signal(signal.SIGINT, interrupt)


# Reticulate output remapping is disabled. Install these wrappers once so
# restoring input and interrupt hooks preserves user stream redirections.
sys.stdout = _Output(sys.stdout, write)
sys.stderr = _Output(sys.stderr, diagnostic)


def install_services() -> None:
    builtins.input = _console_input
    install_interrupt()


install_services()

# Attachment retains the real proxy even when a workspace variable hides r.
_r_proxy = None


class _LazyR:
    @staticmethod
    def _bridge() -> Any:
        attach_r()
        if _r_proxy is None:
            raise RuntimeError("reticulate did not install Python-side R access")
        return _r_proxy

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bridge(), name)

    def __getitem__(self, code: str) -> Any:
        return self._bridge()[code]

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._bridge(), name, value)

    def __setitem__(self, name: str, value: Any) -> None:
        self._bridge()[name] = value


builtins.r = _LazyR()


# Import while no_site is set, keeping site processing explicit and retryable.
import site as _site


def initialize_site() -> None:
    _site.main()


r_capsule_type = None
_r_sql_connection = None


def r_sql_connection(*args: object) -> object:
    # Use the private callback even if the workspace shadows r.
    attach_r()
    return _r_sql_connection(*args)


def conversion_metadata() -> str:
    """Describe the live import paths, including during a site hook's R callback."""
    import importlib.metadata
    import importlib.util
    import re
    import struct

    numpy_version = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:\.?[A-Za-z_+].*)?")
    numpy = None
    module = sys.modules.get("numpy")
    if module is not None:
        # Already imported NumPy can outlive a managed path activation.
        namespace = vars(module)
        version = namespace.get("__version__")
        if (
            namespace.get("__path__")
            and isinstance(version, str)
            and numpy_version.fullmatch(version)
        ):
            numpy = {
                "path": os.path.realpath(namespace["__path__"][0]),
                "version": version,
            }
    else:
        specification = importlib.util.find_spec("numpy")
        if specification is not None and specification.submodule_search_locations:
            try:
                distribution = importlib.metadata.distribution("numpy")
                path = os.path.realpath(distribution.locate_file("numpy"))
                version = distribution.version
                # A workspace module/package may shadow the installed
                # distribution. Metadata never executes that candidate.
                if (
                    isinstance(version, str)
                    and numpy_version.fullmatch(version)
                    and list(
                        map(
                            os.path.realpath,
                            specification.submodule_search_locations,
                        )
                    )
                    == [path]
                ):
                    numpy = {"path": path, "version": version}
            except Exception:
                # Optional distribution metadata may be stale or unreadable.
                pass
    return json.dumps(
        {
            "base_executable": sys._base_executable,
            "pythonpath": os.pathsep.join(sys.path),
            "version": sys.version.replace("\n", " "),
            "version_number": f"{sys.version_info.major}.{sys.version_info.minor}",
            "architecture": f"{struct.calcsize('P') * 8}bit",
            "conda": os.path.isdir(os.path.join(sys.prefix, "conda-meta")),
            "numpy": numpy,
        }
    )
