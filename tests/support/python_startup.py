"""Public startup scenarios shared by transcript and native acceptance tests."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from support.client import McpClient
from support.execution import Execution
from support.normalization import code
from support.python import isolated_python
from support.r import r_test_environment

# An explicit native connection is an eager consumer of Python, including
# when the server has no R installation.
PYTHON_STARTUP = "import sqlite3; _console.sql_connection(sqlite3.connect(':memory:'))"

# Check R itself without accessing the bridge, which could initialize it.
# fmt: python
R_INITIALIZATION_PROBE = code("""
    import ctypes
    import os


    def r_initialized():
        try:
            if os.name == "nt":
                kernel = ctypes.WinDLL("kernel32")
                kernel.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
                kernel.GetModuleHandleW.restype = ctypes.c_void_p
                handle = kernel.GetModuleHandleW("R.dll")
                if not handle:
                    return False
                library = ctypes.CDLL(None, handle=handle)
            else:
                library = ctypes.CDLL(None)
            return bool(ctypes.c_void_p.in_dll(library, "R_GlobalEnv").value)
        except ValueError:
            return False
    """)


def site_hook_calls_r(
    binary: Path,
    execution: Execution,
    *,
    start_r_in_hook: bool,
    expected_profile_error: str | None = None,
) -> list:
    assert expected_profile_error is None or start_r_in_hook
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        python, site = isolated_python(root)
        environment, _ = r_test_environment()
        install = ["uv", "pip", "install", "--python", python]
        if not start_r_in_hook:
            # R-first attachment runs in sitecustomize. Put NumPy only on
            # the worker's import path, outside reticulate's venv check.
            modules = root / "configured modules"
            install.extend(["--target", modules])
            environment.pop("RETICULATE_PYTHONPATH", None)
            environment["PYTHONPATH"] = str(modules)
            environment["RETICULATE_CHECK_REQUIRED_PACKAGES"] = "false"
        subprocess.run(
            [*install, "numpy"],
            check=True,
            capture_output=True,
        )
        (site / "console-callback.pth").write_text(
            "import builtins, sys; builtins.pth_calls = getattr(builtins, 'pth_calls', 0) + "
            "int('_mcp_console_services' in sys.modules)\n"
        )
        (site / "sitecustomize.py").write_text(
            # fmt: python
            code("""
                import builtins
                import sys

                if "_mcp_console_services" in sys.modules:
                    assert "numpy" not in sys.modules
                    builtins.site_calls = getattr(builtins, "site_calls", 0) + 1
                    builtins.pth_calls_before_r = builtins.pth_calls
                    builtins.site_answer = int(builtins.r["40L + 2L"])
                    assert builtins.site_answer == 42
                """)
        )
        # fmt: r
        initialize_counter = code("""
            initialization_calls <- 0L
            options(reticulate.python.afterInitialized = function() {
              initialization_calls <<- initialization_calls + 1L
            })
            """)
        arguments = execution.serve(
            "--no-config", "-c", "python=" + json.dumps(str(python))
        )
        if start_r_in_hook:
            profile = root / "profile.R"
            profile.write_text(
                initialize_counter
                + 'reticulate::py_run_string("profile_started = True")\n'
            )
            environment["R_PROFILE_USER"] = str(profile)
            arguments += (
                "-c",
                "startup="
                + json.dumps(
                    {
                        "language": "python",
                        "code": PYTHON_STARTUP,
                    }
                ),
            )
        with McpClient(
            binary,
            arguments,
            environment,
            root,
            use_r_startup_files=start_r_in_hook,
        ) as client:
            client.initialize_and_list_tools()
            expected_calls = 0 if expected_profile_error else 1
            client.expect(
                (expected_profile_error or "") + "[1] 42\n",
                r=("" if start_r_in_hook else initialize_counter)
                # fmt: r
                + code(f"""
                    answer <- reticulate::py_eval("__import__('builtins').site_answer")
                    stopifnot(initialization_calls == {expected_calls}L)
                    answer
                    """),
            )
            if expected_profile_error is not None:
                client.expect("False\n", python="'profile_started' in globals()")
            elif start_r_in_hook:
                client.expect("True\n", python="profile_started")
            client.expect(
                "42\n",
                # fmt: python
                python=code(f"""
                    import builtins
                    import numpy as np

                    assert builtins.site_calls == 1
                    assert builtins.pth_calls == builtins.pth_calls_before_r > 0
                    assert int(r["initialization_calls"]) == {expected_calls}
                    r.callback_array = np.array([40, 2])
                    int(r["sum(callback_array)"])
                    """),
            )
            return client.finish()
