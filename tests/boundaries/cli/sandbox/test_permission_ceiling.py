"""The permission ceiling constrains the final policy independently of user configuration."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.normalization import code
from support.records import Transcript
from support.requirements import MACOS_SANDBOX, SANDBOX, requires
from support.sandbox_configuration import http_origin_port
from support.suites import run_this_suite


def test_invalid_permission_ceiling_fails_before_launch(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        file_source = ["--sandbox-permission-ceiling", "ceiling.yaml"]
        env_source = ["--sandbox-permission-ceiling-env", "TEST_CEILING"]
        (root / "ceiling-directory").mkdir()
        for name, source, payload in (
            ("missing file", file_source, None),
            ("directory", ["--sandbox-permission-ceiling", "ceiling-directory"], None),
            ("invalid YAML file", file_source, "filesystem: [private-value"),
            ("missing variable", env_source, None),
            ("invalid YAML variable", env_source, "filesystem: [private-value"),
            ("unknown field", file_source, '{"filesystem":{"allow":["."]}}'),
            ("path glob", file_source, '{"filesystem":{"deny":["./private/*"]}}'),
            ("empty path", file_source, '{"filesystem":{"deny":[""]}}'),
            ("parent traversal", file_source, '{"filesystem":{"deny":["a/../b"]}}'),
            (
                "write path glob",
                file_source,
                '{"filesystem":{"deny_write":["private-value/*"]}}',
            ),
            (
                "domain URL",
                env_source,
                '{"network":{"domains":{"allow_only":["https://example.com"]}}}',
            ),
            (
                "private domain pattern",
                env_source,
                '{"network":{"domains":{"deny":["other.invalid","private-value[12].invalid"]}}}',
            ),
            ("binding type", env_source, '{"network":{"deny_local_binding":"auto"}}'),
            ("ordinary allow key", file_source, '{"network":{"domains":{"allow":[]}}}'),
            (
                "ordinary binding key",
                env_source,
                '{"network":{"allow_local_binding":false}}',
            ),
        ):
            environment = os.environ | {"MCP_CONSOLE_HOME": str(root / "home")}
            environment.pop("TEST_CEILING", None)
            if payload is not None and "--sandbox-permission-ceiling" in source:
                (root / "ceiling.yaml").write_text(payload, encoding="utf-8")
            if payload is not None and "--sandbox-permission-ceiling-env" in source:
                environment["TEST_CEILING"] = payload
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    *source,
                    "--",
                    sys.executable,
                    "-c",
                    "print('workload started')",
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode != 0 and result.stdout == "", (name, result)
            assert "ceiling" in result.stderr.lower(), (name, result)
            if name == "directory":
                assert "must be a regular file" in result.stderr, result
            if name == "parent traversal":
                assert ".." in result.stderr, result
            if name == "private domain pattern":
                assert "network.domains.deny[1]" in result.stderr, result
            if name == "write path glob":
                assert "filesystem.deny_write[0]" in result.stderr, result
            assert "private-value" not in result.stderr
            records.append(
                {
                    "case": name,
                    "exit_code": result.returncode,
                    "stderr": result.stderr.replace(str(root), "<workspace>"),
                }
            )
    return records


def test_domain_ceiling_rejects_upstream_proxy(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "ceiling.yaml").write_text(
            "network: {domains: {allow_only: [mirror.example]}}", encoding="utf-8"
        )
        result = subprocess.run(
            [
                binary,
                "sandbox",
                "--no-config",
                "--sandbox-permission-ceiling",
                "ceiling.yaml",
                "-c",
                "sandbox.network={proxy: {allow_upstream_proxy: true}}",
                "--",
                sys.executable,
                "-c",
                "print('workload started')",
            ],
            cwd=root,
            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 1 and result.stdout == "", result
        assert result.stderr == (
            "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy\n"
        ), result
        return [
            {
                "exit_code": result.returncode,
                "stderr": result.stderr,
            }
        ]


def test_conflicting_permission_ceiling_sources_fail_before_launch(
    binary: Path,
) -> Transcript:
    file_source = ["--sandbox-permission-ceiling", "ceiling.yaml"]
    env_source = ["--sandbox-permission-ceiling-env", "TEST_CEILING"]
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "ceiling.yaml").write_text("{}", encoding="utf-8")
        records = []
        for arguments in (
            [*file_source, "sandbox", *env_source],
            [*env_source, "sandbox", *file_source],
            ["sandbox", *file_source, *env_source],
        ):
            result = subprocess.run(
                [
                    binary,
                    *arguments,
                    "--no-config",
                    "--writable-root",
                    ".",
                    "--",
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path('launched').touch(); print('launched')",
                ],
                cwd=root,
                env=os.environ
                | {"MCP_CONSOLE_HOME": str(root / "home"), "TEST_CEILING": "{}"},
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert (
                result.returncode != 0
                and not result.stdout
                and not (root / "launched").exists()
            ), result
            assert all(
                flag in result.stderr for flag in (file_source[0], env_source[0])
            ), result
            records.append(
                {
                    "arguments": arguments,
                    "exit_code": result.returncode,
                    "stderr": result.stderr,
                }
            )
        return records


def test_repeated_ceiling_source_across_subcommand_fails_before_capture(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        environment = os.environ | {"MCP_CONSOLE_HOME": str(root / "home")}
        environment.pop("FIRST_CEILING", None)
        environment.pop("SECOND_CEILING", None)
        for flag, first, second in (
            ("--sandbox-permission-ceiling", "first.yaml", "second.yaml"),
            ("--sandbox-permission-ceiling-env", "FIRST_CEILING", "SECOND_CEILING"),
        ):
            for command in ("serve", "sandbox"):
                arguments = [flag, first, command, f"{flag}={second}"]
                target = (
                    ["--", sys.executable, "-c", "print('launched')"]
                    if command == "sandbox"
                    else []
                )
                result = subprocess.run(
                    [binary, *arguments, "--no-config", *target],
                    cwd=root,
                    env=environment,
                    input="",
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert result.returncode != 0 and not result.stdout, result
                assert result.stderr == f"{flag} may only be supplied once\n", result
                records.append(
                    {
                        "arguments": arguments,
                        "exit_code": result.returncode,
                        "stderr": result.stderr,
                    }
                )
    return records


def test_permission_ceiling_rejects_unsupported_launch_paths(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        (root / "ceiling.yaml").write_text(
            "filesystem: {deny_write: [./reference]}", encoding="utf-8"
        )
        environment = os.environ | {
            "MCP_CONSOLE_HOME": str(root / "home"),
            "TEST_RUNNER": "{}",
        }
        for arguments in (
            ["serve", "--no-sandbox"],
            ["config", "resolve"],
            ["warmup"],
            [
                "sandbox",
                "--runner-config-env",
                "TEST_RUNNER",
                "--",
                sys.executable,
                "-c",
                "print('workload started')",
            ],
            [
                "sandbox",
                "--settings-env",
                "TEST_RUNNER",
                "--",
                sys.executable,
                "-c",
                "print('workload started')",
            ],
        ):
            result = subprocess.run(
                [binary, "--sandbox-permission-ceiling", "ceiling.yaml", *arguments],
                cwd=root,
                env=environment,
                input="",
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode != 0 and result.stdout == "", (arguments, result)
            assert "ceiling" in result.stderr.lower(), (arguments, result)
            records.append(
                {
                    "arguments": arguments[:-3] if "--" in arguments else arguments,
                    "exit_code": result.returncode,
                    "stderr": result.stderr,
                }
            )
    return records


def test_ordinary_configuration_cannot_set_or_clear_the_permission_ceiling(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "ceiling.yaml").write_text(
            "filesystem: {deny: [./private]}", encoding="utf-8"
        )
        for value, source in (
            ("{filesystem: {deny: [./private]}}", []),
            ("null", ["--sandbox-permission-ceiling", "ceiling.yaml"]),
        ):
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    *source,
                    "-c",
                    f"sandbox.permission_ceiling={value}",
                    "--",
                    sys.executable,
                    "-c",
                    "print('workload started')",
                ],
                cwd=root,
                env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode != 0 and not result.stdout, result
            assert "unknown field `permission_ceiling`" in result.stderr, result
            records.append(
                {
                    "value": value,
                    "exit_code": result.returncode,
                    "stderr": result.stderr,
                }
            )
    return records


def test_permission_ceiling_rejects_reserved_transport_and_trusted_warmup(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        for name, variable, extra in (
            ("reserved transport", "MCP_CONSOLE_CEILING", {}),
            ("trusted warmup", "TEST_CEILING", {"MCP_CONSOLE_TRUSTED_WARMUP": "1"}),
        ):
            result = subprocess.run(
                [
                    binary,
                    "serve",
                    "--no-config",
                    "--sandbox-permission-ceiling-env",
                    variable,
                ],
                cwd=root,
                env=os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    variable: '{"filesystem":{"deny":["./private"]}}',
                }
                | extra,
                input="",
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode != 0 and result.stdout == "", (name, result)
            assert "ceiling" in result.stderr.lower(), (name, result)
            records.append(
                {"case": name, "exit_code": result.returncode, "stderr": result.stderr}
            )
    return records


@requires(SANDBOX)
def test_empty_permission_ceiling_preserves_access_and_consumes_the_environment(
    binary: Path,
) -> Transcript:
    # fmt: python
    script = code(r"""
        import os
        import sys
        from pathlib import Path

        assert sys.argv[1:] == ["--sandbox-permission-ceiling-env", "FORWARDED"]
        assert "TEST_CEILING" not in os.environ
        assert os.environ["ORDINARY_VALUE"] == "retained"
        assert Path("ordinary").read_text() == "before"
        Path("ordinary").write_text("after")
        print("ordinary access retained; ceiling variable absent")
        """)
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        (root / "ordinary").write_text("before")
        result = subprocess.run(
            [
                binary,
                "sandbox",
                "--no-config",
                "--sandbox-permission-ceiling-env",
                "TEST_CEILING",
                "-c",
                "sandbox.profile=workspace",
                "-c",
                "sandbox.network=enabled",
                "-c",
                "inherit_environment=false",
                "-c",
                'environment={TEST_CEILING: "reintroduced", ORDINARY_VALUE: "retained"}',
                "--",
                sys.executable,
                "-c",
                script,
                "--sandbox-permission-ceiling-env",
                "FORWARDED",
            ],
            cwd=root,
            env=os.environ
            | {
                "MCP_CONSOLE_HOME": str(root / "home"),
                "TEST_CEILING": "filesystem: {deny_write: []}",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert (result.returncode, result.stderr) == (0, ""), result
        assert result.stdout == "ordinary access retained; ceiling variable absent\n", (
            result
        )
        assert (root / "ordinary").read_text() == "after"
        return [{"stdout": result.stdout}]


@requires(MACOS_SANDBOX)
def test_binding_ceiling_denies_servers_and_preserves_outbound_connections(
    binary: Path,
) -> Transcript:
    # fmt: python
    script = code(r"""
        import errno
        import http.client
        import os
        import socket
        import sys
        from urllib.parse import urlsplit

        assert "TEST_CEILING" not in os.environ
        denied = sys.argv[2] == "denied"
        for operation in (
            lambda sock: sock.bind(("127.0.0.1", 0)),
            lambda sock: sock.listen(1),
        ):
            with socket.socket() as sock:
                try:
                    operation(sock)
                except OSError as error:
                    assert denied and error.errno == errno.EPERM, error
                else:
                    assert not denied, "binding ceiling was reopened"
        port = int(sys.argv[1])
        if sys.argv[3] == "proxy":
            proxy = urlsplit(os.environ["HTTP_PROXY"])
            connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=3)
            connection.set_tunnel("127.0.0.1", port)
        else:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        connection.request("GET", "/")
        response = connection.getresponse()
        assert (response.status, response.read()) == (200, b"allowed")
        connection.close()
        print(f"bind and listen {sys.argv[2]}; ordinary outbound connection retained")
        """)
    with TemporaryDirectory() as temporary, http_origin_port() as origin_port:
        root = Path(temporary).resolve()
        records = []
        proxy = (
            '{proxy: {mode: full, domains: {allow: ["*"]}}, allow_local_binding: true}'
        )
        environment = os.environ.copy()
        environment.pop("CODEX_NETWORK_PROXY_ACTIVE", None)
        for network, ceiling, outcome, route in (
            ("enabled", {}, "allowed", "direct"),
            ("enabled", {"deny_local_binding": False}, "allowed", "direct"),
            ("enabled", {"deny_local_binding": True}, "denied", "direct"),
            (proxy, {}, "allowed", "proxy"),
            (proxy, {"deny_local_binding": True}, "denied", "proxy"),
        ):
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    "--sandbox-permission-ceiling-env",
                    "TEST_CEILING",
                    "-c",
                    f"sandbox.network={network}",
                    "--",
                    sys.executable,
                    "-c",
                    script,
                    str(origin_port),
                    outcome,
                    route,
                ],
                cwd=root,
                env=environment
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps({"network": ceiling}),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert (result.returncode, result.stderr) == (0, ""), result
            assert result.stdout == (
                f"bind and listen {outcome}; ordinary outbound connection retained\n"
            ), result
            records.append(
                {
                    "network": network,
                    "network_ceiling": ceiling,
                    "stdout": result.stdout,
                }
            )
        return records


if __name__ == "__main__":
    run_this_suite(__file__)
