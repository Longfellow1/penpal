"""Packaging and distribution contracts: what PyPI, uvx and the MCP Registry see.

These checks read the repository files; none of them builds, installs or publishes anything.
The build job in .github/workflows/package.yml covers the real sdist/wheel round trip.
"""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

import penpal

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
PROJECT = PYPROJECT["project"]
SERVER_JSON = ROOT / "server.json"
MCP_NAME = "io.github.Longfellow1/penpal"


def _requirement_name(requirement: str) -> str:
    return re.split(r"[\s<>=!~;\[(]", requirement, maxsplit=1)[0].lower().replace("_", "-")


def _requirements() -> dict[str, str]:
    return {_requirement_name(item): item for item in PROJECT["dependencies"]}


# B3: MCP clients start a PyPI server by package name (`uvx penpal-mcp`).
def test_package_ships_a_penpal_mcp_command_that_starts_the_server():
    assert PROJECT["name"] == "penpal-mcp"
    assert PROJECT["scripts"]["penpal-mcp"] == "penpal.cli:mcp_serve_main"


def test_penpal_mcp_command_runs_mcp_serve(monkeypatch):
    import penpal.cli as cli

    seen: dict[str, object] = {}

    def fake_main(*, args, prog_name):
        seen["args"], seen["prog_name"] = args, prog_name

    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(cli.sys, "argv", ["penpal-mcp", "--help"])
    cli.mcp_serve_main()
    assert seen == {"args": ["mcp", "serve", "--help"], "prog_name": "penpal-mcp"}


# B4: PyPI page and Registry ownership check.
def test_pypi_metadata_is_complete():
    assert PROJECT["readme"] == "README.en.md"
    assert PROJECT["license"] == "Apache-2.0"
    assert PROJECT["license-files"] == ["LICENSE"]
    classifiers = set(PROJECT["classifiers"])
    assert "Operating System :: MacOS" in classifiers
    for minor in ("3.11", "3.12", "3.13"):
        assert f"Programming Language :: Python :: {minor}" in classifiers
    # PEP 639 license expressions need setuptools 77.
    assert any(req.replace(" ", "").startswith("setuptools>=77") for req in PYPROJECT["build-system"]["requires"])


