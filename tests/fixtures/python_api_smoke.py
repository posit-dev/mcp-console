"""Exercise the installed wheel and its optional SDK dependencies."""

import asyncio
import json
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import mcp_console
from agents import Agent
from agents.tool_context import ToolContext
from chatlas import ChatOpenAI
from openai_codex.generated.v2_all import ThreadStartParams

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from support.bundles import bundle_path, split_bundle_notice

assert Path(mcp_console.__file__).is_relative_to(sys.prefix), mcp_console.__file__

options = {
    "args": ["serve", "--worker", str(Path(__file__).with_name("zod"))],
    # Run the fixture with the harness interpreter, independently of the client.
    "server_parameters": {"env": {"MCP_CONSOLE_TEST_PYTHON": sys.argv[1]}},
}
arguments = json.dumps({"r": "echo installed wheel"})
context = ToolContext(
    context=None, tool_name="send", tool_call_id="call_1", tool_arguments=arguments
)
expected = "zod: installed wheel\n"


def first_bundle(result: mcp_console.ConsoleResult) -> Path:
    notice, preview = result.content
    assert notice.meta == {"mcp-console/session-bundle": True}, notice
    assert preview.text == expected, preview
    assert split_bundle_notice(result.text) == (notice.text, expected), result
    return bundle_path(notice.text)


def sync_main() -> Path:
    with mcp_console.MCPConsole(**options) as console:
        bundle = first_bundle(console.send(r="echo installed wheel"))
        tools = mcp_console.openai.agents_tools(console)
        tool = next(tool for tool in tools if tool.name == "send")
        assert asyncio.run(tool.on_invoke_tool(context, arguments)) == expected
        anthropic_tool = next(
            tool
            for tool in mcp_console.anthropic.callable_tools(console)
            if tool.to_dict()["name"] == "send"
        )
        assert anthropic_tool.call({"r": "echo installed wheel"}) == expected
        responses_tool = next(
            tool
            for tool in mcp_console.openai.responses_tools(console)
            if tool.definition["name"] == "send"
        )
        assert responses_tool.call(arguments) == expected
        chat = ChatOpenAI(model="unused", api_key="unused")
        chat.set_tools([*chat.get_tools(), *mcp_console.chatlas.tools(console)])
        chat_tool = next(tool for tool in chat.get_tools() if tool.name == "send")
        assert chat_tool.func(r="echo installed wheel").value == expected
    return bundle


async def main() -> Path:
    async with mcp_console.AsyncMCPConsole(**options) as console:
        bundle = first_bundle(await console.send(r="echo installed wheel"))
        tools = mcp_console.openai.agents_tools(console)
        tool = next(tool for tool in tools if tool.name == "send")
        assert await tool.on_invoke_tool(context, arguments) == expected
        anthropic_tool = next(
            tool
            for tool in mcp_console.anthropic.callable_tools(console)
            if tool.to_dict()["name"] == "send"
        )
        assert await anthropic_tool.call({"r": "echo installed wheel"}) == expected
        responses_tool = next(
            tool
            for tool in mcp_console.openai.responses_tools(console)
            if tool.definition["name"] == "send"
        )
        assert await responses_tool.call(arguments) == expected
        chat = ChatOpenAI(model="unused", api_key="unused")
        chat.set_tools([*chat.get_tools(), *mcp_console.chatlas.tools(console)])
        chat_tool = next(tool for tool in chat.get_tools() if tool.name == "send")
        assert (await chat_tool.func(r="echo installed wheel")).value == expected
        assert Agent(name="test", tools=tools).tools == tools
    server = mcp_console.openai.agents_server()
    assert Agent(name="test", mcp_servers=[server]).mcp_servers == [server]
    ThreadStartParams(config={"mcp_servers": {"console": mcp_console.codex.server()}})
    return bundle


with tempfile.TemporaryDirectory(prefix="mcp-console-sdk-smoke-") as directory:
    options["server_parameters"]["cwd"] = directory
    options["server_parameters"]["env"]["MCP_CONSOLE_HOME"] = str(
        Path(directory) / "console"
    )
    bundles = [sync_main(), asyncio.run(main())]
    journals = list(
        (Path(directory) / "console/sessions").glob("*/capture/events.jsonl")
    )
    assert len(journals) == 2, journals
    assert {path.parents[1] / "capture/events.jsonl" for path in bundles} == set(
        journals
    )
    for bundle in bundles:
        assert "echo installed wheel" in (bundle / "session.qmd").read_text()
        assert expected in (bundle / "session.md").read_text()
print(sys.version)
for package in (
    "mcp-console",
    "mcp",
    "anthropic",
    "chatlas",
    "openai",
    "openai-agents",
    "openai-codex",
):
    print(f"{package}=={version(package)}")
