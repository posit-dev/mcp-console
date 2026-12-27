"""Assertions shared by public MCP discovery cases."""

import re
from collections.abc import Iterator


def descriptions(value: dict) -> Iterator[str]:
    for key, item in value.items():
        if key == "description":
            yield item
        elif isinstance(item, dict):
            yield from descriptions(item)


def definition_title(languages: set[str]) -> str:
    """The static tool title; a single-language interface names its language."""
    names = {"r": "R", "python": "Python", "sql": "SQL"}
    if len(languages) == 1:
        return f"Run {names[next(iter(languages))]} code"
    return "Run code"


def without_descriptions(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: without_descriptions(item)
            for key, item in value.items()
            if key != "description"
        }
    if isinstance(value, list):
        return [without_descriptions(item) for item in value]
    return value


def assert_tool_guidance(
    tool: dict, languages: set[str], *, custom: bool, disabled: tuple[str, ...] = ()
) -> None:
    for description in descriptions(tool):
        names = set(
            re.findall(r"(?<![a-z])(?:r|python|sql)(?![a-z])", description, re.I)
        )
        assert {name.lower() for name in names} <= languages, description
    description = tool["description"]
    for instruction in (
        "ir run script.R",
        "#| packages:",
        "#| r-version:",
        "imports, data inputs",
        "without live Console objects",
    ):
        r_description = (
            tool["inputSchema"]["properties"].get("r", {}).get("description", "")
        )
        assert (instruction in r_description) == (not custom and "r" in languages)
    for instruction in (
        "Run one cell at a time per session; collect its result before more code",
        "Sessions can run concurrently",
        "An error can leave earlier changes in place",
        "Poll without code; do not resubmit",
        "Empty calls poll all sessions; supply `session` to select one",
        "use only trusted dependencies",
    ):
        assert instruction in description, description
    switching = (
        "Switch languages when useful"
        if custom
        else "Choose whichever language makes each step"
    )
    assert (switching in description) == (len(languages) > 1)
    assert ("reticulate within an R cell" in description) == (
        not custom and {"r", "python"} <= languages
    )
    properties = tool["inputSchema"]["properties"]
    assert "discards" in properties["control"]["description"]
    assert "not rolled back" in " ".join(
        properties["requirements"]["description"].split()
    )
    if custom:
        assert "does not supply built-in runtime packages" in description
        assert "Managed requirements need" in description
    elif "sql" in languages:
        assert "CSV, Parquet, JSON/JSONL file globs" in description
        assert "databases via extensions" in description
        assert "provider" not in description.lower()
        sql = properties["sql"]["description"]
        assert "read_json('data/*.json*')" in sql
        assert "as tables, including nested fields" in sql
        assert "selected driver supplies its own SQL" in sql
        assert "CLI dot commands are not supported" in sql
        assert ("With R-owned managed DuckDB" in sql) == ("r" in languages)
        if "r" in languages:
            assert "DBI" in sql
        else:
            assert "from an R cell" not in sql
        if "python" in languages:
            python = properties["python"]["description"]
            for instruction in (
                "_console.sql_connection(connection)",
                "register(name, frame)",
                "active native Python connection",
            ):
                assert instruction in python, python
            assert ("bridged DBI connection" in python) == ("r" not in disabled)
            assert "errors if" not in python
            if "r" in languages:
                assert "opaque R DBI handle" in python
                assert "r['DBI::dbGetQuery']" in python
            else:
                assert ("opaque bridged handle" in python) == ("r" not in disabled)
                assert "on Python-owned DuckDB" in python
                assert "`r.name`" not in python
                assert "R plot rules" not in python
        else:
            assert "register(name, frame)" not in sql
        assert {"r", "python", "duckdb"} - set(disabled) <= set(
            properties["requirements"]["properties"]
        )
        if disabled:
            assert "sql_last_result" not in sql
