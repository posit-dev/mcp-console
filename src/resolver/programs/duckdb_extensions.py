"""Install validated extension names with the selected managed Python DuckDB."""

import importlib.util
import json
import os
import re
import stat
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

request = json.load(sys.stdin)
if request.get("check_available"):
    print(json.dumps(importlib.util.find_spec("duckdb") is not None))
    sys.exit(0)

import importlib.metadata

extensions = request["extensions"]
assert isinstance(extensions, list) and extensions
assert all(
    isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name)
    for name in extensions
)


def file_identity(path: Path) -> list[str | int]:
    info = path.stat()
    return [str(path.resolve()), info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def inventory(directory: Path) -> list[Path]:
    # Recursive globbing silently skips linked or unreadable directories.
    # An incomplete inventory cannot prove that preparation is still valid.
    pending = [directory]
    files = []
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                os.name == "nt"
                and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise OSError("linked DuckDB inventory entry")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            else:
                files.append(path)
    return sorted(files)


def package_identity() -> list:
    distribution = importlib.metadata.distribution("duckdb")
    files = {Path(distribution.locate_file(p)) for p in distribution.files or ()}
    # A truncated RECORD can still parse. Check the actual import locations
    # without loading DuckDB. Older wheels keep the engine inside the package,
    # newer ones install a separate top-level _duckdb module.
    package = importlib.util.find_spec("duckdb")
    if package is None or not package.origin:
        raise FileNotFoundError("DuckDB package location is unavailable")
    required = {Path(package.origin)}
    for directory in package.submodule_search_locations or ():
        required.update(
            p for p in inventory(Path(directory)) if "__pycache__" not in p.parts
        )
    native = importlib.util.find_spec("_duckdb")
    if native is not None:
        required.add(Path(native.origin))
    if not required.issubset(files):
        raise FileNotFoundError("DuckDB package file inventory is incomplete")
    return [distribution.version, [file_identity(p) for p in sorted(files)]]


def preparation_identity(directory: Path) -> str:
    identity = {
        "recipe": request["recipe"],
        "extensions": sorted(extensions),
        "runtime": [sys.version, sys.prefix, file_identity(Path(sys.executable))],
        "package": package_identity(),
        "cache": str(directory.resolve()),
        "artifacts": [
            file_identity(path)
            for path in inventory(directory)
            if ".duckdb_extension" in path.name
        ],
    }
    return json.dumps(identity)


directory = Path(request["extension_directory"])
receipt = directory / ".mcp-console-python-duckdb.json"
# No path or permission comes from cached data. An unreadable cache or
# malformed package inventory disables receipt reuse and publication only.
try:
    identity = preparation_identity(directory)
    if receipt.is_file() and receipt.read_bytes() == identity.encode():
        sys.exit(0)
except Exception:
    pass

try:
    import duckdb
except ImportError as error:
    raise SystemExit(
        "DuckDB extension preparation needs an importable duckdb package in the "
        "candidate Python environment; include duckdb in requirements.python"
    ) from error

with TemporaryDirectory(prefix="mcp-console-duckdb-builtins-") as builtin_directory:
    # Discover built-ins without reading another installer's metadata.
    config = {"extension_directory": builtin_directory}
    if os.environ.get("CODEX_NETWORK_PROXY_ACTIVE") == "1":
        # Extension INSTALL does not consume the proxy environment itself.
        config["http_proxy"] = os.environ["HTTP_PROXY"]
    connection = duckdb.connect(
        ":memory:",
        config=config,
    )
    connection.execute("SET enable_progress_bar = false")
    try:
        builtin_extensions = {
            name
            for (name,) in connection.execute(
                "SELECT unnest(aliases || [extension_name]) FROM duckdb_extensions() "
                "WHERE install_path = '(BUILT-IN)'"
            ).fetchall()
        }
        # Installation uses the captured shared cache.
        # Older DuckDB versions cannot bind SET values.
        extension_directory = request["extension_directory"].replace("'", "''")
        connection.execute(f"SET extension_directory = '{extension_directory}'")
        for extension in extensions:
            if extension not in builtin_extensions:
                connection.install_extension(extension)
    finally:
        connection.close()

# A failed install never publishes successful preparation. Cache receipt I/O
# remains optional; DuckDB's own native artifacts and validation are authoritative.
temporary = None
try:
    directory.mkdir(parents=True, exist_ok=True)
    identity = preparation_identity(directory)
    with NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(identity)
    os.replace(temporary, receipt)
except Exception:
    pass
finally:
    if temporary is not None:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
