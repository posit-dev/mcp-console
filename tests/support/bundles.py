"""Validate and normalize the public session-bundle discovery notice."""

import json
import re
from pathlib import Path
from typing import Any


PREFIX = "Planned session bundle on the Console host: "


def bundle_path(notice: str) -> Path:
    return Path(json.loads(notice.split("\n", 1)[0].removeprefix(PREFIX)))


def split_bundle_notice(text: str) -> tuple[str, str]:
    """Validate flattened SDK discovery text before comparing evaluation output."""
    if not text.startswith(PREFIX):
        return "", text
    lines = text.split("\n", 5)
    assert len(lines) == 6, text
    bundle = bundle_path(text)
    assert bundle.is_absolute() and bundle.parent.name == "sessions", text
    assert re.fullmatch(r"\d{8}T\d{6}\.\d{9}Z-\d{10}", bundle.parents[1].name), text
    assert lines[1].startswith("Source: ") and lines[2].startswith("Report: "), text
    assert re.fullmatch(r"session-\d{3,}", bundle.name), text
    assert (
        Path(json.loads(lines[1].removeprefix("Source: "))) == bundle / "session.qmd"
    ), text
    assert (
        Path(json.loads(lines[2].removeprefix("Report: "))) == bundle / "session.md"
    ), text
    assert lines[3].startswith("Session: "), text
    assert isinstance(json.loads(lines[3].removeprefix("Session: ")), str), text
    assert (
        lines[4]
        == "Files may still be in progress or unavailable if recording fails. These paths grant no filesystem access."
    ), text
    return "\n".join(lines[:5]) + "\n", lines[5]


def evaluation_output(text: str) -> str:
    return split_bundle_notice(text)[1]


def normalize_bundle_locations(value: Any) -> Any:
    """Keep discovery visible in SDK snapshots; normalize only its host location."""
    if isinstance(value, str):
        if value.startswith(PREFIX + '"<'):
            return value  # Already normalized by the recording-specific case.
        notice, remainder = split_bundle_notice(value)
        if notice:
            portable = f"<recording>/sessions/{bundle_path(notice).name}"
            return (
                f'{PREFIX}"{portable}"\nSource: "{portable}/session.qmd"\nReport: "{portable}/session.md"\n'
                + notice.split("\n", 3)[3]
                + remainder
            )
        return value
    if isinstance(value, list):
        return [normalize_bundle_locations(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize_bundle_locations(item) for key, item in value.items()}
    return value


def extract_bundle_notices(content: list[dict[str, Any]]) -> list[str]:
    """Validate the marked prefix before comparing the original result blocks."""
    notices = []
    for index, block in enumerate(content):
        if block.get("_meta", {}).get("mcp-console/session-bundle") is not True:
            continue
        assert index == len(notices), content
        assert block.keys() == {"type", "text", "_meta"} and block["type"] == "text", (
            block
        )
        assert block["_meta"] == {"mcp-console/session-bundle": True}, block
        notice, remainder = split_bundle_notice(block["text"])
        assert notice and remainder == "", block
        notices.append(notice)
    assert len(notices) == len(set(notices)), content
    del content[: len(notices)]
    return notices
