"""Run the startup benchmark with a disposable installed R library."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from support.python import isolated_python
from support.r import r_test_environment, standard_r_home
from support.records import Transcript
from support.requirements import POSIX, R, requires

ROOT = Path(__file__).resolve().parents[3]


@requires(POSIX, R)
def test_repeated_samples_leave_the_selected_library_untouched(
    binary: Path,
) -> Transcript:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        env, _ = r_test_environment()
        # Exercise installations with system reticulate even on a bare R host.
        home = standard_r_home(root, env)
        (home / "library/reticulate").mkdir()
        library = root / "installed library"
        library.mkdir()
        (library / "marker").write_text("untouched")
        env["MCP_CONSOLE_HOME"] = str(root / "console-home")
        for name in ("R_LIBS", "R_LIBS_SITE", "R_LIBS_USER"):
            env[name] = str(root / "unused")
        python, site = isolated_python(root)
        env.pop("PYTHONPATH", None)
        output = root / "samples.json"

        def measure(variant: str, *args: str) -> tuple[dict, str]:
            result = subprocess.run(
                [
                    sys.executable,
                    ROOT / "benchmarks/startup.py",
                    f"--binary={binary}",
                    f"--variant={variant}",
                    f"--python={python}",
                    *args,
                    "--warmup=0",
                    "--runs=2",
                    "--warm-calls=1",
                    f"--output={output}",
                ],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                timeout=90,
            )
            assert result.returncode == 0, result.stderr
            return json.loads(output.read_text()), result.stderr

        report, _ = measure("r-existing-no-uv", f"--r-library={library.name}")
        env["R_LIBS_USER"] = str(library)
        env["R_DEFAULT_PACKAGES"] = "methods,consoleAbsentPackage"
        # Samples start outside the caller's import path. Enough startup
        # output to fill a pipe must still reach the plain interpreter report.
        (root / "duckdb.py").touch()
        (site / "sitecustomize.py").write_text(
            'import sys\nprint("!" * 262144, file=sys.stderr)\n'
        )
        skipped, diagnostics = measure("python-sql-existing")
        assert "consoleAbsentPackage" in diagnostics
        assert skipped["runtimes"]["r_library"] == str(library)
        for row in skipped["plain"]["python-visible"]:
            assert row["stderr"] == "!" * 262144 + "\n"
        assert skipped["variants"] == {
            "python-sql-existing": {"skipped": "selected existing Python has no DuckDB"}
        }
        for name in ("python-visible", "python-silent", "r-visible", "r-silent"):
            rows = report["plain"][name]
            assert len(rows) == 2
            assert [row["output"] for row in skipped["plain"][name]] == [
                row["output"] for row in rows
            ]
        assert list(library.iterdir()) == [library / "marker"]
        assert (library / "marker").read_text() == "untouched"
        samples = report["variants"]["r-existing-no-uv"]["candidate"]
        assert len(samples) == 2
        for row in samples:
            assert str(library) in row["runtime_metadata"], row
        return [
            {"plain": name, "outputs": [row["output"] for row in report["plain"][name]]}
            for name in ("r-visible", "r-silent")
        ] + [{"console": [row["output"] for row in samples]}]