def test_version_has_one_source():
    assert "version" not in PROJECT
    assert "version" in PROJECT["dynamic"]
    assert PYPROJECT["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "penpal.__version__"}


def test_pypi_readme_carries_registry_name_and_only_absolute_links():
    readme = (ROOT / "README.en.md").read_text(encoding="utf-8")
    assert f"mcp-name: {MCP_NAME}" in readme
    # PyPI renders README.en.md without the repository, so relative links and images break there.
    targets = re.findall(r"\]\(([^)\s]+)", readme) + re.findall(r'(?:src|srcset)="([^"]+)"', readme)
    relative = [t for t in targets if not t.startswith(("https://", "http://", "#", "mailto:"))]
    assert relative == []


# server.json is what the Official MCP Registry reads.
def test_server_json_matches_the_package():
    data = json.loads(SERVER_JSON.read_text(encoding="utf-8"))
    assert data["$schema"].startswith("https://static.modelcontextprotocol.io/schemas/")
    assert data["name"] == MCP_NAME
    assert 1 <= len(data["description"]) <= 100
    assert data["version"] == penpal.__version__
    assert data["repository"] == {"url": "https://github.com/Longfellow1/penpal", "source": "github"}
    (package,) = data["packages"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == PROJECT["name"]
    # H8: an exact pin, so the MCP server and the daemon come from the same release.
    assert package["version"] == penpal.__version__
    assert package["transport"] == {"type": "stdio"}
    env = {item["name"]: item for item in package["environmentVariables"]}
    assert env["PENPAL_TOKEN"]["isSecret"] is True
    assert env["PENPAL_TOKEN"]["isRequired"] is True
    assert env["PENPAL_CLIENT"]["isRequired"] is True
    assert env["PENPAL_CLIENT"].get("isSecret", False) is False


# M20: declare what the code imports, at the versions the MCP SDK needs.
def test_runtime_dependencies_are_declared_at_working_floors():
    reqs = _requirements()
    assert "anyio" in reqs
    assert reqs["pydantic"].replace(" ", "") == "pydantic>=2.11"
    assert reqs["mcp"].split("#")[0].replace(" ", "") == "mcp>=1.30,<1.31"


# M21: a plain `pip install penpal-mcp` on a Mac must be able to capture.
def test_pyobjc_comes_with_a_plain_install_on_macos_only():
    reqs = _requirements()
    for name in (
        "pyobjc-framework-cocoa", "pyobjc-framework-webkit", "pyobjc-framework-applicationservices",
        "pyobjc-framework-quartz", "pyobjc-framework-vision",
    ):
        assert name in reqs, name
        assert reqs[name].replace(" ", "").endswith(';sys_platform=="darwin"'), reqs[name]
    # Older install instructions still name the extra.
    assert "macos" in PROJECT["optional-dependencies"]


@pytest.mark.parametrize("module, code", [
    ("penpal.capabilities.builtin.appkit_runtime", "missing_appkit"),
    ("penpal.capabilities.builtin.accessibility_permission", "missing_ax"),
])
def test_missing_macos_bridge_hint_names_install_commands(monkeypatch, module, code):
    import builtins
    import importlib

    mod = importlib.import_module(module)
    cls = next(v for v in vars(mod).values() if isinstance(v, type) and getattr(v, "error_codes", None))
    real_import = builtins.__import__

    def no_pyobjc(name, *args, **kwargs):
        if name in {"AppKit", "ApplicationServices"}:
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_pyobjc)
    check = cls()._probe()
    assert check.code == code
    assert "brew reinstall longfellow1/penpal/penpal" in check.hint
    assert "penpal-mcp[macos]" in check.hint
    assert "make install" not in check.hint


# M25
def test_security_policy_names_the_real_version_line():
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "2.0.x" not in text and "1.0.x" not in text and "v2.1" not in text
    major_minor = ".".join(penpal.__version__.split(".")[:2])
    assert f"{major_minor}.x" in text


# L22: clients see Penpal's version, not the MCP SDK's.
def test_server_reports_penpal_version():
    from penpal.mcp.server import build_server

    options = build_server()._mcp_server.create_initialization_options()
    assert options.server_name == "penpal"
    assert options.server_version == penpal.__version__


# M26: Homebrew (`install init`) and dev installs start from the same privacy policies.
def test_generated_default_config_has_the_repository_policies():
    from penpal.config import _DEFAULT_USER_CONFIG

    generated = tomllib.loads(_DEFAULT_USER_CONFIG).get("policies", [])
    repo = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["policies"]
    assert generated == repo
    assert {"scope_type": "app", "scope_value": "Terminal", "mode": "metadata-only"} in generated


# H10: the tap formula installs with `pip --no-deps`, so missing resources fail silently.
def _formula_checker():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_formula_deps", ROOT / "scripts" / "check_formula_deps.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _formula(*names: str) -> str:
    blocks = "".join(f'  resource "{name}" do\n    url "https://example.invalid/{name}.tar.gz"\n  end\n\n' for name in names)
    return f'class Penpal < Formula\n  include Language::Python::Virtualenv\n\n{blocks}end\n'


def test_formula_check_names_dependencies_the_formula_lacks():
    checker = _formula_checker()
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    # The resources of the 0.4.1 formula that matter here: everything but zstandard and PyYAML.
    formula = _formula(
        "click", "rich", "pydantic", "mcp", "anyio", "pyobjc-framework-Cocoa", "pyobjc-framework-WebKit",
        "pyobjc-framework-ApplicationServices", "pyobjc-framework-Quartz", "pyobjc-framework-Vision",
    )
    assert checker.missing(pyproject, formula) == ["pyyaml", "zstandard"]
    assert checker.missing(pyproject, formula + _formula("zstandard", "PyYAML")) == []


def test_formula_check_ignores_extras_and_non_mac_markers():
    checker = _formula_checker()
    pyproject = (
        '[project]\nname = "x"\ndependencies = [\n'
        '  "click>=8",\n  \'pyobjc-core; sys_platform == "darwin"\',\n  \'pywin32; sys_platform == "win32"\',\n]\n'
        '[project.optional-dependencies]\ndev = ["pytest"]\n'
    )
    assert checker.required_names(pyproject) == {"click", "pyobjc-core"}
