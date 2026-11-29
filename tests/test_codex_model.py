"""CLI contracts for Codex model resolution with isolated catalogs."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex_model.py"


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    codex_home = tmp_path / "custom-codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path))
    return codex_home / "models_cache.json"


def model(slug, visibility="list", effort="high"):
    return {
        "slug": slug,
        "visibility": visibility,
        "supported_reasoning_levels": [{"effort": effort}],
    }


def resolve(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True
    )


@pytest.mark.parametrize(
    ("family", "expected"), [("sol", "gpt-6.10-sol"), ("astra", "gpt-6.3-astra")]
)
def test_selects_newest_eligible_model(catalog, family, expected):
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    None,
                    model("gpt-6.9-sol"),
                    model("gpt-6.10-sol"),
                    model("gpt-6-sol"),
                    model("gpt-5.6-sol"),
                    model("gpt-6-astra"),
                    model("gpt-6.3-astra"),
                    model("gpt-6.1-astra"),
                    model("gpt-7.0-sol", visibility="hide"),
                    model("gpt-7.0-astra", effort="xhigh"),
                    model("gpt-8.0-sol-preview"),
                    model("gpt-9.0-sol") | {"supported_reasoning_levels": "high"},
                ]
            }
        )
    )

    result = resolve(family)

    assert result.returncode == 0
    assert result.stdout == f"{expected}\n"
    assert result.stderr == ""


def test_uses_default_home_without_codex_home(catalog, tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME")
    default_catalog = tmp_path / ".codex" / catalog.name
    default_catalog.parent.mkdir()
    default_catalog.write_text(json.dumps({"models": [model("gpt-12-sol")]}))

    result = resolve("sol")

    assert result.returncode == 0
    assert result.stdout == "gpt-12-sol\n"
    assert result.stderr == ""


@pytest.mark.parametrize("family", ["terra", "TERRA"])
def test_accepts_arbitrary_families_case_insensitively(catalog, family):
    catalog.write_text(json.dumps({"models": [model("gpt-8-terra")]}))

    result = resolve(family)

    assert result.returncode == 0
    assert result.stdout == "gpt-8-terra\n"
    assert result.stderr == ""


@pytest.mark.parametrize("family", ["sol", "astra"])
@pytest.mark.parametrize(
    "content",
    [None, b"\xff", b"not JSON", b"[]", b'{"models": null}', b'{"models": []}'],
)
def test_falls_back_with_warning(catalog, family, content):
    if content is not None:
        catalog.write_bytes(content)

    result = resolve(family)

    assert result.returncode == 0
    assert result.stdout.startswith("gpt-")
    assert result.stdout.endswith(f"-{family}\n")
    assert "warning" in result.stderr.lower()
    assert result.stdout.strip() in result.stderr


@pytest.mark.parametrize("args", [(), ("",), ("terra.*",), ("K",), ("sol", "astra")])
def test_rejects_invalid_usage(catalog, args):
    result = resolve(*args)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "usage" in result.stderr
