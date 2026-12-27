"""Provider enablement is independent of interpreter selection and visibility."""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from boundaries.cli.test_config_materialization import resolve
from support.records import Transcript


def test_overlays_preserve_python_selection(binary: Path) -> Transcript:
    records = []
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        user = root / "console-home/config.yaml"
        project = root / ".agents/console/config.yaml"
        for path in (user, project):
            path.parent.mkdir(parents=True)
        project.write_text("r: {enabled: false}\npython: {enabled: true}\n")
        for label, selection, expected in (
            ("omitted", {}, {}),
            ("null", {"python": None}, {}),
            ("path", {"python": sys.executable}, {"existing": sys.executable}),
            (
                "existing",
                {"python": {"existing": sys.executable}},
                {"existing": sys.executable},
            ),
            ("empty", {"python": {}}, {"managed": {"resolution": "explicit"}}),
            (
                "flat",
                {"python": {"packages": []}},
                {"managed": {"packages": [], "resolution": "explicit"}},
            ),
            (
                "fallback",
                {"python": {"first_available": ["active_venv", {"managed": {}}]}},
                {
                    "first_available": [
                        "active_venv",
                        {"managed": {"resolution": "explicit"}},
                    ]
                },
            ),
        ):
            user.write_text(json.dumps(selection))
            result = resolve(
                binary,
                root,
                "--default-config",
                "r.executable=./calling-R",
                "-c",
                "sql.enabled=false",
                "--full",
                "--format",
                "json",
            )
            assert result.returncode == 0 and not result.stderr, result
            settings = json.loads(result.stdout)
            assert not settings["r"]["enabled"] and "executable" not in settings["r"]
            assert settings["python"] == {"enabled": True, **expected}, settings
            assert settings["sql"] == {"enabled": False}
            assert settings["languages"] == ["python"]
            exported = root / "exported.json"
            exported.write_text(result.stdout)
            again = resolve(
                binary,
                root,
                "--config-file",
                str(exported),
                "--full",
                "--format",
                "json",
            )
            assert again.stdout == result.stdout and again.returncode == 0, again
            records.append({"selection": label, "languages": settings["languages"]})
        project.write_text("python: {enabled: false}\n")
        user.write_text("python: {packages: []}\n")
        for overrides, expected in (
            ((), {"python": {"enabled": False, "managed": {"packages": []}}}),
            (("python=null",), {}),
            (
                ("python=null", "python={}"),
                {"python": {"managed": {"resolution": "explicit"}}},
            ),
        ):
            result = resolve(
                binary,
                root,
                "--format",
                "json",
                *(item for option in overrides for item in ("-c", option)),
            )
            assert result.returncode == 0 and json.loads(result.stdout) == expected, (
                result
            )
        for mode in ("--full", "--prune"):
            result = resolve(
                binary,
                root,
                "--no-config",
                mode,
                "--format",
                "json",
                "-c",
                "languages=[r,sql]",
                "-c",
                "sql.enabled=false",
            )
            assert result.returncode == 0 and not result.stderr, result
            assert json.loads(result.stdout)["languages"] == ["r", "sql"]
        return records


def test_rejects_incompatible_runtime_settings(binary: Path) -> Transcript:
    records = []
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        # Existing tool-only configurations can hide every source parameter.
        settings = ("-c", "languages=[r]", "-c", "tool.parameters.r.enabled=false")
        hidden = resolve(binary, root, *settings, "--full", "--format", "json")
        assert hidden.returncode == 0, hidden
        assert json.loads(hidden.stdout)["tool"]["parameters"]["r"]["enabled"] is False
        for overrides, diagnostic in (
            (("r.enabled=null",), "enabled"),
            (("python.enabled=1",), "enabled"),
            (('sql.enabled="false"',), "enabled"),
            (("r=missing", "r.enabled=false"), "r.executable"),
            (("r.enabled=false", "r.packages=[cli]"), "r.packages"),
            (("python=missing", "python.enabled=false"), "python.enabled"),
            (
                ("python.enabled=false", "python.first_available=[active_venv]"),
                "python.enabled",
            ),
            (("python.enabled=false", "python.version='3.13'"), "python.enabled"),
            (("python.enabled=false", "python.packages=[numpy]"), "python.enabled"),
            (("r.enabled=false", "startup={language: r, code: example}"), "startup"),
            (
                ("python.enabled=false", "startup={language: python, code: example}"),
                "startup",
            ),
            (
                ("sql.enabled=false", "startup={language: r, code: example}"),
                "sql.enabled",
            ),
            (
                ("python.enabled=false", "r.enabled=false", "languages=[sql]"),
                "R or Python",
            ),
            (("r.enabled=false", "languages=[r]"), "languages"),
            (("sql.enabled=false", "languages=[sql]"), "languages"),
            (
                (
                    "python.enabled=false",
                    "languages=[python,r]",
                    "tool.parameters.r.enabled=false",
                ),
                "source",
            ),
        ):
            result = resolve(
                binary, root, *(item for option in overrides for item in ("-c", option))
            )
            assert result.returncode == 1 and not result.stdout, result
            assert diagnostic in result.stderr, result
            records.append({"settings": list(overrides), "stderr": result.stderr})
    return records
