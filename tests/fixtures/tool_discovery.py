"""Copied into a temporary runner suite to exercise canonical discovery updates."""

import json
from pathlib import Path

from support.execution import Execution, executions
from support.records import Transcript
from support.tool_snapshots import ToolDiscovery


def handshake(permissions: str) -> Transcript:
    tool = {
        "name": "send",
        "description": "Open.\n\n" + permissions,
        "inputSchema": {"properties": {}},
    }
    return [
        {
            "input": {"method": "initialize"},
            "result": {"instructions": "Open.", "capabilities": {}},
        },
        {"input": {"method": "tools/list"}, "result": {"tools": [tool]}},
    ]


@executions(Execution("direct"), Execution("sandbox"))
def test_initializes_and_lists_tools(
    binary: Path, execution: Execution
) -> ToolDiscovery:
    if execution.name == "direct":
        return ToolDiscovery({"direct": handshake("Direct.")})
    sandbox = handshake("Restricted.")
    sandbox[-1]["result"]["tools"][0]["inputSchema"].update(
        json.loads(Path(__file__).with_suffix(".json").read_text())
    )
    return ToolDiscovery(
        {"baseline": sandbox}, launches={"baseline": ("default", "baseline")}
    )
