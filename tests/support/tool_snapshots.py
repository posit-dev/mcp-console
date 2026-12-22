"""Reconstruct canonical discovery exchanges from recorded public values only."""

from copy import deepcopy
from pathlib import Path

from yaml12 import parse_yaml

from support.records import Transcript

LANGUAGES = ("r", "python", "sql")
Snapshot = Transcript | dict


def variant(path: Path) -> str:
    return path.stem.partition(".")[2] or "baseline"


def parse_snapshot(text: str) -> Snapshot:
    # Full transcripts are explicit YAML streams. A compact variant is one mapping.
    snapshot = parse_yaml(text, multi=text.startswith("---"))
    assert isinstance(snapshot, (list, dict)), "expected an exchange or a tool variant"
    return snapshot


def send(transcript: Transcript) -> dict:
    (tool,) = transcript[-1]["result"]["tools"]
    return tool


def direct_profile(base: Transcript, changes: dict) -> Transcript:
    transcript = deepcopy(base)
    tool = send(transcript)
    schema = tool["inputSchema"]
    for field in LANGUAGES:
        if field not in changes.get("languages", LANGUAGES):
            del schema["properties"][field]
    for key, value in changes.items():
        if key == "languages":
            continue
        if key == "title":
            tool["title"] = value
        elif key == "opening":
            # Ordering, output and permissions are shared by all direct profiles.
            _, *ending = tool["description"].rsplit("\n\n", 3)
            tool["description"] = "\n\n".join([value, *ending])
            transcript[0]["result"]["instructions"] = value.split("\n\n", 1)[0]
        else:
            field = schema
            for name in key.split("."):
                field = field["properties"][name]
            field["description"] = value
    return transcript


def expand(snapshots: dict[str, Snapshot]) -> dict[str, Transcript]:
    """Resolve in dependency order, independent of filename or test execution order."""
    full = {name: value for name, value in snapshots.items() if isinstance(value, list)}
    variants = {
        name: value for name, value in snapshots.items() if isinstance(value, dict)
    }
    for name, doc in variants.items():
        if "profile" not in doc:
            full[name] = direct_profile(full["direct"], doc)

    def profile(doc: dict) -> Transcript:
        key = doc["profile"]
        return full["direct" if key == "default" else f"{key}.direct"]

    for name, doc in variants.items():
        if "exchanges" in doc or "protocol" in doc:
            protocol = (
                variants[doc["protocol"] + ".direct"] if "protocol" in doc else doc
            )
            transcript = deepcopy(protocol["exchanges"])
            source = profile(doc)
            # Preserve the modern result's field order, including the position of instructions.
            result = {}
            for key, value in transcript[0]["result"].items():
                result[key] = value
                if key == "capabilities":
                    result["instructions"] = source[0]["result"]["instructions"]
            transcript[0]["result"] = result
            transcript[-1]["result"]["tools"] = deepcopy(source[-1]["result"]["tools"])
            full[name] = transcript

    for name, doc in variants.items():
        if name in full:
            continue
        transcript = deepcopy(profile(doc))
        launch = variants[doc["launch"]] if "launch" in doc else doc
        if "experimental" in launch:
            result = transcript[0]["result"]
            result["capabilities"] = {
                "experimental": launch["experimental"],
                **result["capabilities"],
            }
        tool = send(transcript)
        opening, _ = tool["description"].rsplit("\n\n", 1)
        tool["description"] = opening + "\n\n" + launch["permissions"]
        full[name] = transcript
    return full
