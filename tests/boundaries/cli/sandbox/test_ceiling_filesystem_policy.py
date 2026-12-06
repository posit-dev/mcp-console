"""Filesystem ceilings apply to targets present when each workload starts."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.normalization import code
from support.records import Transcript
from support.requirements import POSIX, SANDBOX, requires
from support.suites import run_this_suite


@requires(SANDBOX)
def test_absent_and_existing_filesystem_ceiling_targets(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        for field in ("deny", "deny_write"):
            directory = root / field
            directory.mkdir()
            target = directory / "reference"
            ceiling = json.dumps({"filesystem": {field: [str(target)]}})
            environment = os.environ | {
                "MCP_CONSOLE_HOME": str(root / "home"),
                "TEST_CEILING": ceiling,
            }
            for phase, grant, program in (
                (
                    "missing",
                    directory,
                    # fmt: python
                    code("""
                        from pathlib import Path

                        Path("reference").write_text("created")
                        print("created")
                        """),
                ),
                (
                    "present",
                    target,
                    # fmt: python
                    code("""
                        from pathlib import Path
                        import errno

                        target = Path("reference")
                        try:
                            print(target.read_text())
                        except PermissionError:
                            print("read denied")
                        try:
                            target.write_text("updated")
                        except OSError as error:
                            assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
                            print("write denied")
                        """),
                ),
            ):
                result = subprocess.run(
                    [
                        binary,
                        "sandbox",
                        "--no-config",
                        "--sandbox-permission-ceiling-env",
                        "TEST_CEILING",
                        "--writable-root",
                        grant,
                        "--",
                        sys.executable,
                        "-c",
                        program,
                    ],
                    cwd=directory,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert result.returncode == 0, (field, phase, result)
                assert result.stderr == "", (field, phase, result)
                expected = (
                    "created"
                    if phase == "missing"
                    else (
                        "read denied\nwrite denied"
                        if field == "deny"
                        else "created\nwrite denied"
                    )
                )
                assert result.stdout.strip() == expected, (field, phase, result)
                assert target.read_text() == "created"
                records.append(
                    {"field": field, "phase": phase, "stdout": result.stdout}
                )
    return records


@requires(SANDBOX)
def test_overlapping_ceiling_rules_close_the_same_write_grant(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        reports = root / "reports"
        archive = reports / "archive"
        archive.mkdir(parents=True)
        (archive / "record").write_text("published")
        for field, paths, grant, expected in (
            ("deny", ["reports", "reports/archive"], reports, "unreadable"),
            ("deny", ["reports/archive", "reports"], reports, "unreadable"),
            ("deny_write", ["reports"], archive, "published"),
        ):
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    "--writable-root",
                    grant,
                    "--sandbox-permission-ceiling-env",
                    "TEST_CEILING",
                    "--",
                    sys.executable,
                    "-c",
                    # fmt: python
                    code("""
                        import errno
                        from pathlib import Path

                        record = Path("reports/archive/record")
                        try:
                            print(record.read_text())
                        except (PermissionError, FileNotFoundError):
                            print("unreadable")
                        try:
                            record.write_text("updated")
                        except OSError as error:
                            assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT), error
                        else:
                            raise AssertionError("write succeeded")
                        """),
                ],
                cwd=root,
                env=os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps({"filesystem": {field: paths}}),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0 and result.stderr == "", result
            assert (
                result.stdout.strip() == expected
                and (archive / "record").read_text() == "published"
            ), result
            records.append(
                {"field": field, "paths": paths, "read": expected, "write": "denied"}
            )
    return records


@requires(POSIX, SANDBOX)
def test_disjoint_ceiling_preserves_a_write_only_grant(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        reference = root / "reference"
        reference.touch()
        output = root / "output"
        output.touch()
        output.chmod(0o200)
        records = []
        for options in ([], ["--sandbox-permission-ceiling-env", "TEST_CEILING"]):
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    *options,
                    "--writable-root",
                    output,
                    "--",
                    sys.executable,
                    "-c",
                    # fmt: python
                    code("""
                        from pathlib import Path

                        Path("output").write_text("written")
                        print("wrote output")
                        """),
                ],
                cwd=root,
                env=os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps(
                        {"filesystem": {"deny": [str(reference)]}}
                    ),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result
            assert result.stderr == "" and result.stdout == "wrote output\n", result
            records.append({"ceiling": bool(options), "stdout": result.stdout})
        output.chmod(0o600)
        assert output.read_text() == "written"
    return records


@requires(SANDBOX)
def test_unsupported_filesystem_ceilings_stop_before_launch(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        record = root / "private-record"
        record.touch()
        for target, reason in (
            (record / "child", "a path component is not a directory"),
            (
                record,
                "the native sandbox cannot enforce this rule below a writable ancestor",
            ),
        ):
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    "--writable-root",
                    root,
                    "--sandbox-permission-ceiling-env",
                    "TEST_CEILING",
                    "--",
                    sys.executable,
                    "-c",
                    "print('launched')",
                ],
                cwd=root,
                env=os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps({"filesystem": {"deny": [str(target)]}}),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode != 0 and result.stdout == "", result
            assert (
                result.stderr
                == f"sandbox permission ceiling filesystem.deny[0]: {reason}\n"
            ), result
            records.append({"exit_code": result.returncode, "stderr": result.stderr})
    return records


if __name__ == "__main__":
    run_this_suite(__file__)
