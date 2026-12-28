import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from support.client import McpClient
from support.execution import Execution


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

# R accepts the Windows code-page suffix and platform-native Unix locale names.
# macOS accepts bare UTF-8 for LC_CTYPE only; LC_ALL needs a full locale name.
UTF8_LOCALE = (
    ".UTF-8"
    if os.name == "nt"
    else "C.UTF-8"
    if sys.platform == "linux"
    else "en_US.UTF-8"
)


def _selected_rscript(environment: dict[str, str]) -> Path:
    name = "Rscript.exe" if os.name == "nt" else "Rscript"
    return Path(environment["R_HOME"]) / "bin" / name


def r_test_environment() -> tuple[dict[str, str], Path]:
    environment = os.environ.copy()
    # Keep personal startup code out of isolated fixture libraries.
    for name in ("R_ENVIRON", "R_ENVIRON_USER", "R_PROFILE", "R_PROFILE_USER"):
        environment[name] = os.devnull
    if not environment.get("R_HOME"):
        output = subprocess.run(
            [shutil.which("R") or "R", "RHOME"],
            check=True,
            capture_output=True,
            text=True,
        )
        environment["R_HOME"] = output.stdout.strip()
    return environment, _selected_rscript(environment)


def r_duckdb_snapshot_environment() -> dict[str, str]:
    """Use DuckDB 1.5.6 for exact diagnostics and its native interrupt fixture."""
    environment, _ = r_test_environment()
    # A dated repository retains binaries as well as source packages. Pin only
    # these version-sensitive fixtures; other SQL cases use current R packages
    # unless they document a driver regression. DuckDB 2.0's Arrow interrupt
    # limitation is tracked in docs/TODO.md.
    # Before advancing the pin, verify complete diagnostics and interrupt
    # completion in shared and Windows SQL cases. Their explicit version checks
    # must fail before cancellation if this fixture loses its selected driver.
    environment["IR_EXCLUDE_NEWER"] = "2026-10-22"
    return environment


def installed_r_library(environment: dict[str, str], *packages: str) -> Path:
    """Prepare real packages to supply as an installed R library to a worker."""
    requirements = []
    for package in packages:
        requirements.extend(("--with", package))
    library = Path(
        subprocess.check_output(
            [
                shutil.which("ir"),
                "run",
                "--rscript",
                _selected_rscript(environment),
                "--isolated",
                *requirements,
                "-e",
                "cat(.libPaths()[1L])",
            ],
            env=environment,
            text=True,
        )
    )
    assert all((library / package).is_dir() for package in packages)
    return library


def r_duckdb_view_environment() -> dict[str, str]:
    """Use DuckDB 2.0.0 for views that resolve R data frames."""
    environment, _ = r_test_environment()
    # DuckDB 2.0.1 rebinds views during execution after its R lookup environment
    # has been cleared. Keep testing live rebinding with the last working driver.
    # A dated repository retains binaries; remove this pin after docs/TODO.md
    # RT-7 is resolved and the case passes with the current driver.
    environment["IR_EXCLUDE_NEWER"] = "2026-11-19"
    return environment


def install_r_startup(
    directory: Path, environment: dict[str, str], source: str
) -> Path:
    """Install the shared interactive startup package with a case-specific script."""
    rscript = _selected_rscript(environment)
    libraries = subprocess.check_output(
        [rscript, "--vanilla", "-e", "writeLines(.libPaths())"],
        env=environment,
        text=True,
    ).splitlines()
    script = directory / "startup.R"
    script.write_text(
        f".libPaths(c({', '.join(json.dumps(path) for path in libraries)}, .libPaths()))\n"
        + source
    )
    library = directory / "library"
    library.mkdir()
    subprocess.run(
        [
            rscript.with_name("R.exe" if os.name == "nt" else "R"),
            "CMD",
            "INSTALL",
            f"--library={library}",
            FIXTURES / "bootstrap_r",
        ],
        env=environment,
        check=True,
        capture_output=True,
    )
    environment.update(
        R_LIBS=os.pathsep.join(filter(None, (str(library), environment.get("R_LIBS")))),
        R_DEFAULT_PACKAGES="datasets,utils,grDevices,graphics,stats,methods,mcpconsolebootstrap",
        MCP_CONSOLE_TEST_BOOTSTRAP_SCRIPT=str(script),
    )
    return library


