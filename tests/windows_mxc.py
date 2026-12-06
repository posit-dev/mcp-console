"""Windows sandbox contracts, with native execution selected by the MXC probe."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from support.ceiling_diagnostics import unresolvable_ceiling_paths
from support.normalization import code
from support.installation import installed_console, native_console
from support.windows_firewall import application_rules
from support.windows_faults import mcp_startup_failure
from support.sandbox_configuration import NATIVE_PROXY, host_tcp_ports
from support.windows_mxc import mxc_requirement, requires_mxc
from windows_sandbox import BINARY, workspace


@unittest.skipUnless(os.name == "nt", "native Windows MXC")
class WindowsMxc(unittest.TestCase):
    def test_ceiling_file_selector_requires_an_unambiguous_path(self):
        with workspace() as root:
            # Reaching document validation identifies the file without starting a worker.
            document = root / "ceiling [test].json"
            document.write_text("{", encoding="utf-8")
            rooted = str(document)[len(root.drive) :]
            for selector, ambiguous in (
                ("C:" + document.name, True),
                (rooted, True),
                (rooted.replace("\\", "/"), True),
                (document.name, False),
                (str(document), False),
            ):
                with self.subTest(selector=selector):
                    result = subprocess.run(
                        [
                            BINARY,
                            "serve",
                            "--no-config",
                            "--sandbox-permission-ceiling",
                            selector,
                        ],
                        input="",
                        cwd=root,
                        env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        (result.returncode, result.stdout), (1, ""), result
                    )
                    self.assertEqual(
                        result.stderr,
                        f"cannot resolve sandbox permission ceiling file '{selector}': "
                        "drive-relative and root-relative paths are not supported\n"
                        if ambiguous
                        else f"sandbox permission ceiling file '{selector}': "
                        "expected one YAML or JSON mapping\n",
                    )

    @unittest.skipUnless(sysconfig.get_platform() == "win-amd64", "requires x64 Python")
    def test_x64_fault_fixture_skips_a_non_x64_companion(self):
        from support.windows_faults import run_with_unavailable_mxc

        # A 32-bit stand-in exercises the mismatch on ordinary x64 Windows CI.
        windows = Path(os.environ["SystemRoot"])
        cmd32 = windows / "SysWOW64/cmd.exe"
        if not cmd32.is_file():
            self.skipTest("requires the 32-bit Windows command processor")
        with workspace() as root:
            shutil.copy2(cmd32, root / "mcp-console-sandbox.exe")
            with self.assertRaisesRegex(
                unittest.SkipTest, "requires an x64 sandbox companion"
            ):
                run_with_unavailable_mxc(
                    [
                        windows / "System32/cmd.exe",
                        "/d",
                        "/c",
                        r".\mcp-console-sandbox.exe /d /c exit 0",
                    ],
                    inject_unavailable=True,
                    cwd=root,
                    env=os.environ,
                )

    def test_startup_failures_withhold_code_at_every_public_entry_point(self):
        from support.windows_faults import run_with_unavailable_mxc

        native_available = mxc_requirement(BINARY).available

        with workspace() as root:
            environment = os.environ | {
                "MCP_CONSOLE_HOME": str(root / "home"),
                "POLICY": json.dumps({"extends": ":read-only"}),
            }
            for route, arguments in (
                (
                    "session",
                    [
                        "serve",
                        "--no-config",
                        "-c",
                        "languages=[python]",
                        "-c",
                        "python=" + json.dumps(sys.executable),
                    ],
                ),
                (
                    "sandbox",
                    [
                        "sandbox",
                        "--no-config",
                        "--",
                        sys.executable,
                        "-c",
                        "print('USER CODE RAN')",
                    ],
                ),
                (
                    "complete",
                    [
                        "sandbox",
                        "--runner-config-env",
                        "POLICY",
                        "--",
                        sys.executable,
                        "-c",
                        "print('USER CODE RAN')",
                    ],
                ),
            ):
                with self.subTest(route=route):
                    result = run_with_unavailable_mxc(
                        [str(BINARY), *arguments],
                        # Without native MXC, exercise the real startup
                        # rejection. Capable hosts inject that failure.
                        inject_unavailable=native_available,
                        cwd=root,
                        env=environment,
                        interaction=mcp_startup_failure if route == "session" else None,
                    )
                    output = (result.stdout + result.stderr).decode(errors="replace")
                    self.assertIn("WINDOWS.html#native-sandbox", output)
                    self.assertNotIn("USER CODE RAN", output)
                    if route != "session":
                        self.assertEqual(result.returncode, 1, output)
                        self.assertEqual(result.stdout, b"", output)

    def test_ceiling_rejects_drive_relative_and_root_relative_paths(self):
        with workspace() as root:
            for field in ("deny", "deny_write"):
                for path in (
                    "C:private-note",
                    r"\private-note",
                    "/private-note",
                ):
                    with self.subTest(field=field, path=path):
                        (root / "ceiling.json").write_text(
                            json.dumps({"filesystem": {field: ["./other", path]}}),
                            encoding="utf-8",
                        )
                        result = subprocess.run(
                            [
                                BINARY,
                                "sandbox",
                                "--no-config",
                                "--sandbox-permission-ceiling",
                                "ceiling.json",
                                "--",
                                sys.executable,
                                "-I",
                                "-c",
                                "print('workload started')",
                            ],
                            cwd=root,
                            env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        self.assertEqual(result.returncode, 1, result)
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(
                            result.stderr,
                            f"sandbox permission ceiling filesystem.{field}[1]: "
                            "drive-relative and root-relative paths are not supported\n",
                        )

    @requires_mxc(BINARY)
    def test_preparation_redacts_unresolvable_ceiling_paths(self):
        unresolvable_ceiling_paths(BINARY)

    @requires_mxc(BINARY)
    def test_filesystem_ceiling_applies_to_existing_targets(self):
        # fmt: python
        program = code("""
            import os
            import sys
            from pathlib import Path

            first = sys.argv[1] == "first"
            assert os.environ.get("TEST_CEILING") == (None if first else "ordinary value")
            Path("public.txt").write_text(sys.argv[1])
            target = Path("work/note.txt")
            if first:
                target.write_text("created")
            else:
                assert target.read_text() == "created"
                try:
                    target.write_text("changed")
                except PermissionError:
                    pass
                else:
                    raise AssertionError(target)
            print(sys.argv[1])
            """)
        with workspace() as root:
            (root / "work").mkdir()
            (root / "public.txt").touch()
            document = json.dumps({"filesystem": {"deny_write": ["work/note.txt"]}})
            (root / "ceiling.json").write_text(document, encoding="utf-8")
            for phase, source, writable in (
                ("first", ["--sandbox-permission-ceiling-env", "Test_Ceiling"], "work"),
                (
                    "second",
                    ["--sandbox-permission-ceiling", "ceiling.json"],
                    "work/note.txt",
                ),
            ):
                result = subprocess.run(
                    [
                        BINARY,
                        "sandbox",
                        "--no-config",
                        *source,
                        "-c",
                        "sandbox.profile=read_only",
                        "-c",
                        'environment={test_ceiling: "ordinary value"}',
                        "--writable-root",
                        "public.txt",
                        "--writable-root",
                        writable,
                        "--",
                        sys.executable,
                        "-I",
                        "-c",
                        program,
                        phase,
                    ],
                    cwd=root,
                    env=os.environ
                    | {
                        "MCP_CONSOLE_HOME": str(root / "home"),
                        "TEST_CEILING": document,
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), phase)
                self.assertEqual((root / "public.txt").read_text(), phase)
                self.assertEqual((root / "work/note.txt").read_text(), "created")

    @requires_mxc(BINARY)
    def test_filesystem_ceiling_preserves_ordinary_and_ceiling_denies(self):
        # fmt: python
        program = code("""
            from pathlib import Path

            for name in ("ordinary.txt", "private.txt"):
                try:
                    Path(name).read_text()
                except (PermissionError, FileNotFoundError):
                    pass
                else:
                    raise AssertionError(name)
            print("denied")
            """)
        with workspace() as root:
            for name in ("ordinary.txt", "private.txt"):
                (root / name).touch()
            (root / "ceiling.json").write_text(
                '{"filesystem":{"deny":["private.txt"]}}', encoding="utf-8"
            )
            deny_paths = mxc_requirement(BINARY, deny_paths=True)
            result = subprocess.run(
                [
                    BINARY,
                    "sandbox",
                    "--no-config",
                    "--sandbox-permission-ceiling",
                    "ceiling.json",
                    "-c",
                    "sandbox.profile=read_only",
                    "-c",
                    "sandbox.filesystem.deny=[ordinary.txt]",
                    "--",
                    sys.executable,
                    "-I",
                    "-c",
                    program,
                ],
                cwd=root,
                env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                capture_output=True,
                text=True,
                timeout=30,
            )
            expected = (
                (0, "denied\n", "")
                if deny_paths.available
                else (1, "", deny_paths.reason + "\n")
            )
            self.assertEqual(
                (result.returncode, result.stdout, result.stderr), expected
            )

    @requires_mxc(BINARY)
    def test_resolver_ceiling_preserves_reads_from_an_explicit_drive(self):
        from support.client import McpClient
        from support.python import isolated_python

        with workspace() as root:
            python, site = isolated_python(root)
            reference = root / "reference"
            reference.write_text("resolver reference")
            output = root / "output"
            output.mkdir()
            # The selected environment's startup hook runs during real Python
            # inspection. Only the resolver receives this output directory.
            # fmt: python
            probe = code("""
                import os
                from pathlib import Path

                if directory := os.environ.get("CEILING_INSPECTION_OUTPUT"):
                    output = Path(directory)
                    reference = output.parent / "reference"
                    content = reference.read_text()
                    try:
                        reference.open("r+").close()
                    except PermissionError:
                        (output / "result").write_text(content)
                """)
            (site / "sitecustomize.py").write_text(probe, encoding="utf-8")
            (root / "ceiling.json").write_text(
                '{"filesystem":{"deny_write":["reference"]}}', encoding="utf-8"
            )
            filesystem = {
                "read_only": [root.anchor],
                "read_write": [str(reference), str(output)],
            }
            environment = os.environ | {
                "MCP_CONSOLE_HOME": str(root / "home"),
                "PATH": str(Path(os.environ["SystemRoot"]) / "System32"),
            }
            environment.pop("R_HOME", None)
            with McpClient(
                BINARY,
                (
                    "serve",
                    "--no-config",
                    "--sandbox-permission-ceiling",
                    "ceiling.json",
                    "-c",
                    "languages=[python]",
                    "-c",
                    "r=null",
                    "-c",
                    "python=" + json.dumps(str(python)),
                    "-c",
                    "cache.directory=cache",
                    "-c",
                    "resolver.sandbox.filesystem=" + json.dumps(filesystem),
                    "-c",
                    "resolver.environment="
                    + json.dumps({"CEILING_INSPECTION_OUTPUT": str(output)}),
                ),
                environment,
                root,
                recording_receipts=False,
            ) as client:
                client.initialize_and_list_tools()
                client.expect("ready\n", python="print('ready')")
                client.finish()
            self.assertEqual((output / "result").read_text(), "resolver reference")

    @requires_mxc(BINARY)
    def test_filesystem_ceiling_preserves_output_below_an_unlistable_directory(self):
        from windows_sandbox import without_backup_privileges

        with workspace() as root, without_backup_privileges():
            output = root / "output"
            output.mkdir()
            receipt = output / "receipt"
            receipt.touch()
            (root / "reference").write_text("reference")
            (root / "ceiling.json").write_text(
                '{"filesystem":{"deny_write":["reference"]}}', encoding="utf-8"
            )
            # Deny listing just the parent. The receipt keeps its inherited ACL.
            subprocess.run(
                ["icacls", output, "/deny", "*S-1-1-0:(RD)"],
                capture_output=True,
                check=True,
            )
            try:
                with self.assertRaises(PermissionError):
                    list(output.iterdir())
                for ceiling in ([], ["--sandbox-permission-ceiling", "ceiling.json"]):
                    receipt.write_text("pending")
                    result = subprocess.run(
                        [
                            BINARY,
                            "sandbox",
                            "--no-config",
                            *ceiling,
                            "-c",
                            "sandbox.profile=read_only",
                            "--writable-root",
                            receipt,
                            "--",
                            sys.executable,
                            "-I",
                            "-c",
                            "with open('output/receipt', 'w') as file: file.write('written')",
                        ],
                        cwd=root,
                        env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(receipt.read_text(), "written")
            finally:
                subprocess.run(
                    ["icacls", output, "/remove:d", "*S-1-1-0"],
                    capture_output=True,
                    check=True,
                )

    def test_owned_environment_case_variants_reach_native_startup(self):
        from support.windows_faults import run_with_unavailable_mxc

        with workspace() as root:
            result = run_with_unavailable_mxc(
                [
                    str(BINARY),
                    "serve",
                    "--no-config",
                    "--worker",
                    sys.executable,
                    "-c",
                    "languages=[python]",
                    "-c",
                    "inherit_environment=false",
                    "-c",
                    "resolver.inherit_environment=true",
                    "-c",
                    'environment={mcp_console_managed_tempdir: "0"}',
                ],
                # Unsupported hosts already exercise the real native failure.
                inject_unavailable=mxc_requirement(BINARY).available,
                cwd=root,
                env=os.environ | {"MCP_CONSOLE_HOME": str(root / "home")},
                interaction=mcp_startup_failure,
            )
            output = (result.stdout + result.stderr).decode(errors="replace")
            self.assertIn(b"WINDOWS.html#native-sandbox", result.stderr)
            self.assertNotIn("USER CODE RAN", output)

    @requires_mxc(BINARY)
    def test_empty_allowlist_closes_network(self):
        self.assert_network_ceilings(
            ("enabled", {}, "connected"),
            ("restricted", {}, "blocked"),
            ("enabled", {"domains": {"allow_only": []}}, "blocked"),
            ("{proxy: {}}", {"domains": {"allow_only": []}}, "blocked"),
            (
                "{proxy: {allow_upstream_proxy: true}}",
                {"domains": {"allow_only": []}},
                "domain rules cannot be enforced with an upstream proxy",
            ),
            (
                '{proxy: {domains: {deny: ["*"]}}}',
                {"domains": {"allow_only": []}},
                "cannot validate the configured proxy domain rules before closing the network",
            ),
        )

    def assert_network_ceilings(self, *cases: tuple[str, dict, str]) -> None:
        # fmt: python
        program = code("""
            import os
            import socket
            import sys

            assert os.environ.get("CODEX_NETWORK_PROXY_ACTIVE") != "1"
            try:
                with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3):
                    print("connected")
            except OSError:
                print("blocked")
            """)
        with workspace() as root, host_tcp_ports() as ports:
            environment = os.environ | {"MCP_CONSOLE_HOME": str(root / "home")}
            environment.pop("CODEX_NETWORK_PROXY_ACTIVE", None)
            for network, ceiling, outcome in cases:
                with self.subTest(network=network, ceiling=ceiling):
                    (root / "ceiling.json").write_text(
                        json.dumps({"network": ceiling}), encoding="utf-8"
                    )
                    result = subprocess.run(
                        [
                            BINARY,
                            "sandbox",
                            "--no-config",
                            "--sandbox-permission-ceiling",
                            "ceiling.json",
                            "-c",
                            f"sandbox.network={network}",
                            "--",
                            sys.executable,
                            "-I",
                            "-c",
                            program,
                            str(ports[0]),
                        ],
                        cwd=root,
                        env=environment,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if outcome in ("connected", "blocked"):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), outcome)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(outcome, result.stderr)

    @requires_mxc(BINARY)
    def test_proxy_launch(self):
        binary = installed_console(native_console(BINARY))
        companions = list(binary.parent.parent.rglob("mcp-console-sandbox.exe"))
        self.assertEqual(application_rules(companions), {})
        self.addCleanup(lambda: self.assertEqual(application_rules(companions), {}))
        requests = []
        # fmt: python
        program = code("""
            import http.client
            import os
            from pathlib import Path
            import socket
            import struct
            import sys
            from urllib.parse import urlsplit

            port = int(sys.argv[1])
            assert os.environ["CODEX_NETWORK_PROXY_ACTIVE"] == "1"
            assert os.environ["CODEX_NETWORK_ALLOW_LOCAL_BINDING"] == "1"
            assert "MCP_CONSOLE_SANDBOX_CONFIG" not in os.environ
            proxy = urlsplit(os.environ["HTTP_PROXY"])
            for host, allowed in (("127.0.0.1", True), ("localhost", False)):
                connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=10)
                connection.request("GET", f"http://{host}:{port}/http")
                response = connection.getresponse()
                assert response.status == (200 if allowed else 403), response.status
                body = response.read()
                if allowed:
                    assert body == b"MXC_ORIGIN", body
                connection.close()

                connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=10)
                connection.set_tunnel(host, port)
                try:
                    connection.request("GET", "/connect")
                    response = connection.getresponse()
                    assert allowed and response.status == 200
                    assert response.read() == b"MXC_ORIGIN"
                except OSError as error:
                    assert not allowed and "403" in str(error), error
                finally:
                    connection.close()

            socks = urlsplit(os.environ["ALL_PROXY"])
            for host, allowed in (("127.0.0.1", True), ("localhost", False)):
                with socket.create_connection(
                    (socks.hostname, socks.port), timeout=10
                ) as connection:
                    with connection.makefile("rb") as response:
                        connection.sendall(b"\\x05\\x01\\x00")
                        assert response.read(2) == b"\\x05\\x00"
                        # Numeric destinations must not depend on DNS resolution.
                        if host == "127.0.0.1":
                            address = b"\\x01" + socket.inet_aton(host)
                        else:
                            hostname = host.encode()
                            address = b"\\x03" + bytes([len(hostname)]) + hostname
                        connection.sendall(b"\\x05\\x01\\x00" + address + struct.pack("!H", port))
                        reply = response.read(4)
                        assert len(reply) == 4 and reply[0] == 5, reply
                        assert (reply[1] == 0) is allowed, (host, allowed, reply)
                        if allowed:
                            size = {1: 4, 4: 16}.get(reply[3])
                            if size is None:
                                assert reply[3] == 3
                                size = response.read(1)[0]
                            assert len(response.read(size + 2)) == size + 2
                            connection.sendall(
                                b"GET /socks HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\nConnection: close\\r\\n\\r\\n"
                            )
                            reply = response.read()
                            assert reply.startswith(b"HTTP/1.0 200") and reply.endswith(
                                b"MXC_ORIGIN"
                            ), reply
            (Path(os.environ["TMP"]) / "probe.txt").write_text("private write")
            # Exercise hostname resolution without depending on a public origin.
            # .invalid is reserved; an allowed name must fail as DNS, not policy.
            connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=10)
            connection.request("GET", "http://permitted.invalid/")
            response = connection.getresponse()
            assert response.status >= 500, response.status
            response.read()
            connection.close()
            print("MXC proxy allowed and denied HTTP, CONNECT, and SOCKS")
            """)

        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "10")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"MXC_ORIGIN")

            def log_message(self, *_):
                pass

        with (
            workspace() as root,
            ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin,
        ):
            thread = Thread(target=origin.serve_forever)
            thread.start()
            try:
                result = subprocess.run(
                    [
                        str(binary),
                        "sandbox",
                        "--no-config",
                        "-c",
                        "sandbox.network={proxy: {domains: {allow: [127.0.0.1,permitted.invalid], deny: [localhost]}}}",
                        "--",
                        sys.executable,
                        "-c",
                        program,
                        str(origin.server_port),
                    ],
                    cwd=root,
                    env=dict(os.environ, MCP_CONSOLE_HOME=str(root / "home")),
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.strip(),
                    "MXC proxy allowed and denied HTTP, CONNECT, and SOCKS",
                )
                self.assertEqual(requests, ["/http", "/connect", "/socks"])
            finally:
                origin.shutdown()
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

    def test_complete_policy_cannot_disable_mxc(self):
        with workspace() as root:
            for policy, expected in (
                (
                    {"filesystem": {"kind": "external-sandbox"}, "network": "enabled"},
                    "requires MXC",
                ),
                (
                    {"extends": ":read-only", "proxy": NATIVE_PROXY},
                    "allow_local_binding=false",
                ),
            ):
                result = subprocess.run(
                    [
                        BINARY,
                        "sandbox",
                        "--runner-config-env",
                        "POLICY",
                        "--",
                        sys.executable,
                        "-c",
                        "print('USER CODE RAN')",
                    ],
                    env=os.environ
                    | {
                        "POLICY": json.dumps(policy),
                        "MCP_CONSOLE_HOME": str(root / "home"),
                    },
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout, "", result)
                self.assertIn(expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
