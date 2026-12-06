"""An offline ceiling closes an otherwise valid ordinary proxy."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.records import Transcript
from support.requirements import SANDBOX, requires
from support.suites import run_this_suite


@requires(SANDBOX)
def test_offline_ceiling_preserves_ordinary_proxy_validation(
    binary: Path,
) -> Transcript:
    ordinary = {"allow": ["api?.example.com"], "deny": ["127.*"]}
    records = []
    with TemporaryDirectory() as directory:
        root = Path(directory)
        environment = os.environ | {"MCP_CONSOLE_HOME": str(root / "home")}
        environment.pop("CODEX_NETWORK_PROXY_ACTIVE", None)
        for name, rules, domains, outcome in (
            ("empty mapping retains proxy", ordinary, {}, "proxy"),
            ("empty allowlist closes proxy", ordinary, {"allow_only": []}, "offline"),
            (
                "explicit null is invalid",
                ordinary,
                {"allow_only": None},
                "invalid fields or types",
            ),
            (
                "repeated wildcard is invalid",
                {"deny": ["lab**.example"]},
                {"allow_only": []},
                "cannot validate the configured proxy domain rules",
            ),
            (
                "global deny is invalid",
                {"deny": ["**.*"]},
                {"allow_only": []},
                "cannot validate the configured proxy domain rules",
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
                    "sandbox.network=" + json.dumps({"proxy": {"domains": rules}}),
                    "--",
                    sys.executable,
                    "-c",
                    "import os; print('proxy' if os.environ.get('CODEX_NETWORK_PROXY_ACTIVE') else 'offline')",
                ],
                cwd=root,
                env=environment
                | {"TEST_CEILING": json.dumps({"network": {"domains": domains}})},
                capture_output=True,
                text=True,
                timeout=20,
            )
            if outcome in ("proxy", "offline"):
                assert (result.returncode, result.stdout, result.stderr) == (
                    0,
                    outcome + "\n",
                    "",
                ), (name, result)
            else:
                assert (
                    result.returncode == 1
                    and not result.stdout
                    and outcome in result.stderr
                ), (name, result)
            records.append(
                {
                    "case": name,
                    "exit": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }
            )
    return records


if __name__ == "__main__":
    run_this_suite(__file__)