def isolated_r_home(directory: Path, environment: dict[str, str]) -> Path:
    """Retain installed R files while isolating bootstrap settings and loader paths."""
    original = Path(environment["R_HOME"])
    selected = directory / "R"
    selected.mkdir()
    for entry in original.iterdir():
        if entry.name not in {"bin", "etc", "lib"}:
            (selected / entry.name).symlink_to(entry)
    for name in ("bin", "etc", "lib"):
        destination = selected / name
        destination.mkdir()
        for entry in (original / name).iterdir():
            target = destination / entry.name
            if name == "bin" and entry.name == "R":
                source, count = re.subn(
                    r"(?m)^R_HOME_DIR=.*$",
                    f"R_HOME_DIR={shlex.quote(str(selected))}",
                    entry.read_text(),
                    count=1,
                )
                assert count == 1, "R launcher must declare R_HOME_DIR"
                target.write_text(source)
                target.chmod(entry.stat().st_mode)
            elif name == "bin" and entry.name == "Rscript":
                # Resolving a launcher symlink must retain this installation,
                # including when Rscript derives R_HOME from its own location.
                shutil.copy2(entry, target)
            elif name == "etc" and entry.name == "Renviron":
                shutil.copyfile(entry, target)
            else:
                target.symlink_to(entry)
    environment["R_HOME"] = str(selected)
    # Rscript uses RHOME to override its compiled-in installation path.
    environment["RHOME"] = str(selected)
    environment["PATH"] = os.pathsep.join([str(selected / "bin"), environment["PATH"]])
    return selected


def standard_r_home(directory: Path, environment: dict[str, str]) -> Path:
    """Use only R's base and recommended packages in a disposable POSIX home."""
    original = Path(environment["R_HOME"])
    selected = isolated_r_home(directory, environment)
    packages = selected / "library"
    packages.unlink()
    packages.mkdir()
    for desc in (original / "library").glob("*/DESCRIPTION"):
        if re.search(rb"^Priority: (base|recommended)$", desc.read_bytes(), re.M):
            (packages / desc.parent.name).symlink_to(desc.parent)
    return selected


def isolate_system_reticulate(environment: dict[str, str], directory: Path) -> None:
    """Keep the installation library from bootstrapping uv in bare R cases."""
    home = environment.get("R_HOME")
    if not home and (r := shutil.which("R", path=environment["PATH"])):
        home = subprocess.check_output([r, "RHOME"], env=environment, text=True).strip()
    if not home or not (Path(home) / "library/reticulate").is_dir():
        return

    # R always adds .Library even with R_LIBS, R_LIBS_USER and R_LIBS_SITE
    # redirected. Keep the selected R and only its standard packages.
    directory.mkdir(exist_ok=True)
    environment["R_HOME"] = home
    if os.name == "nt":
        # Rterm derives its home from its executable. Copy the installation
        # without reticulate so Rscript and embedded R see the same library
        # without requiring symlink privileges.
        selected = shutil.copytree(
            home,
            directory / "R",
            ignore=lambda path, names: (
                {"reticulate"} if Path(path) == Path(home) / "library" else ()
            ),
        )
        environment.update(R_HOME=str(selected), RHOME=str(selected))
        return
    standard_r_home(directory, environment)


