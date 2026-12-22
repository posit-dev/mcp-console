#!/usr/bin/env -S uv run --script

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from support.assertions import last_result_text
from support.client import McpClient
from support.execution import DIRECT, SANDBOXED, Execution, executions
from support.normalization import code
from support.records import TranscriptWithCompanions
from support.requirements import SQL
from support.resolvers import environment_without_r_preparation
from support.suites import run_this_suite


@executions(DIRECT, SANDBOXED)
def test_runs_without_a_resolver_bootstrap(
    binary: Path, execution: Execution
) -> TranscriptWithCompanions:
    with tempfile.TemporaryDirectory() as temporary:
        workspace = Path(temporary)
        environment = environment_without_r_preparation(workspace)
        if os.name == "nt":
            # Bare R can otherwise select a Python executable on PATH on Windows.
            environment["PATH"] = os.pathsep.join(
                entry
                for entry in environment["PATH"].split(os.pathsep)
                if not (Path(entry) / "python.exe").exists()
            )

        client = McpClient(
            binary,
            execution.serve(),
            environment,
            current_directory=workspace,
        )
        client.initialize_and_list_tools()
        send = client.transcript[-1]["result"]["tools"][0]
        properties = send["inputSchema"]["properties"]
        expected_languages = {"r", "python"}
        if SQL.available:
            expected_languages.add("sql")
        assert expected_languages <= properties.keys(), properties
        assert properties["requirements"]["properties"]["action"]["enum"] == [
            "get",
            "add",
            "set",
            "reset",
        ], properties

        client.expect("[done]", r="retained <- 2L")
        client.expect(
            "Error: No Python interpreter was selected and reticulate is unavailable.\n",
            python='open("python-ran", "w").close()',
        )
        assert not (workspace / "python-ran").exists()
        client.expect("[1] 2\n", r="retained")

        # fmt: r
        r = code(r"""
            options(useFancyQuotes = FALSE)
            conditionMessage(tryCatch(
              library(mcpConsoleDefinitelyMissingPackage),
              error = identity
            ))
            """)
        client.send(r=r)
        missing = last_result_text(client)
        assert "there is no package called" in missing, missing

        result = client.send(requirements={"r": ["praise"]})
        assert result == {
            "content": [
                {
                    "type": "text",
                    "text": (
                        "dynamic environment resolution is unavailable; install `ir` "
                        "or `uv` and restart MCP Console"
                    ),
                }
            ],
            "isError": True,
        }, result
        transcript = client.finish()
        session = next((workspace / ".agents/console" / "sessions").iterdir())
        events = [
            json.loads(line)
            for line in (session / "capture" / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert events[0]["event"] == "recording_started", events[0]
        discovered = next(
            event for event in events if event["event"] == "environment_discovered"
        )
        assert discovered["dynamic_resolution"] is False, discovered

        quarto = (session / "sessions/session-001/session.qmd").read_text(
            encoding="utf-8"
        )
        assert "tidyverse" not in quarto, quarto
        assert "numpy" not in quarto, quarto
        assert "praise" not in quarto, quarto
        quarto = quarto.replace(str(workspace.resolve()), "<workspace>").replace(
            str(workspace), "<workspace>"
        )
        return TranscriptWithCompanions(
            transcript=transcript,
            companions={
                "events.yaml": [
                    {
                        "recording_started": {
                            "dynamic_resolution": discovered["dynamic_resolution"]
                        }
                    }
                ],
                "qmd": quarto,
            },
        )


if __name__ == "__main__":
    run_this_suite(__file__)
