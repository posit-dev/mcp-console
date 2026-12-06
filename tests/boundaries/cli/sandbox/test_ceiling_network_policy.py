#!/usr/bin/env -S uv run --script

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.normalization import code
from support.sandbox_configuration import http_origin_port
from support.native import LOADER_VARIABLE, build_interposer
from support.records import Transcript
from support.requirements import LINUX_SANDBOX, MACOS_SANDBOX, NATIVE_FIXTURES, requires
from support.suites import run_this_suite


def launch(
    binary: Path, root: Path, ordinary: str | dict, ceiling: dict, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            binary,
            "sandbox",
            "--no-config",
            "--sandbox-permission-ceiling-env",
            "TEST_CEILING",
            "-c",
            "sandbox.network=" + json.dumps(ordinary),
            "--",
            sys.executable,
            "-c",
            "print('started')",
        ],
        cwd=root,
        env=env
        | {
            "TEST_CEILING": json.dumps({"network": ceiling}),
            "MCP_CONSOLE_HOME": str(root / "console"),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )


@requires(LINUX_SANDBOX, NATIVE_FIXTURES)
def test_managed_proxy_receives_the_intersection(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        capture = root / "payload"
        env = os.environ | {
            LOADER_VARIABLE: str(build_interposer(root, "runner_configuration")),
            "MCP_CONSOLE_TEST_RUNNER_CONFIGURATION": str(capture),
        }
        transcript = []
        for grants, ceiling_allow, expected in [
            (
                ["POSIT.co", "api.posit.co", "docs.posit.co", "other.example"],
                ["*.POSIT.co"],
                ["api.posit.co"],
            ),
            (["*"], ["**.posit.co"], ["**.posit.co"]),
            (["*.posit.co"], ["**.posit.co", "other.example"], ["*.posit.co"]),
        ]:
            ordinary = {
                "proxy": {
                    "mode": "limited",
                    "domains": {
                        "allow": grants,
                        "deny": ["blocked.posit.co"],
                    },
                },
                "allow_local_binding": False,
            }
            ceiling = {
                "domains": {
                    "allow_only": ceiling_allow,
                    "deny": ["docs.posit.co", "localhost"],
                }
            }
            result = launch(binary, root, ordinary, ceiling, env)
            assert result.returncode == 0 and result.stdout == "started\n", result
            policy = json.loads(capture.read_text())
            capture.unlink()
            assert policy["network"] == "restricted", policy
            proxy = policy["proxy"]
            assert proxy["domains"] == {
                **dict.fromkeys(expected, "allow"),
                "blocked.posit.co": "deny",
                "docs.posit.co": "deny",
                "localhost": "deny",
            }, proxy
            assert proxy["mode"] == "limited" and not proxy["enableSocks5"], proxy
            assert not proxy["allowUpstreamProxy"] and not proxy["allowLocalBinding"], (
                proxy
            )
            assert not any("ceiling" in key for key in policy), policy
            transcript.append(
                {
                    "ordinary allow": grants,
                    "ceiling allow": ceiling_allow,
                    "effective proxy": proxy,
                }
            )
        return transcript


def test_unrepresentable_selective_direct_route_never_starts_the_command(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        result = launch(
            binary,
            root,
            "enabled",
            {"domains": {"allow_only": ["mirror.example"]}},
            dict(os.environ),
        )
        assert result.returncode == 1 and result.stdout == "", result
        assert "managed proxy" in result.stderr, result
        return [{"exit": result.returncode, "stderr": result.stderr}]


def test_rejects_invalid_network_ceiling_before_launch(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        file_source = ["--sandbox-permission-ceiling", "ceiling.yaml"]
        env_source = ["--sandbox-permission-ceiling-env", "TEST_CEILING"]
        for name, source, payload in (
            ("unknown field", file_source, '{"network":{"extra":true}}'),
            (
                "filesystem members",
                file_source,
                '{"filesystem":{"deny":["private-value"]},"network":{"domains":{"allow_only":[]}}}',
            ),
            ("empty filesystem mapping", env_source, '{"filesystem":{}}'),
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
            if name == "private domain pattern":
                assert "network.domains.deny[1]" in result.stderr, result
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
