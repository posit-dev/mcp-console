"""Only explicit ordinary permission requests produce ceiling conflict warnings."""

import json
import os
import subprocess
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.client import McpClient
from support.records import McpTranscript, TranscriptWithCompanions
from support.sandbox_configuration import ceiling_warning
from support.suites import run_this_suite


def test_reports_conflicts_in_resolved_configuration(
    binary: Path,
) -> TranscriptWithCompanions:
    ceiling = {
        "filesystem": {
            "deny": ["private", "reference/future/hidden"],
            "deny_write": ["archive"],
        },
        "network": {
            "domains": {
                "allow_only": ["*.example.org"],
                "deny": ["hidden.example.org"],
            },
            "deny_local_binding": True,
        },
    }
    cases = [
        ("defaults", {}, [], []),
        (
            "explicit grants",
            {
                "sandbox": {
                    "filesystem": {
                        "read_only": ["archive", "private/data"],
                        "read_write": ["archive", "public"],
                    },
                    "network": {
                        "proxy": {"domains": {"allow": ["hidden.example.org"]}},
                        "allow_local_binding": True,
                    },
                },
                "resolver": {"sandbox": {"network": "enabled"}},
            },
            [],
            [
                "sandbox.filesystem.read_only[1]",
                "sandbox.filesystem.read_write[0]",
                "sandbox.network.proxy.domains.allow",
                "sandbox.network.allow_local_binding",
                "resolver.sandbox.network",
            ],
        ),
        (
            "compatible grants",
            {
                "sandbox": {
                    "filesystem": {"read_only": ["archive"], "read_write": ["public"]},
                    "network": {
                        "proxy": {
                            "domains": {
                                "allow": ["*.example.org"],
                                "deny": ["hidden.example.org"],
                            }
                        }
                    },
                },
            },
            [],
            [],
        ),
        (
            "replaced grants",
            {
                "sandbox": {
                    "filesystem": {"read_write": ["archive"]},
                    "network": "enabled",
                }
            },
            [
                "-c",
                "sandbox.filesystem.read_write=[public]",
                "-c",
                "sandbox.network=restricted",
            ],
            [],
        ),
        ("CLI grant", {}, ["--writable-root", "archive"], ["--writable-root[0]"]),
        (
            "partial grant",
            {"sandbox": {"filesystem": {"read_write": ["."]}}},
            [],
            ["sandbox.filesystem.read_write[0]"],
        ),
        (
            "ordinary exclusions",
            {
                "sandbox": {
                    "filesystem": {
                        "read_write": ["."],
                        "read_only": ["archive"],
                        "deny": ["private", "reference"],
                    }
                }
            },
            [],
            [],
        ),
        (
            "alias with missing paths",
            {
                "sandbox": {
                    "filesystem": {
                        "read_only": ["alias/future/hidden/data", "alias/future/public"]
                    }
                }
            },
            [],
            ["sandbox.filesystem.read_only[0]"],
        ),
    ]
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        (root / "reference").mkdir()
        (root / "archive").mkdir()
        cases.append(
            (
                "explicit temporary storage",
                {
                    "environment": {"TMPDIR": str(root / "archive")},
                    "sandbox": {"tempdir": "read_write"},
                    "resolver": {
                        "sandbox": {
                            "tempdir": {"managed": {"parent": str(root / "archive")}}
                        }
                    },
                },
                [],
                ["sandbox.tempdir", "resolver.sandbox.tempdir.managed.parent"],
            )
        )
        if os.name == "nt":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", "alias", "reference"],
                cwd=root,
                check=True,
                capture_output=True,
            )
        else:
            (root / "alias").symlink_to(root / "reference", target_is_directory=True)
        exchanges = {}
        for name, config, extra, fields in cases:
            (root / "ordinary.json").write_text(json.dumps(config), encoding="utf-8")
            with McpClient(
                binary,
                (
                    "serve",
                    "--worker",
                    "unused",
                    "--config-file",
                    "ordinary.json",
                    "--sandbox-permission-ceiling-env",
                    "PRIVATE_CEILING",
                    "-c",
                    "languages=[python]",
                    *extra,
                ),
                os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "PRIVATE_CEILING": json.dumps(ceiling),
                },
                root,
                recording_receipts=False,
            ) as client:
                # The warnings are available at initialization, before discovery or any send.
                client.request(
                    "initialize",
                    protocolVersion="2025-11-25",
                    capabilities={},
                    clientInfo={"name": "acceptance-test", "version": "1.0.0"},
                )
                transcript, stderr = client.finish_with_standard_error()
            worker_fields = [
                field for field in fields if not field.startswith("resolver.")
            ]
            resolver_fields = [
                field for field in fields if field.startswith("resolver.")
            ]
            assert stderr == ceiling_warning(*worker_fields) + ceiling_warning(
                *resolver_fields
            ), (name, stderr)
            for private in ("private", "archive", "example.org", "PRIVATE_CEILING"):
                assert private not in stderr, stderr
            if stderr:
                transcript.append({"stderr": stderr})
            exchanges[name] = transcript
        defaults = exchanges.pop("defaults")
        return TranscriptWithCompanions(
            defaults,
            {
                name.replace(" ", "-").lower() + ".yaml": McpTranscript(transcript)
                for name, transcript in exchanges.items()
                if transcript != defaults
            },
        )


