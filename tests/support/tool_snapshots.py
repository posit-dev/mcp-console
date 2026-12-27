"""Reconstruct canonical discovery exchanges from recorded public values only."""

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from yaml12 import parse_yaml

from support.records import Transcript

LANGUAGES = ("r", "python", "sql")
Snapshot = Transcript | dict


@dataclass(frozen=True)
class ToolDiscovery:
    """All captures for one execution mode, with pairings declared by the fixture."""

    transcripts: dict[str, Transcript]
    modern: dict[str, str] = field(default_factory=dict)
    launches: dict[str, tuple[str, str]] = field(default_factory=dict)

    def snapshot(self, name: str, transcript: Transcript) -> Snapshot:
        """Keep only values owned by this profile, protocol or launch."""
        if name == "direct":
            return transcript
        if name in self.modern:
            profile = self.modern[name]
            if name != "modern.direct":
                return {"profile": profile, "protocol": "modern"}
            exchanges = deepcopy(transcript)
            del exchanges[0]["result"]["instructions"]
            del exchanges[-1]["result"]["tools"]
            return {"profile": profile, "exchanges": exchanges}
        if self.launches:
            profile, launch = self.launches[name]
            if name != launch:
                return {"profile": profile, "launch": launch}
            permissions = send(transcript)["description"].rsplit("\n\n", 1)[-1]
            doc = {"profile": profile, "permissions": permissions}
            capabilities = transcript[0]["result"]["capabilities"]
            if "experimental" in capabilities:
                doc["experimental"] = capabilities["experimental"]
            return doc
        return profile_changes(send(self.transcripts["direct"]), send(transcript))


def variant(path: Path) -> str:
    return path.stem.partition(".")[2] or "baseline"


def direct_name(profile: str) -> str:
    return "direct" if profile == "default" else f"{profile}.direct"


def parse_snapshot(text: str) -> Snapshot:
    # Full transcripts are explicit YAML streams. A compact variant is one mapping.
    snapshot = parse_yaml(text, multi=text.startswith("---"))
    assert isinstance(snapshot, (list, dict)), "expected an exchange or a tool variant"
    return snapshot


def send(transcript: Transcript) -> dict:
    return transcript[-1]["result"]["tools"][0]


def descriptions(schema: dict, prefix: str = "") -> dict[str, str]:
    fields = {}
    for name, prop in schema.get("properties", {}).items():
        if "description" in prop:
            fields[prefix + name] = prop["description"]
        fields.update(descriptions(prop, prefix + name + "."))
    return fields


def profile_changes(base: dict, tool: dict) -> dict:
    changes = {}
    properties = tool["inputSchema"]["properties"]
    languages = [key for key in properties if key in LANGUAGES]
    if tuple(languages) != LANGUAGES:
        changes["languages"] = languages
    requirements = list(properties["requirements"]["properties"])
    if requirements != list(
        base["inputSchema"]["properties"]["requirements"]["properties"]
    ):
        changes["requirement_fields"] = requirements
    if tool["title"] != base["title"]:
        changes["title"] = tool["title"]
    if tool["description"] != base["description"]:
        changes["opening"] = tool["description"].rsplit("\n\n", 3)[0]
    fields = descriptions(tool["inputSchema"])
    for key, value in descriptions(base["inputSchema"]).items():
        if key in fields and fields[key] != value:
            changes[key] = fields[key]
    return changes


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
        if key == "requirement_fields":
            requirements = schema["properties"]["requirements"]["properties"]
            for field in list(requirements):
                if field not in value:
                    del requirements[field]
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

    for name, doc in variants.items():
        if "exchanges" in doc or "protocol" in doc:
            protocol = (
                variants[doc["protocol"] + ".direct"] if "protocol" in doc else doc
            )
            transcript = deepcopy(protocol["exchanges"])
            source = full[direct_name(doc["profile"])]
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
        transcript = deepcopy(full[direct_name(doc["profile"])])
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
