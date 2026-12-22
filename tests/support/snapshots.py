import difflib
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from yaml12 import Yaml, format_yaml, parse_yaml

from support.records import (
    McpTranscript,
    Transcript,
    TranscriptWithCompanions,
    YamlStream,
)
from support.progress import normalize_elapsed
from support.tool_snapshots import ToolDiscovery, expand, parse_snapshot, variant

root = Path(__file__).resolve().parents[2]
snapshot_directory = root / "tests" / "snapshots"
initialization_suite = "client_server/server/test_tools"
initialization_case = "initializes_and_lists_tools"


def snapshot_path(suite_name: str, case_name: str) -> Path:
    return snapshot_directory / suite_name / f"{case_name}.yaml"


initialization_reference = (
    snapshot_path(initialization_suite, initialization_case)
    .relative_to(root)
    .as_posix()
)


def execution_snapshots(case):
    """Keep distinct direct/sandbox transcripts when their captured policy differs."""
    case.execution_snapshots = True
    return case


def platform_snapshots(*platforms: str, reason: str):
    """Reserve variants for the platform contract this case explicitly tests."""
    assert reason.strip(), "platform snapshots require a nonempty contract reason"

    def decorate(case):
        case.snapshot_platforms = platforms
        case.snapshot_platform_reason = reason
        return case

    return decorate