def test_compares_effective_destination_patterns(
    binary: Path,
) -> TranscriptWithCompanions:
    field = "sandbox.network.proxy.domains.allow"
    many_hosts = [f"download-{index:04d}.packages.example" for index in range(600)]
    cases = [
        (
            "partially narrowed wildcard",
            ["api?.example"],
            [],
            ["api1.example"],
            [],
            True,
        ),
        (
            "wildcard union covers apex and descendants",
            ["**.example"],
            [],
            ["example", "*.example"],
            [],
            False,
        ),
        (
            "ordinary deny removes overlap",
            ["api?.example"],
            ["api1.example"],
            None,
            ["api1.example"],
            False,
        ),
        (
            "equivalent numeric scope",
            ["[FE80:0:0:0:0:0:0:1%25250]"],
            [],
            ["fe80::1%250"],
            [],
            False,
        ),
        ("different scope", ["fe80::1%25"], [], ["fe80::1%250"], [], True),
        (
            "bare address covers every scope",
            ["[fe80::1%25LabA]"],
            [],
            ["fe80:0:0:0:0:0:0:1"],
            [],
            False,
        ),
        (
            "scoped denial intersects a bare address",
            ["fe80::1"],
            [],
            None,
            ["fe80::1%LabA"],
            True,
        ),
        (
            "scope case is significant",
            ["fe80::1%LabA"],
            [],
            None,
            ["fe80::1%laba"],
            False,
        ),
        ("large comparison", many_hosts, [], ["*.mirror.example"], [], None),
        ("identical large lists", many_hosts, [], many_hosts, [], False),
    ]
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        for name, allow, deny, ceiling_allow, ceiling_deny, warns in cases:
            config = {
                "sandbox": {
                    "network": {"proxy": {"domains": {"allow": allow, "deny": deny}}}
                }
            }
            (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
            ceiling = {
                "network": {
                    "domains": {"allow_only": ceiling_allow, "deny": ceiling_deny}
                }
            }
            with McpClient(
                binary,
                (
                    "serve",
                    "--worker",
                    "unused",
                    "--config-file",
                    "config.json",
                    "--sandbox-permission-ceiling-env",
                    "PRIVATE_CEILING",
                    "-c",
                    "languages=[python]",
                ),
                os.environ
                | {
                    "MCP_CONSOLE_HOME": str(root / "home"),
                    "PRIVATE_CEILING": json.dumps(ceiling),
                },
                root,
                recording_receipts=False,
            ) as client:
                client.request(
                    "initialize",
                    protocolVersion="2025-11-25",
                    capabilities={},
                    clientInfo={"name": "acceptance-test", "version": "1.0.0"},
                )
                transcript, stderr = client.finish_with_standard_error()
            if warns is None:
                expected = (
                    f"Notice: Console could not fully compare {field} with the sandbox "
                    "permission ceiling. The ceiling still applies.\n"
                )
            else:
                expected = ceiling_warning(field) if warns else ""
            assert stderr == expected, (name, stderr)
            records.append({"configuration": name, "stderr": stderr})
    return TranscriptWithCompanions(transcript, {"comparisons.yaml": records})


if __name__ == "__main__":
    run_this_suite(__file__)
