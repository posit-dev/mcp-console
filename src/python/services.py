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
    return _input_value(readline(str(prompt)))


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
sys.stdout = _console_stdout = _Output(sys.stdout, write)
sys.stderr = _console_stderr = _Output(sys.stderr, diagnostic)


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
    builtins._console.ToolError = ToolError
    return True


def display_value(
    value: object,
    displayhook: Callable[[object], None],
    _repr: Callable[[object], str] = repr,
) -> None:
    # Called only for the default displayhook after rich display declines.
    if sys.stdout is not _console_stdout or not text_results():
        return displayhook(value)
    builtins._ = None
    execution_result(_repr(value) + "\n")
    builtins._ = value


def display_sql(output: str) -> None:
    if sys.stdout is _console_stdout and text_results():
        execution_result(output + "\n")
    else:
        print(output)


def traceback_writer() -> Callable[[str], object]:
    # Keep the write itself in the original exception reporter. User-defined
    # stderr methods can raise and expose the calling frames.
    if sys.stderr is _console_stderr and text_results():
        return record_traceback
    return sys.stderr.write


class StdinNotImplementedError(NotImplementedError):
    """The executing client disallowed managed input."""


def _input_value(value: str | None) -> str:
    if value is None:
        raise StdinNotImplementedError("stdin is disabled for this execute request")
    return value
