import duckdb
import os
import __main__
import builtins

__main__.startup_sql_pid = os.getpid()
__main__.os = os
connect = duckdb.connect
observed = False


def observed_connect(*args, **kwargs):
    global observed
    behavior = os.environ["MCP_CONSOLE_TEST_SQL_BEHAVIOR"]
    if not observed:
        observed = True
        if behavior == "interrupt":
            try:
                input("SQL warmup> ")
            except EOFError:
                pass
        elif behavior == "error":
            raise RuntimeError("optional SQL warmup failed")
        elif behavior == "system-exit":
            raise SystemExit("optional SQL warmup failed")
    connection = connect(*args, **kwargs)
    connection.execute("CREATE TABLE startup_catalog AS SELECT 42 AS answer")
    if behavior == "observe":
        with open(os.environ["MCP_CONSOLE_TEST_SQL_OBSERVED"], "w") as marker:
            marker.write("connection opened")
        with open(
            os.environ["MCP_CONSOLE_TEST_SQL_STARTED"], "wb", buffering=0
        ) as signal:
            signal.write(b"1")
        with open(
            os.environ["MCP_CONSOLE_TEST_SQL_RELEASE"], "rb", buffering=0
        ) as gate:
            assert gate.read(1) == b"1"
    return connection


duckdb.connect = observed_connect
if os.environ["MCP_CONSOLE_TEST_SQL_BEHAVIOR"] == "import-error":
    original_import = builtins.__import__

    def failed_import(name, *args, **kwargs):
        if name == "duckdb":
            builtins.__import__ = original_import
            raise ImportError("optional SQL warmup failed")
        return original_import(name, *args, **kwargs)

    builtins.__import__ = failed_import