def reference_r_error(environment: dict[str, str], source: str) -> str:
    result = subprocess.run(
        [_selected_rscript(environment), "--vanilla", "-"],
        input=source,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert result.returncode == 1, result
    # The persistent Console worker does not exit when an R cell errors.
    assert result.stdout.endswith("Execution halted\n"), result.stdout
    return result.stdout.removesuffix("Execution halted\n")


def build_r_input_handler(
    directory: Path,
    environment: dict[str, str],
    rscript: Path,
) -> None:
    source = FIXTURES / "r_input_handler.c"
    local_source = directory / source.name
    shutil.copyfile(source, local_source)
    subprocess.run(
        [
            rscript.parent / "R",
            "CMD",
            "SHLIB",
            "-o",
            "mcp_test_input_handler.so",
            local_source.name,
        ],
        cwd=directory,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )


def reference_plots(
    rscript: Path,
    environment: dict[str, str],
    source: str,
    *,
    width: float,
    height: float,
    dpi: float,
    pages: int,
    expected_error: str | None = None,
) -> list[bytes]:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        error_handler = ""
        if expected_error is not None:
            message = json.dumps(expected_error)
            error_handler = (
                ", error = function(error) "
                f"stopifnot(identical(conditionMessage(error), {message}))"
            )
        script = (
            "base::local({\n"
            "  directory <- commandArgs(trailingOnly = TRUE)[[1L]]\n"
            "  device_counter <- 0L\n"
            "  options(device = function(...) {\n"
            "    device_counter <<- device_counter + 1L\n"
            "    grDevices::png(\n"
            "      filename = file.path(\n"
            "        directory,\n"
            '        sprintf("device-%06d-page-%%06d.png", device_counter)\n'
            "      ),\n"
            f'      width = {width}, height = {height}, units = "in", res = {dpi}\n'
            "    )\n"
            "  })\n"
            "  tryCatch({\n"
            f"{source}"
            f"  }}{error_handler}, finally = grDevices::graphics.off())\n"
            "})\n"
        )
        subprocess.run(
            [rscript, "--vanilla", "-", str(directory)],
            input=script,
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
        paths = sorted(directory.glob("device-*-page-*.png"))
        assert len(paths) == pages, paths
        return [path.read_bytes() for path in paths]


@contextmanager
def r_input_handler_client(
    binary: Path, execution: Execution
) -> Iterator[tuple[McpClient, Path]]:
    with tempfile.TemporaryDirectory() as temporary_directory:
        directory = Path(temporary_directory)
        environment, rscript = r_test_environment()
        environment["TMPDIR"] = temporary_directory
        build_r_input_handler(directory, environment, rscript)
        with McpClient(
            binary,
            execution.serve(),
            environment=environment,
            current_directory=directory,
        ) as client:
            yield client, directory


@contextmanager
def startup_r_package(directory: Path, source: str) -> Iterator[dict[str, str]]:
    """Run a default package's .onLoad hook during native R startup."""
    environment, rscript = r_test_environment()
    package = directory / "startup-package"
    (package / "R").mkdir(parents=True)
    library = directory / "startup-library"
    library.mkdir()
    hook = directory / "startup.R"
    hook.write_text(source)
    (package / "DESCRIPTION").write_text(
        "Package: mcpconsolestartup\nVersion: 0.0.1\nTitle: Startup fixture\n"
        "Description: Exercises public R package startup.\nLicense: MIT\n"
        "Author: Test\nMaintainer: Test <test@example.org>\n"
    )
    (package / "NAMESPACE").write_text("")
    (package / "R/startup.R").write_text(
        ".onLoad <- function(libname, pkgname) {\n"
        '  if (!nzchar(Sys.getenv("MCP_CONSOLE_LOCAL_RUNTIME"))) return(invisible())\n'
        '  sys.source(Sys.getenv("MCP_CONSOLE_TEST_R_STARTUP"), envir = .GlobalEnv)\n'
        "}\n"
    )
    subprocess.run(
        [
            rscript.with_name("R"),
            "CMD",
            "INSTALL",
            "--no-test-load",
            f"--library={library}",
            package,
        ],
        env=environment,
        capture_output=True,
        check=True,
    )
    environment.update(
        R_LIBS=os.pathsep.join(filter(None, (str(library), environment.get("R_LIBS")))),
        R_DEFAULT_PACKAGES="datasets,utils,grDevices,graphics,stats,methods,mcpconsolestartup",
        MCP_CONSOLE_TEST_R_STARTUP=str(hook),
    )
    yield environment
