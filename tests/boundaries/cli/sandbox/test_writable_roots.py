#!/usr/bin/env -S uv run --script

import os
import json
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.normalization import code, normalize_recording
from support.records import Transcript
from support.requirements import (
    MACOS_SANDBOX,
    SANDBOX,
    case_insensitive_paths,
    requires,
)
from support.suites import run_this_suite


@requires(SANDBOX)
def test_writable_alias_grants_its_target(binary: Path) -> Transcript:
    # fmt: python
    program = code("""
        import errno
        from pathlib import Path

        _ = Path("direct").write_text("allowed")
        _ = Path("../shortcut/through-alias").write_text("allowed")
        for operation, arguments in (
            (Path("locked").write_text, ("blocked",)),
            (Path("../shortcut/locked").write_text, ("blocked",)),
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
        print("alias alone grants target writes; target restrictions remain enforced")
        """)
    transcript = []
    fixture_parent = "/private/tmp" if sys.platform == "darwin" else None
    for source in ("filesystem.read_write", "--writable-root"):
        with TemporaryDirectory(dir=fixture_parent, prefix="alias-café-") as directory:
            host = Path(directory).resolve()
            target = host / "real"
            target.mkdir()
            (target / "locked").write_text("original")
            (target / "secret").write_text("private")
            alias = host / "shortcut"
            alias.symlink_to("real", target_is_directory=True)
            filesystem = {
                "read_only": [str(target / "locked")],
                "deny": [str(target / "secret")],
            }
            options = []
            if source == "filesystem.read_write":
                filesystem["read_write"] = [str(alias)]
            else:
                options = ["--writable-root", str(alias) + os.sep]
            policy = {
                "sandbox": {
                    "profile": "read_only",
                    "network": "enabled",
                    "filesystem": filesystem,
                }
            }
            result = subprocess.run(
                [
                    binary,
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
            )
            assert result.returncode == 0, result
            assert result.stderr == "", result.stderr
            assert (target / "direct").read_text() == "allowed"
            assert (target / "through-alias").read_text() == "allowed"
            assert (target / "locked").read_text() == "original"
            assert (target / "secret").read_text() == "private"
            assert not (host / "outside").exists()
            transcript.append({"grant": source, "stdout": result.stdout})
            if source == "filesystem.read_write":
                resolver_filesystem = filesystem | {"read_write": ["shortcut"]}
                configuration = host / "resolver.json"
                configuration.write_text(
                    json.dumps(
                        {
                            "cache": "host",
                            "resolver": {
                                "sandbox": policy["sandbox"]
                                | {"filesystem": resolver_filesystem}
                            },
                        }
                    )
                )
                resolved = subprocess.run(
                    [
                        binary,
                        "config",
                        "resolve",
                        "--config-file",
                        configuration,
                        "--full",
                        "--format",
                        "json",
                    ],
                    cwd=host,
                    env=os.environ | {"MCP_CONSOLE_HOME": str(host / "console")},
                    capture_output=True,
                    text=True,
                )
                assert resolved.returncode == 0, resolved
                assert resolved.stderr == "", resolved.stderr
                exported = json.loads(resolved.stdout)
                actual = exported["resolver"]["sandbox"]["filesystem"]
                assert actual == resolver_filesystem, actual
                assert '"_console_' not in resolved.stdout, resolved.stdout
                transcript.extend(
                    normalize_recording([{"resolver_filesystem": actual}], host)
                )
    return transcript


@requires(SANDBOX)
def test_unfamiliar_project_requires_explicit_external_alias_target(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as directory:
        fixture = Path(directory).resolve()
        project, outside, home = (
            fixture / name for name in ("project", "outside", "home")
        )
        for path in (project, outside, home, project / "inside"):
            path.mkdir()
        alias = project / "output"
        transcript = []
        for scope in ("sandbox", "resolver.sandbox"):
            permissions = {"filesystem": {"read_write": ["output"]}}
            declaration = (
                {"sandbox": permissions}
                if scope == "sandbox"
                else {"resolver": {"sandbox": permissions}}
            )
            (home / "config.yaml").write_text(json.dumps(declaration), encoding="utf-8")
            alias.symlink_to(outside, target_is_directory=True)
            arguments = [
                binary,
                "config",
                "resolve",
                "--no-project-config",
                "--format",
                "json",
            ]
            options = {
                "cwd": project,
                "env": os.environ | {"MCP_CONSOLE_HOME": str(home)},
                "capture_output": True,
                "text": True,
                "timeout": 30,
            }
            rejected = subprocess.run(arguments, **options)
            assert (rejected.returncode, rejected.stdout) == (1, ""), rejected
            assert "outside the launch directory" in rejected.stderr, rejected

            explicit = subprocess.run(
                [
                    *arguments,
                    "-c",
                    f"{scope}.filesystem.read_write={json.dumps([str(outside)])}",
                ],
                **options,
            )
            assert (explicit.returncode, explicit.stderr) == (0, ""), explicit

            alias.unlink()
            alias.symlink_to(project / "inside", target_is_directory=True)
            internal = subprocess.run(arguments, **options)
            assert (internal.returncode, internal.stderr) == (0, ""), internal
            resolved = json.loads(internal.stdout)
            sandbox = resolved if scope == "sandbox" else resolved["resolver"]
            assert sandbox["sandbox"]["filesystem"]["read_write"] == ["output"], (
                internal
            )
            alias.unlink()
            transcript.append(
                {
                    "policy": scope,
                    "rejected": rejected.stderr.replace(str(fixture), "<workspace>"),
                    "absolute_target_accepted": True,
                    "internal_alias_accepted": True,
                }
            )
        return transcript


@requires(SANDBOX)
def test_writable_alias_rejects_unsupported_paths_before_execution(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as directory:
        host = Path(directory).resolve()
        target = host / "real"
        (target / "child").mkdir(parents=True)
        (target / "locked").write_text("original")
        (host / "shortcut").symlink_to("real", target_is_directory=True)
        (host / "indirect").symlink_to("shortcut", target_is_directory=True)
        (host / "dangling").symlink_to("missing", target_is_directory=True)
        (host / "file-alias").symlink_to("real/locked")
        transcript = []
        for scenario, grant, restrictions, diagnostic in (
            ("dangling grant", "dangling", {}, "writable alias"),
            ("file grant", "file-alias", {}, "writable alias"),
            (
                "parent traversal in grant",
                "shortcut/../real",
                {},
                "parent traversal",
            ),
            (
                "read-only alias",
                "shortcut",
                {"read_only": ["shortcut/locked"]},
                "target path",
            ),
            (
                "deny through another alias",
                "shortcut",
                {"deny": ["indirect/locked"]},
                "target path",
            ),
            (
                "parent traversal in restriction",
                "shortcut",
                {"read_only": ["real/child/../locked"]},
                "parent traversal",
            ),
        ):
            policy = {
                "sandbox": {
                    "profile": "read_only",
                    "network": "enabled",
                    "filesystem": {"read_write": [grant], **restrictions},
                }
            }
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--config-env",
                    "TEST_POLICY",
                    "--",
                    sys.executable,
                    "-c",
                    "print('unexpectedly started')",
                ],
                cwd=host,
                env=dict(os.environ, TEST_POLICY=json.dumps(policy)),
                capture_output=True,
                text=True,
            )
            assert result.returncode != 0, (scenario, result)
            assert result.stdout == "", (scenario, result)
            assert diagnostic in result.stderr, (scenario, result)
            assert (target / "locked").read_text() == "original"
            transcript.append(
                {
                    "scenario": scenario,
                    "exit_code": result.returncode,
                    "stderr": result.stderr.replace(str(host), "<fixture>"),
                }
            )
        return transcript


@requires(MACOS_SANDBOX)
def test_writable_alias_requires_same_macos_target_spelling(binary: Path) -> Transcript:
    with TemporaryDirectory(dir="/private/tmp") as directory:
        workspace = Path(directory)
        target = workspace / "output"
        target.mkdir()
        alternate = Path("/System/Volumes/Data") / target.relative_to("/")
        assert alternate.samefile(target)
        alias = workspace / "shortcut"
        config = workspace / "config.json"
        transcript = []
        for grant, restriction, direct_grant in (
            (target, alternate / "locked", None),
            (Path("/System/Volumes/Data"), target / "locked", None),
            (target, target / "locked", alternate),
            (target, target / "pending" / "locked", alternate / "pending"),
            (alternate, None, None),
        ):
            alias.symlink_to(grant, target_is_directory=True)
            filesystem = {"read_write": [str(alias)]}
            if direct_grant is not None:
                filesystem["read_write"].append(str(direct_grant))
            policy = {"filesystem": filesystem}
            if restriction is None:
                policy["profile"] = "workspace"
                diagnostic = f"must use the workspace spelling '{workspace}'"
            else:
                filesystem["read_only"] = [str(restriction)]
                diagnostic = f"use the writable target path '{direct_grant or grant}'"
            config.write_text(json.dumps({"sandbox": policy}))
            result = subprocess.run(
                [binary, "config", "resolve", "--config-file", config],
                cwd=workspace,
                env=os.environ | {"MCP_CONSOLE_HOME": str(workspace / "console")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 1 and not result.stdout, result
            assert diagnostic in result.stderr, result
            transcript.append(
                {"stderr": result.stderr.replace(workspace.name, "<fixture>")}
            )
            alias.unlink()
        return transcript


@requires(MACOS_SANDBOX, case_insensitive_paths())
def test_writable_alias_checks_missing_root_casing(binary: Path) -> Transcript:
    with TemporaryDirectory() as directory:
        workspace = Path(directory).resolve()
        target = workspace / "output"
        target.mkdir()
        (workspace / "shortcut").symlink_to(target, target_is_directory=True)
        config = workspace / "config.json"
        transcript = []
        for writable, restricted in (
            ("pending", "PENDING"),
            ("écriture", "E\u0301CRITURE"),
        ):
            config.write_text(
                json.dumps(
                    {
                        "sandbox": {
                            "filesystem": {
                                "read_write": ["shortcut", f"output/{writable}"],
                                "read_only": [f"output/{restricted}/locked"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [binary, "config", "resolve", "--config-file", config],
                cwd=workspace,
                env=os.environ | {"MCP_CONSOLE_HOME": str(workspace / "console")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 1 and not result.stdout, result
            assert (
                f"use the writable target path '{target / writable}'" in result.stderr
            ), result
            transcript.append(
                {"stderr": result.stderr.replace(str(workspace), "<workspace>")}
            )
        return transcript


@requires(MACOS_SANDBOX)
def test_writable_alias_allows_distinct_missing_names(binary: Path) -> Transcript:
    with TemporaryDirectory() as directory:
        workspace = Path(directory).resolve()
        (workspace / "output").mkdir()
        (workspace / "shortcut").symlink_to("output", target_is_directory=True)
        config = workspace / "config.json"
        policy = {
            "profile": "workspace",
            "filesystem": {"read_write": ["shortcut", "résultats"]},
        }
        config.write_text(json.dumps({"sandbox": policy}), encoding="utf-8")
        result = subprocess.run(
            [binary, "config", "resolve", "--config-file", config, "--format", "json"],
            cwd=workspace,
            env=os.environ | {"MCP_CONSOLE_HOME": str(workspace / "console")},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0 and not result.stderr, result
        sandbox = json.loads(result.stdout)["sandbox"]
        assert sandbox["profile"] == "workspace", sandbox
        assert sandbox["filesystem"]["read_write"] == ["shortcut", "résultats"]
        return [{"filesystem": sandbox["filesystem"]}]


@requires(MACOS_SANDBOX)
def test_writable_alias_checks_referenced_git_metadata(binary: Path) -> Transcript:
    with TemporaryDirectory(dir="/private/tmp") as directory:
        fixture = Path(directory)
        workspace = fixture / "project"
        workspace.mkdir()
        (fixture / "metadata" / "worktree").mkdir(parents=True)
        (workspace / "metadata-link").symlink_to(
            fixture / "metadata" / "worktree", target_is_directory=True
        )
        alternate = Path("/System/Volumes/Data") / (fixture / "metadata").relative_to(
            "/"
        )
        assert alternate.samefile(fixture / "metadata")
        alias = workspace / "shortcut"
        alias.symlink_to(alternate, target_is_directory=True)
        config = workspace / "config.json"
        transcript = []
        for profile, gitdir, git_access in (
            ("workspace", "../metadata/worktree", "read_only"),
            ("read_only", "../metadata/worktree", "read_only"),
            ("read_only", "metadata-link", "read_only"),
            ("read_only", "../metadata/worktree", "read_write"),
            ("read_only", "../metadata/worktree", "deny"),
        ):
            (workspace / ".git").write_text(f"gitdir: {gitdir}\n")
            filesystem = {"read_write": [str(alias)]}
            if profile == "read_only":
                filesystem["read_only"] = [".git"]
            if git_access in ("read_write", "deny"):
                filesystem["read_write"].append(".git")
            if git_access == "deny":
                filesystem["deny"] = [".git"]
            config.write_text(
                json.dumps({"sandbox": {"profile": profile, "filesystem": filesystem}})
            )
            result = subprocess.run(
                [
                    binary,
                    "config",
                    "resolve",
                    "--config-file",
                    config,
                    "--format",
                    "json",
                ],
                cwd=workspace,
                env=os.environ | {"MCP_CONSOLE_HOME": str(fixture / "console")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            if git_access == "read_write":
                assert result.returncode == 0 and not result.stderr, result
                exported = json.loads(result.stdout)["sandbox"]["filesystem"]
                assert exported["read_write"] == filesystem["read_write"], exported
                assert exported["read_only"] == [".git"], exported
                transcript.extend(
                    normalize_recording([{"filesystem": exported}], fixture)
                )
                continue
            assert result.returncode == 1 and not result.stdout, result
            assert f"use the writable target path '{alternate}'" in result.stderr, (
                result
            )
            transcript.append(
                {
                    "profile": profile,
                    "gitdir": gitdir,
                    "git_access": git_access,
                    "stderr": result.stderr.replace(fixture.name, "<fixture>"),
                }
            )
        return transcript


@requires(MACOS_SANDBOX)
def test_writable_alias_rejects_symlinked_workspace_metadata(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory(dir="/private/tmp") as directory:
        fixture = Path(directory)
        workspace = fixture / "project"
        workspace.mkdir()
        target = fixture / "output"
        target.mkdir()
        (workspace / "shortcut").symlink_to(target, target_is_directory=True)
        config = workspace / "config.json"
        config.write_text(
            json.dumps(
                {
                    "sandbox": {
                        "profile": "workspace",
                        "filesystem": {"read_write": ["shortcut"]},
                    }
                }
            )
        )
        transcript = []
        for name in (".git", ".agents", ".codex", ".aws", ".claude"):
            metadata = workspace / name
            metadata.symlink_to(target, target_is_directory=True)
            result = subprocess.run(
                [binary, "config", "resolve", "--config-file", config],
                cwd=workspace,
                env=os.environ | {"MCP_CONSOLE_HOME": str(fixture / "console")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert (result.returncode, result.stdout) == (1, ""), result
            assert (
                f"restriction '{metadata}' must use a target path without symlinks"
                in (result.stderr)
            ), result
            transcript.append(
                {"stderr": result.stderr.replace(str(fixture), "<workspace>")}
            )
            metadata.unlink()
        return transcript


@requires(SANDBOX)
def test_writable_roots_cover_complete_subtrees(binary: Path) -> Transcript:
    # fmt: python
    script = code(r"""
        import errno
        import sys
        from pathlib import Path

        root = Path("writable")
        names = (".git", ".agents", ".codex", ".aws")
        launch = int(sys.argv[1])
        if launch == 1:
            assert sorted(path.name for path in root.iterdir()) == ["read-only", "secret"]
        for name in names:
            for nested in ("ordinary", *names):
                directory = root / name / nested
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / "value"
                if launch == 2:
                    assert path.read_text() == "1"
                path.write_text(str(launch))
                assert path.read_text() == str(launch)
                disposable = directory / "disposable"
                disposable.write_text("remove")
                disposable.unlink()
        assert (root / "read-only").read_text() == "unchanged"
        for path in (root / "read-only", root / "secret", Path("outside")):
            try:
                path.write_text("escaped")
            except OSError as error:
                assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
            else:
                raise AssertionError(f"unexpected write: {path}")
        try:
            (root / "secret").read_text()
        except OSError as error:
            assert error.errno in (errno.EACCES, errno.EPERM)
        else:
            raise AssertionError("unexpected read of denied file")
        print("complete subtree writable; explicit exclusions retained")
        """)
    transcript = []
    for source in ("--writable-root", "filesystem.read_write"):
        with TemporaryDirectory() as directory:
            host = Path(directory).resolve()
            writable = host / "writable"
            writable.mkdir()
            (writable / "read-only").write_text("unchanged")
            (writable / "secret").write_text("private")
            filesystem = {
                "read_only": [str(writable / "read-only")],
                "deny": [str(writable / "secret")],
            }
            options = []
            if source == "--writable-root":
                options = ["--writable-root", str(writable)]
            else:
                filesystem["read_write"] = [str(writable)]
            config = host / "policy.json"
            config.write_text(json.dumps({"sandbox": {"filesystem": filesystem}}))
            for launch in (1, 2):
                result = subprocess.run(
                    [
                        binary,
                        "sandbox",
                        "--config-file",
                        config,
                        *options,
                        "--",
                        sys.executable,
                        "-c",
                        script,
                        str(launch),
                    ],
                    cwd=host,
                    env=dict(os.environ, MCP_CONSOLE_HOME=str(host / "home")),
                    capture_output=True,
                    text=True,
                )
                assert result.returncode == 0, (result.stdout, result.stderr)
                assert result.stderr == ""
                assert (
                    result.stdout
                    == "complete subtree writable; explicit exclusions retained\n"
                )
                assert (writable / "read-only").read_text() == "unchanged"
                assert (writable / "secret").read_text() == "private"
                assert not (host / "outside").exists()
                transcript.append(
                    {"grant": source, "launch": launch, "stdout": result.stdout}
                )
    return transcript


@requires(SANDBOX)
def test_writable_roots_augment_default_permissions(binary: Path) -> Transcript:
    return _augment_default_permissions(binary)


@requires(SANDBOX)
def test_project_grants_combine_with_cli_roots(binary: Path) -> Transcript:
    return _augment_default_permissions(binary, configured=True)


def _augment_default_permissions(binary: Path, configured: bool = False) -> Transcript:
    # fmt: python
    script = code(r"""
        import errno
        import os
        from pathlib import Path
        import socket
        import subprocess
        import sys

        host = Path.cwd()
        temporary = Path(os.environ["TMPDIR"])
        assert not host.is_relative_to(temporary)
        assert not temporary.is_relative_to(host)
        (temporary / "private").write_text("still writable")
        print("private storage remains writable")


        def denied(path: Path) -> None:
            try:
                path.write_text("must not be written")
            except OSError as error:
                assert error.errno in (errno.EPERM, errno.EACCES, errno.EROFS)
                print(f"write denied: {path.relative_to(host)}")
            else:
                raise AssertionError(f"unexpected write: {path}")


        for name in ("output café 雪", "cache"):
            root = host / name
            if sys.argv[1] == "denied":
                denied(root / "created")
                continue
            created = root / "created"
            created.write_text("created")
            assert created.read_text() == "created"
            existing = root / "existing"
            assert existing.read_text() == "original"
            existing.write_text("modified")
            assert existing.read_text() == "modified"
            created.unlink()
            assert not created.exists()
            subprocess.run(["touch", str(root / "child")], check=True)
            assert (root / "child").is_file()
            print(f"create, modify, delete, subprocess write allowed: {name}")

        denied(host / "parent-write")
        denied(host / "neighbor" / "created")
        denied(host / "output café 雪" / "escape" / "created")
        try:
            socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=2)
        except OSError:
            print("network remains denied")
        else:
            raise AssertionError("network was allowed")
        """)
    transcript = []
    with TemporaryDirectory() as directory, socket.socket() as listener:
        host = Path(directory).resolve()
        roots = [host / "output café 雪", host / "cache"]
        for root in [*roots, host / "neighbor"]:
            root.mkdir()
            (root / "existing").write_text("original")
        (roots[0] / "escape").symlink_to(host / "neighbor", target_is_directory=True)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        for allowed in (False, True):
            # Exercise one relative and one absolute argument, each kept whole.
            options = (
                ["--writable-root", roots[0].name, "--writable-root", str(roots[1])]
                if allowed
                else []
            )
            if configured and allowed:
                config = host / ".agents/console/config.yaml"
                config.parent.mkdir(parents=True)
                config.write_text(
                    code("""
                    sandbox:
                      filesystem:
                        read_write: [./output café 雪]
                    """),
                    encoding="utf-8",
                )
                options = ["--writable-root", str(roots[1])]
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    *options,
                    "--",
                    sys.executable,
                    "-c",
                    script,
                    "allowed" if allowed else "denied",
                    str(listener.getsockname()[1]),
                ],
                cwd=host,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, result.stderr
            assert result.stderr == ""
            for root in roots:
                assert root.is_dir(), "retirement removed a user directory"
                assert (root / "existing").read_text() == (
                    "modified" if allowed else "original"
                )
                assert (root / "child").exists() == allowed
            assert (host / "neighbor" / "existing").read_text() == "original"
            assert not (host / "neighbor" / "created").exists()
            assert not (host / "parent-write").exists()
            transcript.append(
                {
                    "writable_roots": [root.name for root in roots] if allowed else [],
                    "stdout": result.stdout,
                }
            )
    return transcript


@requires(SANDBOX)
def test_accepts_file_and_missing_writable_roots(binary: Path) -> Transcript:
    # fmt: python
    script = code(r"""
        import errno
        from pathlib import Path

        assert not Path("future output").exists()
        file = Path("output café 雪.txt")
        assert file.read_text() == "original"
        _ = file.write_text("updated")
        assert file.read_text() == "updated"
        print("single file updated; missing root was not created")
        for path in (Path("neighbor"), Path("unlisted")):
            try:
                _ = path.write_text("must not be written")
            except OSError as error:
                assert error.errno in (errno.EPERM, errno.EACCES, errno.EROFS)
                print(f"write denied: {path}")
            else:
                raise AssertionError(f"unexpected write: {path}")
        """)
    arguments = [
        "sandbox",
        "--writable-root",
        "output café 雪.txt",
        "--writable-root",
        "future output",
    ]
    with TemporaryDirectory() as directory:
        host = Path(directory)
        for name in ("output café 雪.txt", "neighbor"):
            (host / name).write_text("original")
        result = subprocess.run(
            [binary, *arguments, "--", sys.executable, "-c", script],
            cwd=host,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert (host / "output café 雪.txt").read_text() == "updated"
        assert (host / "neighbor").read_text() == "original"
        assert not (host / "future output").exists()
        assert not (host / "unlisted").exists()
    return [
        {
            "arguments": arguments,
            "python": script,
            "exit_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    ]


def test_rejects_invalid_writable_roots_before_starting(binary: Path) -> Transcript:
    transcript = []
    for command in ("serve", "sandbox"):
        arguments = [command, "--writable-root", ""]
        if command == "sandbox":
            arguments += ["--", "/bin/echo", "workload started"]
        result = subprocess.run(
            [binary, *arguments],
            input="",
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2, result.stderr
        assert result.stdout == ""
        assert "a value is required for '--writable-root" in result.stderr
        transcript.append(
            {
                "arguments": arguments,
                "exit_code": result.returncode,
                "stderr": result.stderr,
            }
        )
    return transcript


@requires(SANDBOX)
def test_rejects_non_utf8_writable_roots_before_starting(binary: Path) -> Transcript:
    transcript = []
    for command in (b"serve", b"sandbox"):
        arguments = [command, b"--writable-root", b"non-utf8-\xff"]
        if command == b"sandbox":
            arguments += [b"--", b"/bin/echo", b"workload started"]
        result = subprocess.run(
            [os.fsencode(binary), *arguments],
            input="",
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, result.stderr
        assert result.stdout == ""
        assert result.stderr == "writable root 'non-utf8-�' is not valid UTF-8\n", (
            result.stderr
        )
        transcript.append(
            {
                "arguments_bytes": repr(arguments),
                "exit_code": result.returncode,
                "stderr": result.stderr,
            }
        )
    return transcript


def test_rejects_conflicting_writable_root_options(binary: Path) -> Transcript:
    transcript = []
    for arguments in (
        ["serve", "--no-sandbox", "--writable-root", "."],
        [
            "sandbox",
            "--runner-config-env",
            "POLICY",
            "--writable-root",
            ".",
            "--",
            "/bin/echo",
            "workload started",
        ],
    ):
        result = subprocess.run(
            [binary, *arguments],
            input="",
            capture_output=True,
            text=True,
            env={**os.environ, "NO_COLOR": "1"},
        )
        assert result.returncode == 2, result.stderr
        assert result.stdout == ""
        assert "cannot be used with" in result.stderr
        assert "--writable-root" in result.stderr
        transcript.append(
            {
                "arguments": arguments,
                "exit_code": result.returncode,
                "stderr": result.stderr.replace(
                    "Usage: mcp-console.exe ", "Usage: mcp-console "
                ),
            }
        )
    return transcript


if __name__ == "__main__":
    run_this_suite(__file__)
