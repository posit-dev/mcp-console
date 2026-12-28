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

_r_proxy = None  # Retain the real proxy even when the workspace shadows r.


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


def install_r() -> None:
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


class ToolError(RuntimeError):
    """A call to an integrator tool failed."""

    __module__ = "_console"

    def __init__(self, name: str, code: str, message: str) -> None:
        self.name, self.code, self.message = name, code, message
        super().__init__(f"{name} ({code}): {message}")


def _check_json(value: Any) -> None:
    # json.dumps silently stringifies non-string keys and accepts tuples.
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("tool argument object keys must be strings")
            _check_json(item)
    elif isinstance(value, list):
        for item in value:
            _check_json(item)
    elif value is not None and not isinstance(value, (str, float, int)):
        raise TypeError(f"unsupported tool argument type: {type(value).__name__}")


class _Tools:
    __slots__ = ()

    def __dir__(self) -> list[str]:
        return json.loads(tool_info(None))

    def __getattr__(self, name: str) -> Callable[..., Any]:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __getitem__(self, name: str) -> Callable[..., Any]:
        if not isinstance(name, str):
            raise TypeError("tool name must be a string")
        info = tool_info(name)
        if info is None:
            raise KeyError(name)
        definition = json.loads(info)
        registration = definition["registration"]

        def invoke(*args: Any, **kwargs: Any) -> Any:
            request = dict(
                registration=registration, name=name, args=list(args), kwargs=kwargs
            )
            _check_json(request)
            result = json.loads(
                call_tool(
                    json.dumps(
                        request,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                )
            )
            if "error" in result:
                raise ToolError(name, **result["error"])
            return json.loads(result["value"])

        invoke.__name__ = invoke.__qualname__ = name
        invoke.__doc__ = definition["description"]
        invoke.metadata = json.loads(definition["metadata_json"] or "null")
        return invoke


_tools = _Tools()


def install_tools() -> bool:
    if vars(sys.modules["__main__"]).setdefault("tools", _tools) is not _tools:
        return False
    # SQL normally creates this namespace before tools are installed.
    if not hasattr(builtins, "_console"):
        from types import SimpleNamespace

        builtins._console = SimpleNamespace()
    builtins._console.ToolError = ToolError
    return True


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


def required_module_path(name: str) -> str | None:
    """Mirror reticulate discovery without importing the requested module."""
    import importlib.util

    if name in sys.builtin_module_names:
        return "[builtin module]"
    try:
        spec = importlib.util.find_spec(name)
        return os.path.dirname(spec.origin) if spec and spec.origin else None
    except Exception:
        # A missing or uninspectable module belongs to the later import.
        return None