def identical(left: object, right: object) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            identical(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            identical(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    return left == right


def iter_strings(value: object) -> Iterator[str]:
    if isinstance(value, Yaml):
        yield from iter_strings(value.value)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from iter_strings(key)
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)
    elif isinstance(value, str):
        yield value


def format_transcript(value: YamlStream | dict) -> str:
    strings = tuple(iter_strings(value))
    prefix = "__MCP_CONSOLE_WHITESPACE_SCALAR_"
    while any(prefix in string for string in strings):
        prefix = f"_{prefix}"

    replacements: dict[str, str] = {}

    def protect(item: object) -> object:
        if isinstance(item, Yaml):
            return Yaml(protect(item.value), tag=item.tag)
        if isinstance(item, dict):
            return {protect(key): protect(mapped) for key, mapped in item.items()}
        if isinstance(item, list):
            return [protect(value) for value in item]
        if isinstance(item, str) and item:
            lines = item.splitlines()
            first_nonempty = next((line for line in lines if line), "")
            needs_quotes = (
                item.isspace()
                or first_nonempty.startswith((" ", "\t"))
                or any(line.isspace() for line in lines)
            )
        else:
            needs_quotes = False
        if needs_quotes:
            placeholder = f"{prefix}{len(replacements)}__"
            replacements[placeholder] = item
            return placeholder
        return item

    multi = isinstance(value, list)
    formatted = format_yaml(protect(value), multi=multi)
    for placeholder, original in replacements.items():
        assert formatted.count(placeholder) == 1, placeholder
        formatted = formatted.replace(placeholder, json.dumps(original))
    formatted = "\n".join(
        "" if line.isspace() else line for line in formatted.split("\n")
    )
    assert identical(value, parse_yaml(formatted, multi=multi)), (
        "formatted transcript did not round-trip"
    )
    return formatted if multi else formatted + "\n"


def snapshot_difference(
    snapshot: Path, expected: str, actual: str, case: str
) -> SystemExit:
    difference = "".join(
        difflib.unified_diff(
            expected.splitlines(keepends=True),
            actual.splitlines(keepends=True),
            fromfile=str(snapshot.relative_to(root)),
            tofile="actual",
        )
    )
    return SystemExit(f"{difference}{case} differs from its snapshot")


def read_snapshot(snapshot: Path, case: str) -> str:
    if not snapshot.exists():
        raise SystemExit(
            f"{snapshot.relative_to(root)} is missing; run scripts/test --update {case}"
        )
    return snapshot.read_text(encoding="utf-8")


def write_snapshot(snapshot: Path, text: str) -> None:
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text(text, encoding="utf-8")
    print(f"updated {snapshot.relative_to(root)}", flush=True)


def check_snapshot(
    snapshot: Path, actual: YamlStream, case: str, *, update: bool
) -> None:
    actual_text = format_transcript(actual)
    if update:
        write_snapshot(snapshot, actual_text)
        return
    expected = normalize_console_versions(
        parse_yaml(read_snapshot(snapshot, case), multi=True)
    )
    if not identical(actual, expected):
        raise snapshot_difference(
            snapshot, format_transcript(expected), actual_text, case
        )


def check_text_snapshot(
    snapshot: Path, actual: str, case: str, *, update: bool
) -> None:
    if update:
        write_snapshot(snapshot, actual)
        return
    expected = read_snapshot(snapshot, case)
    if actual != expected:
        raise snapshot_difference(snapshot, expected, actual, case)


def normalize_console_version(version: str) -> str:
    """Keep build identity out of snapshots after the owning case asserts it."""
    assert version == "<Console version>" or re.fullmatch(
        r"\d+\.\d+\.\d+(?:\+dev(?:\.g[0-9a-f]{12})?)?", version
    ), version
    return "<Console version>"


def normalize_console_versions(transcript: Transcript) -> Transcript:
    """Accept older snapshots without rewriting them for each version bump."""
    rendered = []
    for entry in transcript:
        if (
            isinstance(entry, dict)
            and isinstance(result := entry.get("result"), dict)
            and isinstance(info := result.get("serverInfo"), dict)
            and info.get("name") == "mcp-console"
        ):
            entry = {
                **entry,
                "result": {
                    **result,
                    "serverInfo": {
                        **info,
                        "version": normalize_console_version(info["version"]),
                    },
                },
            }
        if (
            isinstance(entry, dict)
            and isinstance(result := entry.get("result"), dict)
            and isinstance(meta := result.get("_meta"), dict)
            and isinstance(info := meta.get("io.modelcontextprotocol/serverInfo"), dict)
            and info.get("name") == "mcp-console"
        ):
            entry = {
                **entry,
                "result": {
                    **result,
                    "_meta": {
                        **meta,
                        "io.modelcontextprotocol/serverInfo": {
                            **info,
                            "version": normalize_console_version(info["version"]),
                        },
                    },
                },
            }
        rendered.append(entry)
    return rendered


def normalize_request_ids(transcript: Transcript) -> Transcript:
    # CLI transcripts also record raw input strings under the same key.
    cancelled_ids = {
        message["params"]["requestId"]
        for entry in transcript
        if isinstance(message := entry.get("input"), dict)
        and message.get("method") == "notifications/cancelled"
    }
    labels = {}
    for entry in transcript:
        if "id" in entry and entry["id"] in cancelled_ids:
            labels[entry["id"]] = f"<cancelled request {len(labels) + 1}>"
    rendered = []
    for entry in normalize_console_versions(transcript):
        entry = entry.copy()
        if isinstance(result := entry.get("result"), dict) and "content" in result:
            entry["result"] = {
                **result,
                "content": [
                    {**part, "text": normalize_elapsed(part["text"])}
                    if part["type"] == "text" and isinstance(part["text"], str)
                    else part
                    for part in result["content"]
                ],
            }
        if entry.keys() & {"input", "send"}:
            request_id = entry.pop("id", None)
            if request_id in labels:
                entry["id"] = labels[request_id]
        message = entry.get("input", {})
        if (
            isinstance(message, dict)
            and message.get("method") == "notifications/cancelled"
        ):
            params = message["params"]
            if params["requestId"] in labels:
                entry["input"] = {
                    **message,
                    "params": {**params, "requestId": labels[params["requestId"]]},
                }
        rendered.append(entry)
    return rendered


def protocol_metadata_owners(entry: object) -> Iterator[tuple[str, dict]]:
    """Select MCP envelope metadata, never similarly named tool payload fields."""
    if not isinstance(entry, dict):
        return
    if isinstance(message := entry.get("input"), dict) and isinstance(
        params := message.get("params"), dict
    ):
        yield "request", params
    if isinstance(result := entry.get("result"), dict):
        yield "result", result


def canonical_metadata(transcript: Transcript) -> dict[str, dict]:
    metadata = {}
    for entry in transcript:
        for kind, owner in protocol_metadata_owners(entry):
            if isinstance(meta := owner.get("_meta"), dict) and meta:
                metadata.setdefault(kind, meta)
    return metadata


def compact_mcp_exchange(
    entry: dict,
    metadata: dict[str, dict],
    *,
    standard_result_metadata: dict | None,
) -> dict:
    """Compact verified standard fields while preserving unexpected envelopes."""
    result = entry.get("result")
    if entry.keys() == {"result"}:
        expected = metadata.get("result", standard_result_metadata)
        if (
            expected is not None
            and isinstance(result, dict)
            and result.get("resultType") == "complete"
            and identical(result.get("_meta"), expected)
        ):
            return {
                key: value
                for key, value in result.items()
                if key not in {"_meta", "resultType"}
            }
        # The wrapper distinguishes missing metadata from verified elision.
        return entry
    if metadata.keys() != {"request", "result"}:
        return entry
    if "send" in entry:
        # The client already abbreviates legacy calls. In a modern exchange,
        # keep missing metadata distinguishable from a verified standard pair.
        return {
            "input": {
                "method": "tools/call",
                "params": {"name": "send", "arguments": entry["send"]},
            },
            **{key: value for key, value in entry.items() if key != "send"},
        }
    message = entry.get("input")
    if (
        isinstance(message, dict)
        and message.keys() == {"method", "params"}
        and message["method"] == "tools/call"
        and isinstance(params := message["params"], dict)
        and params.keys() == {"name", "arguments", "_meta"}
        and params["name"] == "send"
        and isinstance(params["arguments"], dict)
        and isinstance(result, dict)
        and result.get("resultType") == "complete"
        and identical(params["_meta"], metadata["request"])
        and identical(result.get("_meta"), metadata["result"])
    ):
        return {
            "send": params["arguments"],
            **{key: value for key, value in entry.items() if key != "input"},
            "result": {
                key: value
                for key, value in result.items()
                if key not in {"_meta", "resultType"}
            },
        }
    return entry


def expand_initializations(files: dict[Path, str]) -> dict[Path, Transcript]:
    snapshots = {variant(path): parse_snapshot(text) for path, text in files.items()}
    # A sandbox-only comparison still needs its direct profiles. Never include
    # those dependencies among the references eligible for this execution mode.
    if "direct" not in snapshots and any(
        isinstance(doc, dict) for doc in snapshots.values()
    ):
        primary = root / initialization_reference
        for path in primary.parent.glob(f"{primary.stem}*.direct.yaml"):
            snapshots[variant(path)] = parse_snapshot(path.read_text(encoding="utf-8"))
    expanded = expand(snapshots)
    return {path: expanded[variant(path)] for path in files}


def check_tool_discovery(
    primary: Path, recorded: ToolDiscovery, case: str, *, update: bool
) -> set[Path]:
    actual = {}
    files = {}
    for name, transcript in recorded.transcripts.items():
        path = primary if name == "baseline" else primary.with_suffix(f".{name}.yaml")
        actual[path] = normalize_request_ids(transcript)
        files[path] = (
            format_transcript(recorded.snapshot(name, actual[path]))
            if update
            else read_snapshot(path, case)
        )

    # Check the serialized representation against each complete exchange, even
    # on update. Reject unrepresented differences before writing this mode.
    for path, expected in expand_initializations(files).items():
        expected = normalize_console_versions(expected)
        if json.dumps(actual[path]) != json.dumps(expected):
            raise snapshot_difference(
                path, format_transcript(expected), format_transcript(actual[path]), case
            )
    if update:
        for path, text in files.items():
            write_snapshot(path, text)
    return set(files)


def compact_initializations(
    actual: Transcript,
    references: dict[Path, Transcript],
    *,
    execution: str | None,
    execution_specific: bool,
) -> YamlStream:
    expected = []
    for path, transcript in references.items():
        reference = normalize_request_ids(transcript)
        assert reference, f"empty initialization reference: {path}"
        expected.append((path, reference, canonical_metadata(reference)))
    # Adapter snapshots may capture results without request history. Canonical
    # discovery still supplies the expected server metadata for those results.
    standard_result_metadata = next(
        (metadata["result"] for _, _, metadata in expected if "result" in metadata),
        None,
    )
    metadata = {}
    compacted = []
    index = 0
    while index < len(actual):
        for path, reference, reference_metadata in expected:
            if identical(actual[index : index + len(reference)], reference):
                metadata = reference_metadata
                variant = (
                    path.stem.removeprefix(Path(initialization_reference).stem)
                    .removesuffix(".direct")
                    .removeprefix(".")
                )
                variant = variant.replace(".win32", "").removeprefix("win32")
                if execution is not None and not execution_specific:
                    # Fixture write grants are checked in full above, but their
                    # reference label need not split a portable transcript.
                    if variant == "writable" or variant.endswith("-writable"):
                        variant = variant.removesuffix("writable").removesuffix("-")
                target = (
                    f"{variant + ' ' if variant else ''}MCP initialization for this execution mode"
                    if execution is not None
                    else path.relative_to(root).as_posix()
                )
                compacted.append(Yaml(target, tag="!same-as"))
                index += len(reference)
                break
        else:
            entry = actual[index]
            if isinstance(message := entry.get("input"), dict) and message.get(
                "method"
            ) in {"initialize", "server/discover"}:
                metadata = {}
            compacted.append(
                compact_mcp_exchange(
                    entry, metadata, standard_result_metadata=standard_result_metadata
                )
            )
            index += 1
    return compacted


def check_recording(
    suite_name: str,
    case_name: str,
    recorded: Transcript | TranscriptWithCompanions | ToolDiscovery,
    *,
    update: bool,
    execution: str | None = None,
    platform_specific: bool = False,
    execution_specific: bool = False,
) -> set[Path]:
    snapshot = snapshot_path(suite_name, case_name)
    initialization = snapshot == root / initialization_reference
    mode_suffix = (f".{sys.platform}" if platform_specific else "") + (
        ".direct"
        if initialization and execution == "direct"
        else ".sandbox"
        if execution_specific and execution == "sandbox"
        else ""
    )
    primary = snapshot.with_suffix(f"{mode_suffix}.yaml")
    case = f"{suite_name}::{case_name}"
    if execution is not None:
        case += f"[{execution}]"
    if isinstance(recorded, ToolDiscovery):
        assert initialization
        return check_tool_discovery(snapshot, recorded, case, update=update)
    if isinstance(recorded, TranscriptWithCompanions):
        actual = normalize_request_ids(recorded.transcript)
        companions = []
        for name, contents in recorded.companions.items():
            assert name and Path(name).name == name and not name.startswith("."), name
            assert name in {"md", "qmd"} or name.endswith(".yaml"), name
            suffix = (
                f".{name.removesuffix('.yaml')}{mode_suffix}.yaml"
                if initialization
                else f"{mode_suffix}.{name}"
            )
            companions.append((snapshot.with_suffix(suffix), contents))
    else:
        actual = normalize_request_ids(recorded)
        companions = []
    if not initialization:
        reference = root / initialization_reference
        paths = [
            reference,
            # Prefer the canonical direct handshake when variant schemas are equal.
            *sorted(
                reference.parent.glob(f"{reference.stem}.*.yaml"),
                key=lambda path: (
                    path
                    != reference.with_suffix(
                        ".win32.direct.yaml"
                        if sys.platform == "win32"
                        else ".direct.yaml"
                    ),
                    path != reference.with_suffix(".direct.yaml"),
                    path,
                ),
            ),
        ]
        if execution is not None:
            paths = [
                path
                for path in paths
                if path.stem.endswith(".direct") == (execution == "direct")
            ]
        if sys.platform != "win32" or any(
            "win32" in path.stem.split(".") for path in paths
        ):
            paths = [
                path
                for path in paths
                if ("win32" in path.stem.split(".")) == (sys.platform == "win32")
            ]
        assert paths, f"no initialization reference for {execution}"
        references = expand_initializations(
            {path: read_snapshot(path, case) for path in paths}
        )
        actual = compact_initializations(
            actual,
            references,
            execution=execution,
            execution_specific=execution_specific,
        )
    check_snapshot(primary, actual, case, update=update)
    checked = {primary}
    for companion, contents in companions:
        if isinstance(contents, str):
            check_text_snapshot(companion, contents, case, update=update)
        else:
            assert companion.suffix == ".yaml", companion
            if isinstance(contents, McpTranscript):
                contents = normalize_request_ids(contents.transcript)
                if not initialization:
                    contents = compact_initializations(
                        contents,
                        references,
                        execution=execution,
                        execution_specific=execution_specific,
                    )
            elif initialization:
                # Canonical companions are MCP handshakes; ordinary YAML
                # companions can carry protocol IDs that must remain visible.
                contents = normalize_request_ids(contents)
            check_snapshot(companion, contents, case, update=update)
        checked.add(companion)
    return checked
