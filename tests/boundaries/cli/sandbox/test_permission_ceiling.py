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
from support.requirements import SANDBOX, requires
from support.sandbox_configuration import ceiling_warning, host_tcp_ports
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
        assert result.stderr == ceiling_warning(
            "sandbox.network.proxy.allow_upstream_proxy"
        ) + (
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


@requires(SANDBOX)
def test_permission_ceiling_closes_descendant_grants_and_retains_user_denials(
    binary: Path,
) -> Transcript:
    # fmt: python
    script = code(r"""
        import os
        from pathlib import Path

        assert "TEST_CEILING" not in os.environ
        assert "TEST_CONFIG" not in os.environ
        Path("public/created").write_text("permitted")
        reference = Path("reference")
        assert reference.read_text() == "published"
        try:
            reference.write_text("changed")
        except OSError:
            pass
        else:
            raise AssertionError("wrote to a file protected by deny_write")
        for name in ("protected/child/secret", "user-secret"):
            path = Path(name)
            for operation in (path.read_text, lambda: path.write_text("escaped")):
                try:
                    operation()
                except OSError:
                    pass
                else:
                    raise AssertionError(f"denied operation succeeded: {name}")
        print("descendant grants capped; user denial retained; public write allowed")
        """)
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve() / "workspace"
        root.mkdir()
        (root / "protected/child").mkdir(parents=True)
        (root / "protected/child/secret").write_text("protected")
        (root / "user-secret").write_text("user denial")
        (root / "reference").write_text("published")
        (root / "public").mkdir()
        config = {
            "sandbox": {
                "profile": "workspace",
                # This case exercises filesystem permissions with the network enabled.
                "network": "enabled",
                "filesystem": {
                    "read_write": ["./protected/child", "./public"],
                    "read_only": ["./protected/child/secret"],
                    "deny": ["./user-secret"],
                },
            },
        }
        policy = root / "launcher"
        policy.mkdir()
        payload = "filesystem:\n  deny: [./protected]\n  deny_write: [./reference, ./user-secret]\n"
        (policy / "ceiling.yaml").write_text(payload, encoding="utf-8")
        home = root.parent / "launcher home"
        home.mkdir()
        (home / "ceiling.json").write_text(
            json.dumps(
                {
                    "filesystem": {
                        "deny": ["./protected"],
                        "deny_write": ["./reference", "./user-secret"],
                    }
                }
            ),
            encoding="utf-8",
        )
        selected = root / "ordinary.json"
        selected.write_text(json.dumps(config), encoding="utf-8")
        for source, arguments in (
            (
                "YAML file",
                [
                    "--config-file",
                    str(selected),
                    "--sandbox-permission-ceiling",
                    "launcher/ceiling.yaml",
                ],
            ),
            (
                "JSON file",
                [
                    "--config-env",
                    "TEST_CONFIG",
                    "--sandbox-permission-ceiling",
                    "~/ceiling.json",
                ],
            ),
            (
                "environment",
                [
                    "--config-env",
                    "TEST_CONFIG",
                    "--sandbox-permission-ceiling-env",
                    "TEST_CEILING",
                ],
            ),
        ):
            environment = os.environ | {"MCP_CONSOLE_HOME": str(root / "home")}
            environment.pop("TEST_CONFIG", None)
            environment.pop("TEST_CEILING", None)
            if "--config-env" in arguments:
                environment["TEST_CONFIG"] = json.dumps(config)
            if source == "JSON file":
                environment["HOME"] = str(home)
            if source == "environment":
                environment["TEST_CEILING"] = payload
                environment["TEST_CONFIG"] = json.dumps(
                    config
                    | {
                        "environment": {
                            "TEST_CEILING": "ordinary settings cannot reintroduce it"
                        }
                    }
                )
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    *arguments,
                    "--writable-root",
                    "protected/child",
                    "-c",
                    "sandbox.filesystem.read_write=[protected/child, public]",
                    "--",
                    sys.executable,
                    "-c",
                    script,
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result
            assert result.stderr == ceiling_warning(
                "sandbox.filesystem.read_only[0]",
                "sandbox.filesystem.read_write[0]",
                "--writable-root[0]",
                "sandbox.profile",
            ), result
            assert result.stdout == (
                "descendant grants capped; user denial retained; public write allowed\n"
            ), result
            assert (root / "protected/child/secret").read_text() == "protected"
            assert (root / "user-secret").read_text() == "user denial"
            assert (root / "public/created").read_text() == "permitted"
            records.append(
                {"source": source, "stdout": result.stdout, "stderr": result.stderr}
            )
    return records


@requires(SANDBOX)
def test_permission_ceiling_follows_symlink_grants_into_protected_subtrees(
    binary: Path,
) -> Transcript:
    # fmt: python
    script = code(r"""
        from pathlib import Path

        for name in ("protected/child/secret", "alias/child/secret"):
            path = Path(name)
            for operation in (path.read_text, lambda: path.write_text("escaped")):
                try:
                    operation()
                except OSError:
                    pass
                else:
                    raise AssertionError(f"alias reopened protected path: {name}")
        print("direct and symlink access remain denied")
        """)
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        (root / "protected/child").mkdir(parents=True)
        (root / "protected/child/secret").write_text("protected")
        (root / "alias").symlink_to(root / "protected", target_is_directory=True)
        result = subprocess.run(
            [
                binary,
                "sandbox",
                "--no-config",
                "--sandbox-permission-ceiling-env",
                "TEST_CEILING",
                "--writable-root",
                "alias/child",
                "-c",
                "sandbox.filesystem.read_only=[alias/child/secret]",
                "-c",
                "sandbox.network=enabled",
                "--",
                sys.executable,
                "-c",
                script,
            ],
            cwd=root,
            env=os.environ
            | {
                "MCP_CONSOLE_HOME": str(root / "home"),
                "TEST_CEILING": '{"filesystem":{"deny":["./protected"]}}',
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result
        assert result.stderr == ceiling_warning(
            "sandbox.filesystem.read_only[0]", "--writable-root[0]"
        ), result
        assert result.stdout == "direct and symlink access remain denied\n", result
        assert (root / "protected/child/secret").read_text() == "protected"
        return [{"stdout": result.stdout, "stderr": result.stderr}]


@requires(SANDBOX)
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
            connection.connect()
            connection.close()
        else:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                pass
        print(f"bind and listen {sys.argv[2]}; ordinary outbound connection retained")
        """)
    with TemporaryDirectory() as temporary, host_tcp_ports() as ports:
        root = Path(temporary).resolve()
        records = []
        proxy = (
            '{proxy: {mode: full, domains: {allow: ["*"]}}, allow_local_binding: true}'
        )
        for network, ceiling, outcome, route in (
            ("enabled", {}, "allowed", "direct"),
            ("enabled", {"deny_local_binding": False}, "allowed", "direct"),
            ("enabled", {"deny_local_binding": True}, "denied", "direct"),
            (proxy, {}, "allowed", "proxy"),
            (proxy, {"deny_local_binding": True}, "denied", "proxy"),
            (
                "enabled",
                {"domains": {"allow_only": ["127.0.0.1"]}, "deny_local_binding": True},
                "denied",
                "proxy",
            ),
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
                    str(ports[0]),
                    outcome,
                    route,
                ],
                cwd=root,
                env=os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps({"network": ceiling}),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result
            expected_warning = ""
            if network == proxy and ceiling.get("deny_local_binding"):
                expected_warning = ceiling_warning(
                    "sandbox.network.allow_local_binding"
                )
            elif ceiling.get("domains"):
                expected_warning = ceiling_warning("sandbox.network")
            assert result.stderr == expected_warning, result
            assert result.stdout == (
                f"bind and listen {outcome}; ordinary outbound connection retained\n"
            ), result
            records.append(
                {
                    "network": network,
                    "network_ceiling": ceiling,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }
            )
        return records


@requires(SANDBOX)
def test_network_ceiling_forces_filtering_without_enabling_network(
    binary: Path,
) -> Transcript:
    # fmt: python
    script = code(r"""
        import http.client
        import json
        import os
        import socket
        import sys
        from urllib.parse import urlsplit

        assert "TEST_CEILING" not in os.environ
        filtered = sys.argv[1] == "filtered"
        assert (os.environ.get("CODEX_NETWORK_PROXY_ACTIVE") == "1") == filtered
        proxy_ports = set()
        if filtered:
            proxy = urlsplit(os.environ["HTTP_PROXY"])
            proxy_ports = {
                urlsplit(os.environ[key]).port
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
            }
            connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=5)
            connection.request("GET", "http://blocked.example.invalid/")
            response = connection.getresponse()
            assert response.status == 403, (response.status, response.read())
            connection.close()
        port = next(port for port in json.loads(sys.argv[2]) if port not in proxy_ports)
        if sys.argv[3] == "overlap":
            tunnel = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=5)
            tunnel.set_tunnel("127.0.0.1", port)
            tunnel.connect()
            tunnel.close()
            print("shared destination reached through the proxy")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2)
        except OSError:
            pass
        else:
            raise AssertionError("direct connection escaped the network ceiling")
        print(
            "filtered denial; direct route closed" if filtered else "network remains disabled"
        )
        """)
    records = []
    with TemporaryDirectory() as temporary, host_tcp_ports() as ports:
        root = Path(temporary).resolve()
        for name, network, domains, filtered in (
            ("enabled with empty allow_only", "enabled", {"allow_only": []}, True),
            (
                "enabled with deny",
                "enabled",
                {"deny": ["blocked.example.invalid"]},
                True,
            ),
            (
                "empty requested allowlist",
                {"proxy": {"domains": {"allow": []}}},
                {"allow_only": ["*"]},
                True,
            ),
            (
                "overlapping allowlists",
                {
                    "proxy": {
                        "mode": "full",
                        "domains": {"allow": ["127.0.0.1", "blocked.example.invalid"]},
                    },
                    "allow_local_binding": True,
                },
                {"allow_only": ["127.0.0.1", "*.allowed.example.invalid"]},
                True,
            ),
            (
                "allow_only includes a destination outside the ordinary allowlist",
                {"proxy": {"domains": {"allow": ["*.allowed.example.invalid"]}}},
                {"allow_only": ["blocked.example.invalid"]},
                True,
            ),
            ("disabled stays disabled", "restricted", {"allow_only": ["*"]}, False),
        ):
            environment = {
                key: value
                for key, value in os.environ.items()
                if "proxy" not in key.lower() and not key.startswith("CODEX_NETWORK_")
            }
            environment.update(
                {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "TEST_CEILING": json.dumps({"network": {"domains": domains}}),
                }
            )
            result = subprocess.run(
                [
                    binary,
                    "sandbox",
                    "--no-config",
                    "--sandbox-permission-ceiling-env",
                    "TEST_CEILING",
                    "-c",
                    f"sandbox.network={json.dumps(network)}",
                    "--",
                    sys.executable,
                    "-c",
                    script,
                    "filtered" if filtered else "disabled",
                    json.dumps(ports),
                    "overlap" if name == "overlapping allowlists" else "",
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, (name, result)
            expected_warning = ""
            if network == "enabled":
                expected_warning = ceiling_warning("sandbox.network")
            elif name in (
                "overlapping allowlists",
                "allow_only includes a destination outside the ordinary allowlist",
            ):
                expected_warning = ceiling_warning(
                    "sandbox.network.proxy.domains.allow"
                )
            assert result.stderr == expected_warning, (name, result)
            expected = (
                "filtered denial; direct route closed\n"
                if filtered
                else "network remains disabled\n"
            )
            if name == "overlapping allowlists":
                expected = "shared destination reached through the proxy\n" + expected
            assert result.stdout == expected, (name, result)
            records.append(
                {"case": name, "stdout": result.stdout, "stderr": result.stderr}
            )
    return records


if __name__ == "__main__":
    run_this_suite(__file__)
