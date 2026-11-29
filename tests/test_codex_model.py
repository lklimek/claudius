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


@pytest.mark.parametrize(
    ("family", "models"),
    [
        ("sol", []),
        ("luna", [model("gpt-6-luna", effort="medium")]),
        ("astar", [model("gpt-6-astra")]),
    ],
)
def test_fails_without_eligible_model(catalog, family, models):
    catalog.write_text(json.dumps({"models": models}))

    result = resolve(family)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        f"error: no listed Codex {family} model supporting high effort in {catalog}\n"
    )


@pytest.fixture(
    params=[
        (None, "missing"),
        (None, "unreadable"),
        (b"\xff", "invalid JSON"),
        (b"not JSON", "invalid JSON"),
        (b"[]", "invalid JSON"),
        (b'{"models": null}', "invalid JSON"),
    ]
)
def unavailable_catalog(catalog, request):
    content, reason = request.param
    if reason == "unreadable":
        catalog.mkdir()
    elif content is not None:
        catalog.write_bytes(content)
    return catalog, reason


@pytest.mark.parametrize("family", ["sol", "astra"])
def test_falls_back_with_warning(unavailable_catalog, family):
    catalog, reason = unavailable_catalog

    result = resolve(family)

    assert result.returncode == 0
    assert result.stdout.startswith("gpt-")
    assert result.stdout.endswith(f"-{family}\n")
    assert result.stderr.startswith("warning: ")
    assert reason in result.stderr
    assert str(catalog) in result.stderr
    assert result.stdout.strip() in result.stderr


def test_requires_available_catalog_for_other_families(unavailable_catalog):
    catalog, reason = unavailable_catalog

    result = resolve("luna")

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("error: ")
    assert reason in result.stderr
    assert str(catalog) in result.stderr


@pytest.mark.parametrize("args", [(), ("",), ("terra.*",), ("K",), ("sol", "astra")])
def test_rejects_invalid_usage(catalog, args):
    result = resolve(*args)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "usage" in result.stderr
