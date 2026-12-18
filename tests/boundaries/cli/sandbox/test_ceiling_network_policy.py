#!/usr/bin/env -S uv run --script

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.native import LOADER_VARIABLE, build_interposer
from support.records import Transcript
from support.requirements import LINUX_SANDBOX, NATIVE_FIXTURES, requires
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


if __name__ == "__main__":
    run_this_suite(__file__)
