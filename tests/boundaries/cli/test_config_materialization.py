"""Inspect and edit captured configuration through the public CLI."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from support.client import McpClient
from support.normalization import code
from support.records import Transcript
from support.requirements import NON_UTF8_FILENAMES, POSIX, requires
from support.public_configuration import (
    CONFIGURATION_EXAMPLES,
    MANAGED_TMPDIR_DESCRIPTION,
)
from support.suites import run_this_suite


def resolve(
    binary: Path,
    directory: Path,
    *arguments: str,
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [binary, "config", "resolve", *arguments],
        cwd=directory,
        env=(os.environ if environment is None else environment)
        | {"MCP_CONSOLE_HOME": str(directory / "console-home")},
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_network_shorthands_match_canonical_policies(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        for scope in ("sandbox", "resolver.sandbox"):
            for shorthand, canonical in (
                (True, "enabled"),
                (False, "restricted"),
                ("enabled", "enabled"),
                ("restricted", "restricted"),
                (
                    "api.example.com",
                    {"proxy": {"domains": {"allow": ["api.example.com"]}}},
                ),
                ("full", {"proxy": {"domains": {"allow": ["full"]}}}),
                (
                    ["api.example.com", "*.example.org"],
                    {
                        "proxy": {
                            "domains": {"allow": ["api.example.com", "*.example.org"]}
                        }
                    },
                ),
                (
                    ["enabled", "restricted"],
                    {"proxy": {"domains": {"allow": ["enabled", "restricted"]}}},
                ),
                ([], {"proxy": {"domains": {"allow": []}}}),
            ):
                expected = resolve(
                    binary,
                    root,
                    "--no-config",
                    "--full",
                    "--format",
                    "json",
                    "-c",
                    f"{scope}.network={json.dumps(canonical)}",
                )
                assert expected.returncode == 0 and expected.stderr == "", expected
                for source in ("file", "default", "override"):
                    policy = {"network": shorthand}
                    document = (
                        {"sandbox": policy}
                        if scope == "sandbox"
                        else {"resolver": {"sandbox": policy}}
                    )
                    selected.write_text(json.dumps(document), encoding="utf-8")
                    arguments = (
                        ("--config-file", str(selected))
                        if source == "file"
                        else (
                            "--no-config",
                            "--default-config" if source == "default" else "-c",
                            f"{scope}.network={json.dumps(shorthand)}",
                        )
                    )
                    result = resolve(
                        binary, root, "--full", "--format", "json", *arguments
                    )
                    assert result.returncode == 0 and result.stderr == "", result
                    assert json.loads(result.stdout) == json.loads(expected.stdout), (
                        result
                    )
                records.append(
                    {
                        "scope": scope,
                        "shorthand": shorthand,
                        "canonical": canonical,
                        "sources": ["file", "default", "override"],
                    }
                )
    return records


def test_network_shorthands_merge_before_null_omission(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        first = root / "first.json"
        second = root / "second.json"
        inherited = {
            "proxy": {
                "mode": "full",
                "socks5": "disabled",
                "allow_upstream_proxy": True,
                "domains": {
                    "allow": ["old.example.com"],
                    "deny": ["blocked.example.com"],
                },
            },
            "sockets": {"unix_sockets": []},
            "allow_local_binding": True,
        }
        for scope in ("sandbox", "resolver.sandbox"):
            for selection in (
                None,
                "new.example.com",
                ["new.example.com", "blocked.example.com"],
                [],
                True,
                False,
            ):

                def document(network):
                    policy = {"network": network}
                    return (
                        {"sandbox": policy}
                        if scope == "sandbox"
                        else {"resolver": {"sandbox": policy}}
                    )

                first.write_text(json.dumps(document(selection)), encoding="utf-8")
                second.write_text(json.dumps(document(None)), encoding="utf-8")
                expected_network = json.loads(json.dumps(inherited))
                if isinstance(selection, bool):
                    expected_network = "enabled" if selection else "restricted"
                elif selection is not None:
                    expected_network["proxy"]["domains"]["allow"] = (
                        [selection] if isinstance(selection, str) else selection
                    )
                expected = resolve(
                    binary,
                    root,
                    "--no-config",
                    "--full",
                    "--format",
                    "json",
                    "-c",
                    f"{scope}.network={json.dumps(expected_network)}",
                )
                assert expected.returncode == 0 and expected.stderr == "", expected
                for final in (None, selection):
                    result = resolve(
                        binary,
                        root,
                        "--full",
                        "--format",
                        "json",
                        "--default-config",
                        f"{scope}.network={json.dumps(inherited)}",
                        "--default-config",
                        f"{scope}.network=null",
                        "--config-file",
                        str(first),
                        "--config-file",
                        str(second),
                        "-c",
                        f"{scope}.network={json.dumps(final)}",
                        "-c",
                        f"{scope}.network=null",
                    )
                    assert result.returncode == 0 and result.stderr == "", result
                    assert json.loads(result.stdout) == json.loads(expected.stdout), (
                        result
                    )
                records.append(
                    {
                        "scope": scope,
                        "selection": selection,
                        "inherited_options_preserved": not isinstance(selection, bool),
                    }
                )

            baseline = resolve(
                binary, root, "--no-config", "--full", "--format", "json"
            )
            omitted = resolve(
                binary,
                root,
                "--no-config",
                "--full",
                "--format",
                "json",
                "-c",
                f"{scope}.network=null",
            )
            assert baseline.returncode == omitted.returncode == 0, (baseline, omitted)
            assert json.loads(omitted.stdout) == json.loads(baseline.stdout), omitted
            canonical = resolve(
                binary,
                root,
                "--no-config",
                "--full",
                "--format",
                "json",
                "-c",
                f"{scope}.network={{proxy: {{domains: {{allow: [api.example.com]}}}}}}",
            )
            assert canonical.returncode == 0 and canonical.stderr == "", canonical
            # Patterns replace a scalar mode; an invalid earlier list can be
            # replaced too because validation belongs to the merged document.
            for earlier in (True, [1, False]):
                replaced = resolve(
                    binary,
                    root,
                    "--no-config",
                    "--full",
                    "--format",
                    "json",
                    "--default-config",
                    f"{scope}.network={json.dumps(earlier)}",
                    "-c",
                    f'{scope}.network=["api.example.com"]',
                )
                assert replaced.returncode == 0 and replaced.stderr == "", replaced
                assert json.loads(replaced.stdout) == json.loads(canonical.stdout), (
                    replaced
                )

        for default in (None, True):
            result = resolve(
                binary,
                root,
                "--no-config",
                "--full",
                "--format",
                "json",
                "--default-config",
                f"sandbox.network={json.dumps(default)}",
                "-c",
                "sandbox.profile=inherit_codex",
                "-c",
                "sandbox.network=null",
            )
            assert result.returncode == 0 and result.stderr == "", result
            policy = json.loads(result.stdout)["sandbox"]
            if default is None:
                assert "network" not in policy, policy
            else:
                assert policy["network"] == "enabled", policy
        records.append(
            {
                "null_keeps_context_defaults": True,
                "null_preserves_inherited_network_provenance": True,
            }
        )
    return records


def test_managed_tempdir_parents_round_trip(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        worker = {"managed": {"parent": str(root / "worker temp")}}
        resolver = {"managed": {"parent": str(root / "resolver temp")}}
        document = {
            "sandbox": {"tempdir": worker},
            "resolver": {"sandbox": {"tempdir": resolver}},
        }
        config = root / "selected.json"
        for arguments in ((), ("--full",)):
            config.write_text(json.dumps(document), encoding="utf-8")
            result = resolve(
                binary,
                root,
                "--config-file",
                str(config),
                "--format",
                "json",
                *arguments,
            )
            assert result.returncode == 0 and result.stderr == "", result
            document = json.loads(result.stdout)
            assert document["sandbox"]["tempdir"] == worker
            assert document["resolver"]["sandbox"]["tempdir"] == resolver
    return [
        {
            "worker_and_resolver": "distinct parents preserved in pruned and full configuration"
        }
    ]


def test_cache_directory_round_trips_without_creating_storage(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        config = root / ".agents/console/config.yaml"
        config.parent.mkdir(parents=True)
        environment = os.environ | {"HOME": str(root / "home")}
        for directory, expected in (
            ("host", root / "host"),
            ("managed", root / "managed"),
            (str(root / "custom cache"), root / "custom cache"),
            ("~/cache", root / "home/cache"),
        ):
            config.write_text(json.dumps({"cache": {"directory": directory}}))
            for arguments in ((), ("--full",)):
                result = resolve(
                    binary,
                    root,
                    *arguments,
                    "--format",
                    "json",
                    environment=environment,
                )
                assert result.returncode == 0 and result.stderr == "", result
                settings = json.loads(result.stdout)
                assert settings["cache"] == {"directory": str(expected)}, settings
                config.write_text(json.dumps(settings))
            assert not expected.exists()
    return [
        {
            "cache_directory": "preserved in pruned and full configuration",
            "created": False,
        }
    ]


def test_conditional_read_only_paths_survive_configuration_export(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        config = root / "policy.json"
        filesystem = {
            "read_only": ["always"],
            "read_write": ["."],
            "deny": [],
            "read_only_if_exists": [".git", "missing"],
            "deny_if_exists": ["private", "missing-private"],
        }
        config.write_text(
            json.dumps(
                {
                    "sandbox": {"filesystem": filesystem},
                    "resolver": {"sandbox": {"filesystem": filesystem}},
                }
            )
        )
        for exists in (False, True):
            if exists:
                (root / ".git").mkdir()
                (root / "private").mkdir()
            for mode in ("--full", "--prune"):
                result = resolve(
                    binary, root, "--config-file", str(config), mode, "--format", "json"
                )
                assert result.returncode == 0 and result.stderr == "", result
                settings = json.loads(result.stdout)
                for policy in (settings["sandbox"], settings["resolver"]["sandbox"]):
                    assert policy["filesystem"] == filesystem, policy
                config.write_text(result.stdout)
        assert not (root / "missing").exists()
        assert not (root / "missing-private").exists()
    return [
        {
            "conditional_paths": "preserved for workers and preparation, regardless of current path existence"
        }
    ]


def test_empty_conditional_read_only_list_survives_configuration_export(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        config = root / "policy.json"
        filesystem = {"read_only_if_exists": [], "deny_if_exists": []}
        config.write_text(
            json.dumps(
                {
                    "sandbox": {"filesystem": filesystem},
                    "resolver": {"sandbox": {"filesystem": filesystem}},
                }
            )
        )
        for mode in ("--full", "--prune"):
            result = resolve(
                binary, root, "--config-file", str(config), mode, "--format", "json"
            )
            assert result.returncode == 0 and result.stderr == "", result
            settings = json.loads(result.stdout)
            for policy in (settings["sandbox"], settings["resolver"]["sandbox"]):
                assert policy["filesystem"] == {
                    "read_only": [],
                    "read_write": [],
                    "deny": [],
                    "read_only_if_exists": [],
                    "deny_if_exists": [],
                }, policy
            config.write_text(result.stdout)
    return [
        {
            "read_only_if_exists": [],
            "deny_if_exists": [],
            "export": "preserves explicit empty overrides for workers and preparation",
        }
    ]


def test_managed_cache_mode_and_console_alias_share_defaults(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        default = resolve(binary, root, "--no-config", "--full", "--format", "json")
        assert default.returncode == 0 and default.stderr == "", default
        expected = json.loads(default.stdout)
        assert expected["cache"] == "managed", expected
        for mode in ("managed", "console"):
            for full in (False, True):
                result = resolve(
                    binary,
                    root,
                    "--no-config",
                    "--format",
                    "json",
                    "-c",
                    f"cache={mode}",
                    *(("--full",) if full else ()),
                )
                assert result.returncode == 0 and result.stderr == "", result
                assert json.loads(result.stdout) == (expected if full else {}), result
    return [{"managed_cache": "default", "console": "compatible alias"}]


def test_cache_directory_requires_sandboxing(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        cache = root / "cache"
        for command in (("config", "resolve"), ("serve",)):
            result = subprocess.run(
                [
                    binary,
                    *command,
                    "--no-config",
                    "--no-sandbox",
                    "-c",
                    f"cache.directory={json.dumps(str(cache))}",
                ],
                cwd=root,
                env=os.environ | {"MCP_CONSOLE_HOME": str(root / "console-home")},
                input="",
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode == 1 and result.stdout == "", result
            assert (
                result.stderr
                == "Console caches require sandboxing; use cache: host with --no-sandbox\n"
            ), result
        assert not cache.exists()
    return [{"cache_directory_without_sandbox": "rejected before creating storage"}]


def test_managed_python_resolution_defaults_to_explicit(binary: Path) -> Transcript:
    configurations = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        config = root / ".agents/console/config.yaml"
        config.parent.mkdir(parents=True)
        for managed in ({}, {"packages": []}, {"resolution": "implicit"}):
            config.write_text(json.dumps({"python": {"managed": managed}}))
            result = resolve(
                binary,
                root,
                "--full",
                "--format",
                "json",
            )
            assert result.returncode == 0 and result.stderr == "", result
            settings = json.loads(result.stdout)
            expected = {"resolution": "explicit", **managed}
            assert settings["python"] == {"managed": expected}, settings["python"]
            assert settings["r"]["resolution"] == "implicit", settings["r"]
            configurations.append(settings["python"])
    return configurations


def test_flat_python_settings_match_managed_selection(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        exported = root / "exported.json"
        environment = os.environ | {"RETICULATE_PYTHON": sys.executable}
        for managed in (
            {},
            {"packages": []},
            {"version": ">=3.12,<3.14"},
            {"resolution": "implicit"},
            {"packages": ["numpy", "pandas"], "version": "3.13", "resolution": "fixed"},
        ):
            expected = {"managed": {"resolution": "explicit", **managed}}
            for python in (managed, {"managed": managed}):
                selected.write_text(json.dumps({"python": python}), encoding="utf-8")
                for mode in ("--full", "--prune"):
                    result = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(selected),
                        mode,
                        "--format",
                        "json",
                        environment=environment,
                    )
                    assert result.returncode == 0 and not result.stderr, result
                    settings = json.loads(result.stdout)
                    assert settings["python"] == expected, settings["python"]
                    exported.write_text(result.stdout, encoding="utf-8")
                    again = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(exported),
                        mode,
                        "--format",
                        "json",
                        environment=environment,
                    )
                    assert again.returncode == 0 and again.stdout == result.stdout, (
                        again
                    )
            records.append(expected)
    return records


def test_flat_and_nested_python_settings_merge_across_layers(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        global_config = root / "console-home/config.yaml"
        project_config = root / ".agents/console/config.yaml"
        global_config.parent.mkdir(parents=True)
        project_config.parent.mkdir(parents=True)
        for global_nested in (False, True):
            global_python = {"packages": ["numpy"], "version": "3.13"}
            project_python = {"packages": ["pandas"], "resolution": "implicit"}
            if global_nested:
                global_python = {"managed": global_python}
            else:
                project_python = {"managed": project_python}
            global_config.write_text(json.dumps({"python": global_python}))
            project_config.write_text(json.dumps({"python": project_python}))
            result = resolve(
                binary,
                root,
                "--full",
                "--format",
                "json",
                "--default-config",
                "python.resolution=explicit",
                "-c",
                "python.managed.packages=[matplotlib]",
                "-c",
                'python.version=">=3.12,<3.14"',
                "-c",
                "python.managed.resolution=explicit",
                "-c",
                "python.resolution=fixed",
            )
            assert result.returncode == 0 and not result.stderr, result
            python = json.loads(result.stdout)["python"]
            assert python == {
                "managed": {
                    "packages": ["matplotlib"],
                    "version": ">=3.12,<3.14",
                    "resolution": "fixed",
                }
            }, python
            records.append({"global_nested": global_nested, "python": python})
    return records


def test_flat_python_settings_reject_mixed_selection_forms(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        config = root / "selected.json"
        for selector, selection in (
            ("existing", sys.executable),
            ("managed", {}),
            ("first_available", [{"managed": {}}]),
        ):
            for field, value in (
                ("packages", []),
                ("version", "3.13"),
                ("resolution", "explicit"),
            ):
                config.write_text(
                    json.dumps({"python": {selector: selection, field: value}})
                )
                result = resolve(binary, root, "--config-file", config.name)
                assert result.returncode == 1 and not result.stdout, result
                assert result.stderr == (
                    f"python: cannot combine {field} with {selector} in the same mapping\n"
                ), result
                records.append(
                    {"field": field, "selector": selector, "stderr": result.stderr}
                )
        for selector, selection in (
            ("existing", sys.executable),
            ("first_available", [{"managed": {}}]),
        ):
            config.write_text(json.dumps({"python": {selector: selection}}))
            result = resolve(
                binary, root, "--config-file", config.name, "-c", "python.packages=[]"
            )
            assert result.returncode == 1 and not result.stdout, result
            assert "python: expected exactly one" in result.stderr, result
            records.append({"layered_selector": selector, "stderr": result.stderr})
        # Validation still follows layering: a complete replacement can discard
        # an invalid selection without inventing precedence for its mixed forms.
        config.write_text(json.dumps({"python": {"managed": {}, "packages": []}}))
        result = resolve(
            binary,
            root,
            "--config-file",
            config.name,
            "--format",
            "json",
            "-c",
            "python=null",
            "-c",
            "python.packages=[]",
        )
        assert result.returncode == 0 and not result.stderr, result
        python = json.loads(result.stdout)["python"]
        assert python == {"managed": {"packages": [], "resolution": "explicit"}}, python
        records.append({"replaced_invalid_selection": python})
    return records


def test_managed_fallback_resolution_is_materialized(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        for name, existing in (
            ("existing", sys.executable),
            ("managed", str(root / "missing-python")),
        ):
            for managed in (
                {},
                {"packages": [], "version": ">=3.12,<3.14"},
                {"resolution": "implicit"},
                {"resolution": "fixed"},
            ):
                candidates = [{"existing": existing}, {"managed": managed}]
                selected.write_text(
                    json.dumps({"python": {"first_available": candidates}}),
                    encoding="utf-8",
                )
                result = resolve(
                    binary,
                    root,
                    "--config-file",
                    str(selected),
                    "--full",
                    "--format",
                    "json",
                )
                assert result.returncode == 0 and not result.stderr, result
                expected = {"resolution": "explicit", **managed}
                python = json.loads(result.stdout)["python"]
                assert python == {
                    "first_available": [candidates[0], {"managed": expected}]
                }, python
                records.append({"selected": name, "managed": expected})
    return records


def test_exports_regenerate_python_guidance_after_reselection(
    binary: Path,
) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        executable = root / Path(sys.executable).name
        selected = root / "selected.json"
        exported = root / "exported.json"
        environment = os.environ | {"PATH": ""}
        environment.pop("RETICULATE_PYTHON", None)
        for name, starts_existing, next_existing, guidance in (
            (
                "environment",
                True,
                False,
                "Declare dependencies with `requirements.python`",
            ),
            ("fallback_missing", True, False, "Import packages normally"),
            ("fallback_present", False, True, "Use installed packages"),
        ):
            for full in (False, True):
                for override, description in (
                    (None, "generated"),
                    ("User-supplied Python guidance.", "custom"),
                    ("", "empty"),
                ):
                    source = {
                        "languages": ["python"],
                        "sandbox": {"profile": "inherit_codex"},
                    }
                    launch_environment = environment.copy()
                    if name == "environment":
                        launch_environment["RETICULATE_PYTHON"] = sys.executable
                    else:
                        executable.unlink(missing_ok=True)
                        if starts_existing:
                            shutil.copy2(sys.executable, executable)
                        source["python"] = {
                            "first_available": [
                                {"existing": str(executable)},
                                {
                                    "managed": {
                                        "resolution": "implicit",
                                        "packages": [],
                                    }
                                },
                            ]
                        }
                    if override is not None:
                        source["tool"] = {
                            "parameters": {"python": {"description": override}}
                        }
                    selected.write_text(json.dumps(source), encoding="utf-8")
                    result = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(selected),
                        "--full" if full else "--prune",
                        "--format",
                        "json",
                        environment=launch_environment,
                    )
                    assert result.returncode == 0 and not result.stderr, result
                    exported.write_text(result.stdout, encoding="utf-8")
                    if name != "environment":
                        executable.unlink(missing_ok=True)
                        if next_existing:
                            shutil.copy2(sys.executable, executable)
                    with McpClient(
                        binary,
                        ("serve", "--config-file", str(exported)),
                        environment | {"MCP_CONSOLE_HOME": str(root / "console-home")},
                        root,
                        record_in_project=False,
                    ) as client:
                        client.initialize_and_list_tools()
                        tool = client.transcript[-1]["result"]["tools"][0]
                        actual = tool["inputSchema"]["properties"]["python"][
                            "description"
                        ]
                        if override is None:
                            assert guidance in actual, (name, full, actual)
                        else:
                            assert actual == override, (name, full, actual)
                        client.finish()
                    records.append(
                        {
                            "selection": name,
                            "full": full,
                            "description": description,
                        }
                    )
    return records


def test_broad_workspace_roots_preserve_selection_policy(binary: Path) -> Transcript:
    records = []
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / "home"
        project = home / "project"
        project.mkdir(parents=True)
        environment = os.environ | {"HOME": str(home)}
        for name, launch in (
            ("root", Path(home.anchor)),
            ("home", home),
            ("home_parent", root),
            ("project", project),
        ):
            for profile in ("workspace", {"inherit_codex": {"fallback": "workspace"}}):
                for full in (False, True):
                    result = resolve(
                        binary,
                        launch,
                        "--no-config",
                        "--format",
                        "json",
                        *("--full",) if full else (),
                        "-c",
                        "sandbox.profile=" + json.dumps(profile),
                        "-c",
                        "sandbox.filesystem.read_write=[.]",
                        environment=environment,
                    )
                    assert result.returncode == 0 and result.stderr == "", result
                    settings = json.loads(result.stdout)
                    assert settings["sandbox"]["profile"] == profile, settings
                    assert settings["sandbox"]["filesystem"]["read_write"] == ["."], (
                        settings
                    )
                    if full:
                        description = settings["tool"]["description"]
                        if profile == "workspace":
                            assert (
                                f"{MANAGED_TMPDIR_DESCRIPTION}, workspace,"
                                in description
                            ), description
                            assert json.dumps(str(launch)) in description, description
                        else:
                            assert "The sandbox base comes from" in description, (
                                description
                            )
                    records.append(
                        {
                            "launch": name,
                            "profile": profile,
                            "full": full,
                            "stderr": result.stderr,
                        }
                    )
    return records


def test_client_sandbox_inheritance_materializes_and_prunes(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        result = resolve(binary, root, "--no-config", "--full", "--format", "json")
        assert result.returncode == 0 and result.stderr == "", result
        assert "inherit_from_codex" not in json.loads(result.stdout)["sandbox"]
        selected = root / "config.json"
        profiles = (
            "inherit_codex",
            {"inherit_codex": {}},
            {"inherit_codex": {"fallback": "read_only"}},
            {"inherit_codex": {"fallback": "workspace"}},
        )
        for profile in profiles:
            result = resolve(
                binary,
                root,
                "--no-config",
                "--format",
                "json",
                "-c",
                "sandbox.profile=" + json.dumps(profile),
            )
            assert result.returncode == 0 and result.stderr == "", result
            enabled = json.loads(result.stdout)
            assert enabled == {"sandbox": {"profile": profile}}, enabled
            selected.write_text(json.dumps(enabled), encoding="utf-8")
            result = resolve(
                binary,
                root,
                "--config-file",
                str(selected),
                "--full",
                "--format",
                "json",
            )
            assert result.returncode == 0 and result.stderr == "", result
            full = json.loads(result.stdout)
            assert full["sandbox"]["profile"] == profile, full
            assert "network" not in full["sandbox"], full
            assert full["cache"] is None, full
            assert "Codex" in full["tool"]["description"]
            selected.write_text(result.stdout, encoding="utf-8")
            result = resolve(
                binary, root, "--config-file", str(selected), "--format", "json"
            )
            assert result.returncode == 0 and json.loads(result.stdout) == enabled, (
                result
            )
            result = resolve(
                binary,
                root,
                "--no-config",
                "--format",
                "json",
                "-c",
                "sandbox.profile=" + json.dumps(profile),
                "-c",
                "sandbox.network=restricted",
            )
            expected = {"sandbox": {"profile": profile, "network": "restricted"}}
            assert result.returncode == 0 and json.loads(result.stdout) == expected, (
                result
            )
            result = resolve(
                binary,
                root,
                "--no-config",
                "--format",
                "json",
                "-c",
                "sandbox.profile=" + json.dumps(profile),
                "-c",
                "cache=console",
            )
            assert result.returncode == 0 and json.loads(result.stdout) == {
                "sandbox": {"profile": profile},
                "cache": "managed",
            }, result
        for profile in (
            "codex",
            {"codex": {}},
            {"codex": {"fallback": "workspace"}},
            True,
            [],
            {},
            {"first_available": ["inherit_codex", "workspace"]},
            {"first_available": ["inherit_codex", "workspace"], "extra": True},
            {"workspace": {}},
            {"inherit_codex": True},
            {"inherit_codex": []},
            {"inherit_codex": {"fallback": "future"}},
            {"inherit_codex": {"fallback": "inherit_codex"}},
            {
                "inherit_codex": {
                    "fallback": {"inherit_codex": {"fallback": "workspace"}}
                }
            },
            {"inherit_codex": {"fallback": "workspace", "extra": True}},
            {"inherit_codex": {"fallback": "workspace"}, "extra": True},
        ):
            result = resolve(
                binary,
                root,
                "--no-config",
                "-c",
                "sandbox.profile=" + json.dumps(profile),
            )
            assert (
                result.returncode == 1
                and "profile" in result.stderr
                and not result.stdout
            ), result
        result = resolve(
            binary, root, "--no-config", "-c", "sandbox.inherit_from_codex=true"
        )
        assert (
            result.returncode == 1
            and "unknown field `inherit_from_codex`" in result.stderr
        ), result
    return [{"profiles": list(profiles)}]


def test_prunes_builtin_defaults_by_default(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        defaults = {
            "languages": ["r", "python", "sql"],
            "r": {"vanilla": False, "resolution": "implicit"},
            "python": None,
            "startup": None,
            "inherit_environment": True,
            "environment": {},
            "tool": {"parameters": {"timeout_ms": {"enabled": True}}},
        }
        selected = root / "defaults.json"
        selected.write_text(json.dumps(defaults), encoding="utf-8")
        for mode in ((), ("--no-sandbox",)):
            for selection in (
                ("--no-config",),
                ("--config-file", str(selected)),
                (
                    "-c",
                    "r.enabled=true",
                    "-c",
                    "python.enabled=true",
                    "-c",
                    "sql.enabled=true",
                ),
            ):
                for output in ((), ("--prune",)):
                    result = resolve(
                        binary, root, *selection, *mode, *output, "--format", "json"
                    )
                    assert result.returncode == 0 and result.stderr == "", result
                    assert json.loads(result.stdout) == {}, result.stdout
            yaml = resolve(binary, root, "--no-config", *mode, "--prune")
            assert yaml.returncode == 0 and yaml.stderr == "", yaml
            selected.write_text(yaml.stdout, encoding="utf-8")
            again = resolve(
                binary, root, "--config-file", str(selected), *mode, "--format", "json"
            )
            assert again.returncode == 0 and json.loads(again.stdout) == {}, again
            selected.write_text(json.dumps(defaults), encoding="utf-8")
    return [{"default_and_prune_match": True, "builtin_defaults": {}}]


def test_prunes_against_builtin_defaults_after_layering(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / "console-home"
        home.mkdir()
        (home / "config.yaml").write_text(
            json.dumps({"r": {"vanilla": True, "resolution": "fixed"}}),
            encoding="utf-8",
        )
        project = root / ".agents" / "console"
        project.mkdir(parents=True)
        (project / "config.yaml").write_text(
            json.dumps({"r": {"resolution": "implicit"}}), encoding="utf-8"
        )
        result = resolve(binary, root, "--format", "json", "-c", "r.packages=[]")
        assert result.returncode == 0 and result.stderr == "", result
        settings = json.loads(result.stdout)
        assert settings == {"r": {"vanilla": True, "packages": []}}, settings
        explicit = resolve(
            binary, root, "--prune", "--format", "json", "-c", "r.packages=[]"
        )
        assert explicit.returncode == 0 and json.loads(explicit.stdout) == settings
    return [settings]


def test_prunes_nested_values_without_losing_empty_overrides(
    binary: Path,
) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        result = resolve(
            binary,
            root,
            "--no-config",
            "--format",
            "json",
            "-c",
            "environment={EMPTY: ''}",
            "-c",
            "inherit_environment=false",
            "-c",
            "resolver.inherit_environment=true",
            "-c",
            "sandbox.filesystem={}",
            "-c",
            "python.managed.packages=[]",
        )
        assert result.returncode == 0 and result.stderr == "", result
        settings = json.loads(result.stdout)
        assert settings == {
            "environment": {"EMPTY": ""},
            "inherit_environment": False,
            "resolver": {"environment": {"EMPTY": ""}, "inherit_environment": True},
            "sandbox": {
                "filesystem": {
                    "read_only": [],
                    "read_write": [],
                    "deny": [],
                    "read_only_if_exists": [],
                    "deny_if_exists": [],
                }
            },
            "python": {"managed": {"packages": [], "resolution": "explicit"}},
        }, settings
        selected = root / "pruned.json"
        selected.write_text(result.stdout, encoding="utf-8")
        again = resolve(
            binary, root, "--config-file", str(selected), "--format", "json"
        )
        assert again.returncode == 0 and again.stderr == "", again
        assert json.loads(again.stdout) == settings
    return [settings]


def test_pruned_tool_settings_round_trip(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        selected.write_text(
            json.dumps(
                {
                    "languages": ["python"],
                    "tool": {
                        "instructions": "",
                        "parameters": {
                            "timeout_ms": {"enabled": False},
                            "python": {"description": ""},
                            "requirements": {
                                "parameters": {"action": {"description": "Choose."}}
                            },
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        full = resolve(
            binary, root, "--config-file", str(selected), "--full", "--format", "json"
        )
        assert full.returncode == 0 and full.stderr == "", full
        result = resolve(binary, root, "--config-file", str(selected), "--prune")
        assert result.returncode == 0 and result.stderr == "", result
        selected.write_text(result.stdout, encoding="utf-8")
        again = resolve(
            binary, root, "--config-file", str(selected), "--full", "--format", "json"
        )
        assert again.returncode == 0 and again.stderr == "", again
        assert json.loads(again.stdout) == json.loads(full.stdout)
        pruned = resolve(
            binary, root, "--config-file", str(selected), "--format", "json"
        )
        assert pruned.returncode == 0 and pruned.stderr == "", pruned
        settings = json.loads(pruned.stdout)
        assert settings["tool"]["instructions"] == ""
        fields = settings["tool"]["parameters"]
        assert fields["timeout_ms"] == {"enabled": False}
        assert fields["python"]["description"] == ""
        assert "cache" not in settings and "r" not in settings
        assert "r" not in fields and "sql" not in fields
    return [{"pruned_tool_round_trip": True, "empty_strings_preserved": True}]


def test_pruning_preserves_explicit_conditional_tool_prose(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        for mode in ((), ("--no-sandbox",)):
            original = resolve(
                binary, root, "--no-config", *mode, "--full", "--format", "json"
            )
            assert original.returncode == 0 and original.stderr == "", original
            defaults = json.loads(original.stdout)
            edited = json.loads(original.stdout)
            edited["tool"]["parameters"]["timeout_ms"]["enabled"] = False
            languages = {
                "languages": ["python"],
                "tool": {
                    "description": defaults["tool"]["description"],
                    "instructions": defaults["tool"]["instructions"],
                    "parameters": {
                        field: {
                            "description": defaults["tool"]["parameters"][field][
                                "description"
                            ]
                        }
                        for field in ("python", "stdin")
                    },
                },
            }
            cases = [("timeout", edited), ("languages", languages)]
            if not mode:
                cases.append(
                    ("permissions", defaults | {"sandbox": {"network": "enabled"}})
                )
            for name, source in cases:
                for output in ("yaml", "json"):
                    selected.write_text(json.dumps(source), encoding="utf-8")
                    expected = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(selected),
                        *mode,
                        "--full",
                        "--format",
                        "json",
                    )
                    assert expected.returncode == 0 and expected.stderr == "", expected
                    pruned = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(selected),
                        *mode,
                        "--prune",
                        "--format",
                        output,
                    )
                    assert pruned.returncode == 0 and pruned.stderr == "", pruned
                    selected.write_text(pruned.stdout, encoding="utf-8")
                    again = resolve(
                        binary,
                        root,
                        "--config-file",
                        str(selected),
                        *mode,
                        "--full",
                        "--format",
                        "json",
                    )
                    assert again.returncode == 0 and again.stderr == "", again
                    assert json.loads(again.stdout) == json.loads(expected.stdout), name
    return [{"explicit_tool_prose_preserved": ["timeout", "languages", "permissions"]}]


def test_rejects_conflicting_output_modes(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        result = resolve(binary, Path(temporary), "--full", "--prune")
        assert result.returncode == 2 and result.stdout == "", result
        assert "cannot be used with" in result.stderr, result
    return [{"conflicting_output_modes_rejected": True}]


def test_materializes_without_starting_runtimes(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        result = resolve(
            binary,
            root,
            "--no-config",
            "--full",
            "--format",
            "json",
            "-c",
            "languages=[python]",
            "-c",
            "r.executable=missing-R",
            "-c",
            "r.packages=[must-not-install]",
        )
        assert result.returncode == 0 and result.stderr == "", result
        settings = json.loads(result.stdout)
        assert settings["languages"] == ["python"]
        assert settings["r"]["executable"] == str(root / "missing-R")
        assert settings["r"]["packages"] == ["must-not-install"]
        assert settings["r"]["vanilla"] is False
        assert settings["r"]["resolution"] == "implicit"
        assert settings["cache"] == "managed"
        tool = settings["tool"]
        assert tool["description"] and tool["instructions"]
        fields = tool["parameters"]
        assert "r" not in fields and "sql" not in fields
        assert fields["timeout_ms"]["enabled"] is True
        assert fields["timeout_ms"]["description"]
        assert "integer" in fields["timeout_ms"]["schema"]["type"]
        assert fields["requirements"]["parameters"]["action"]["schema"]["enum"]
        assert not list(root.iterdir()), list(root.iterdir())
    return [{"complete_tool": True, "runtime_started": False, "files_created": False}]


def test_exports_round_trip_and_preserve_edits(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        original = resolve(
            binary, root, "--no-config", "--no-sandbox", "--full", "--format", "json"
        )
        assert original.returncode == 0, original
        settings = json.loads(original.stdout)
        description = settings["tool"]["description"]
        settings["tool"]["instructions"] = "Find this workbench."
        parameters = settings["tool"]["parameters"]
        parameters["timeout_ms"]["enabled"] = False
        parameters["python"]["description"] = ""
        parameters["requirements"]["parameters"]["action"]["description"] = (
            "Choose an action."
        )
        selected = root / "selected.json"
        selected.write_text(json.dumps(settings), encoding="utf-8")
        home = root / "console-home"
        home.mkdir()
        (home / "config.yaml").write_text(
            "unknown: must-not-rediscover\n", encoding="utf-8"
        )
        exported = resolve(
            binary, root, "--config-file", str(selected), "--no-sandbox", "--full"
        )
        assert exported.returncode == 0 and exported.stderr == "", exported
        assert "parameters:" in exported.stdout, exported.stdout
        yaml = root / "selected.yaml"
        yaml.write_text(exported.stdout, encoding="utf-8")
        again = resolve(
            binary,
            root,
            "--config-file",
            str(yaml),
            "--no-sandbox",
            "--full",
            "--format",
            "json",
        )
        assert again.returncode == 0 and again.stderr == "", again
        assert json.loads(again.stdout) == settings
        with McpClient(
            binary,
            ("serve", "--no-sandbox", "--config-file", str(yaml)),
            current_directory=root,
            environment=os.environ | {"MCP_CONSOLE_HOME": str(home)},
        ) as client:
            client.initialize_and_list_tools()
            initialized = client.transcript[0]["result"]
            listed = client.transcript[-1]["result"]
            assert initialized["instructions"] == "Find this workbench."
            advertised = listed["tools"][0]
            assert advertised["description"] == description
            properties = advertised["inputSchema"]["properties"]
            assert "timeout_ms" not in properties
            assert properties["python"]["description"] == ""
            assert (
                properties["requirements"]["properties"]["action"]["description"]
                == "Choose an action."
            )
            hidden = client.send(timeout_ms=0)
            assert hidden["isError"], hidden
            transcript = client.finish()
    return transcript


def test_rejects_edits_to_parameter_types(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        result = resolve(binary, root, "--no-config", "--full", "--format", "json")
        assert result.returncode == 0, result
        settings = json.loads(result.stdout)
        settings["tool"]["parameters"]["timeout_ms"]["schema"]["type"] = "string"
        selected = root / "selected.json"
        selected.write_text(json.dumps(settings), encoding="utf-8")
        result = resolve(binary, root, "--config-file", str(selected))
        assert result.returncode == 1 and result.stdout == "", result
        assert "tool.parameters.timeout_ms.schema" in result.stderr
        assert "read-only" in result.stderr
    return [{"schema_edits_rejected": True}]


@requires(NON_UTF8_FILENAMES)
def test_non_utf8_executable_paths_return_errors(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        native = Path(os.fsdecode(os.fsencode(root) + b"/native-\xff"))
        native.mkdir()
        shutil.copy2(sys.executable, native / "relative-python")
        audit = []
        for parameter, path in (
            ("python.existing", "relative-python"),
            ("r.executable", "relative-R"),
        ):
            result = resolve(binary, native, "--no-config", "-c", f"{parameter}={path}")
            assert result.returncode == 1 and result.stdout == "", result
            assert f"cannot export {parameter}" in result.stderr, result
            assert "UTF-8" in result.stderr, result
            audit.append(
                {
                    "parameter": parameter,
                    "exit_code": result.returncode,
                    "stderr": result.stderr,
                }
            )
    return audit


def test_python_fallback_policies_survive_export(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        venv = root / "selected-venv"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", venv],
            check=True,
            capture_output=True,
        )
        fallback = {"existing": sys.executable}
        managed = {"managed": {"packages": [], "resolution": "fixed"}}
        choices = {
            "existing": {
                "first_available": [{"existing": venv.name}, fallback, managed]
            },
            "active_venv": {"first_available": ["active_venv", fallback, managed]},
        }
        selected = root / "selected.json"
        exported = root / "exported.json"
        audit = []
        for name, policy in choices.items():
            selected.write_text(
                json.dumps(
                    {
                        "python": policy,
                        "languages": ["python"],
                        "r": {"packages": [], "resolution": "disabled"},
                    }
                ),
                encoding="utf-8",
            )
            result = resolve(
                binary,
                root,
                "--config-file",
                str(selected),
                "--no-sandbox",
                "--format",
                "json",
                environment=os.environ | {"VIRTUAL_ENV": str(venv)},
            )
            assert result.returncode == 0 and result.stderr == "", result
            settings = json.loads(result.stdout)
            assert settings["python"] == policy, settings["python"]
            exported.write_text(result.stdout, encoding="utf-8")
            retired = root / "retired-venv"
            venv.rename(retired)
            environment = dict(os.environ)
            environment.pop("VIRTUAL_ENV", None)
            environment["MCP_CONSOLE_HOME"] = str(root / "console-home")
            try:
                with McpClient(
                    binary,
                    ("serve", "--no-sandbox", "--config-file", str(exported)),
                    environment=environment,
                    current_directory=root,
                ) as client:
                    client.initialize_and_list_tools()
                    client.expect(
                        "fallback interpreter selected\n",
                        # fmt: python
                        python=code("""
                            import sys
                            from pathlib import Path

                            assert Path(sys.prefix) != Path.cwd() / "selected-venv"
                            assert Path(sys.prefix) != Path.cwd() / "retired-venv"
                            print("fallback interpreter selected")
                            """),
                    )
                    client.finish()
            finally:
                retired.rename(venv)
            audit.append(
                {"choice": name, "policy_preserved": True, "fallback_launched": True}
            )
    return audit


@requires(POSIX)
def test_permission_and_environment_exports_round_trip(binary: Path) -> Transcript:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        selected = root / "selected.json"
        for source in ({}, *CONFIGURATION_EXAMPLES.values()):
            source = source | {
                "environment": {
                    "UNCHANGED": "",
                    "LAYER": "worker",
                    "case_sensitive": "lower",
                    "CASE_SENSITIVE": "upper",
                },
                "resolver": {"environment": {"LAYER": "resolver"}},
            }
            selected.write_text(json.dumps(source), encoding="utf-8")
            first = resolve(
                binary,
                root,
                "--config-file",
                str(selected),
                "--full",
                "--format",
                "json",
            )
            assert first.returncode == 0 and first.stderr == "", first
            settings = json.loads(first.stdout)
            assert settings["environment"] == source["environment"]
            assert settings["resolver"]["environment"] == {
                "UNCHANGED": "",
                "LAYER": "resolver",
                "case_sensitive": "lower",
                "CASE_SENSITIVE": "upper",
            }
            if "filesystem" in source.get("sandbox", {}):
                assert (
                    settings["sandbox"]["filesystem"]
                    == {
                        "read_only": [],
                        "read_write": [],
                        "deny": [],
                        "read_only_if_exists": [],
                        "deny_if_exists": [],
                    }
                    | source["sandbox"]["filesystem"]
                )
            if source.get("sandbox", {}).get("profile") == "workspace":
                assert settings["sandbox"]["profile"] == "workspace", settings
                description = settings["tool"]["description"]
                assert "workspace" in description, description
            assert settings["sandbox"]["tempdir"] == source.get("sandbox", {}).get(
                "tempdir", "managed"
            ), settings
            selected.write_text(first.stdout, encoding="utf-8")
            again = resolve(
                binary,
                root,
                "--config-file",
                str(selected),
                "--full",
                "--format",
                "json",
            )
            assert again.returncode == 0 and again.stderr == "", again
            assert json.loads(again.stdout) == settings
    return [
        {
            "permission_round_trips": ["defaults", *CONFIGURATION_EXAMPLES],
            "environment_preserved": True,
        }
    ]


if __name__ == "__main__":
    run_this_suite(__file__)
