"""Commands exercised by the checkout and release fixtures."""

from itertools import takewhile


def step_command(job: str, name: str) -> str:
    """Read the workflow's single-line or literal block command without trailing comments."""
    step = job.split(f"      - name: {name}\n", 1)[1].split("\n      - ", 1)[0]
    command, _, body = step.split("        run: ", 1)[1].partition("\n")
    if command != "|":
        return command
    indent = " " * 10
    lines = takewhile(
        lambda line: not line or line.startswith(indent), body.splitlines()
    )
    return "\n".join(line.removeprefix(indent) for line in lines)
