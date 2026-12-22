# /// script
# requires-python = ">=3.11"
# dependencies = ["py-yaml12>=0.2.0"]
# ///
"""The tool views of scripts/review-diff."""

import difflib
import json
import re
import subprocess
import sys
import textwrap
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from support.records import Transcript
from support.snapshots import format_transcript, initialization_reference
from support.tool_snapshots import expand, parse_snapshot, variant

MISSING = object()
Edit = tuple[str, str, str, str]


def snapshots(revision: str | None = None) -> dict[str, Transcript]:
    root = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], text=True
        ).strip()
    )
    reference = Path(initialization_reference)
    directory = reference.parent
    command = (
        ["ls-files"] if revision is None else ["ls-tree", "-r", "--name-only", revision]
    )
    files = subprocess.check_output(
        ["git", *command, "--", directory.as_posix()], cwd=root, text=True
    ).splitlines()
    data = {}
    for path in map(Path, files):
        if not path.match(f"{reference.stem}*.yaml"):
            continue
        if revision is None:
            if not (root / path).exists():
                continue
            text = (root / path).read_text(encoding="utf-8")
        else:
            text = subprocess.check_output(
                ["git", "show", f"{revision}:{path.as_posix()}"],
                cwd=root,
                encoding="utf-8",
            )
        data[variant(path)] = parse_snapshot(text)
    return expand(data)


def render(value: object) -> str:
    return "" if value is MISSING else json.dumps(value, ensure_ascii=False)


def edits(old: object, new: object, path: tuple = ()) -> Iterator[Edit]:
    """Compare ordered JSON, retaining type changes and every byte of prose."""
    if render(old) == render(new):
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in dict.fromkeys([*old, *new]):
            yield from edits(old.get(key, MISSING), new.get(key, MISSING), (*path, key))
        if [k for k in old if k in new] == [k for k in new if k in old]:
            return
        old, new, path = list(old), list(new), (*path, "key order")
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, (before, after) in enumerate(zip(old, new)):
            yield from edits(before, after, (*path, index))
        return

    if path[1:4] == ("result", "tools", 0):
        label = ".".join(
            [
                "send",
                *(str(k) for k in path[4:] if k not in ("inputSchema", "properties")),
            ]
        )
        group = "Schema" if "inputSchema" in path else "Tool"
        if path[-1] in ("title", "description"):
            group = "Wording"
    elif path[1:] == ("result", "instructions"):
        label, group = "instructions", "Wording"
    else:
        label, group = ".".join(map(str, path)) or "exchanges", "Envelope"

    if group == "Wording" and isinstance(old, str) and isinstance(new, str):
        # Zero-width boundaries leave all whitespace in the compared sentences.
        split = r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)(?= |\n\n)"
        before, after = re.split(split, old), re.split(split, new)
        for action, i, j, k, end in difflib.SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes():
            if action != "equal":
                yield (
                    group,
                    label,
                    render("".join(before[i:j])) if i < j else "",
                    render("".join(after[k:end])) if k < end else "",
                )
    else:
        yield group, label, render(old), render(new)


def compare(before: dict[str, Transcript], after: dict[str, Transcript]) -> None:
    for label, names in (
        ("Added", after.keys() - before.keys()),
        ("Removed", before.keys() - after.keys()),
    ):
        if names:
            print(f"{label}: {', '.join(sorted(names))}")
    shared = before.keys() & after.keys()
    grouped = {
        key: defaultdict(list) for key in ("Wording", "Schema", "Tool", "Envelope")
    }
    changed = 0
    for name in sorted(shared):
        changes = dict.fromkeys(edits(before[name], after[name]))
        changed += bool(changes)
        for group, label, old, new in changes:
            grouped[group][label, old, new].append(name)
    print(f"{changed} of {len(shared)} shared discovery snapshots changed.")
    for category, changes in grouped.items():
        if changes:
            print(f"\n{category}")
        for (label, old, new), names in changes.items():
            print(f"\n{label} ({len(names)})")
            if old:
                print(f"- {old}")
            if new:
                print(f"+ {new}")
            print(
                textwrap.fill(
                    ", ".join(names),
                    width=88,
                    initial_indent="  ",
                    subsequent_indent="  ",
                    break_on_hyphens=False,
                )
            )


if __name__ == "__main__":
    current = snapshots()
    if sys.argv[1] == "--show-tool":
        name = sys.argv[2]
        if name not in current:
            raise SystemExit(
                f"Unknown variant {name!r}. Choose from {', '.join(sorted(current))}."
            )
        print(format_transcript(current[name]), end="")
    else:
        compare(snapshots(sys.argv[1]), current)
