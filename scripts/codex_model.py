#!/usr/bin/env python3
"""Resolve a Codex model family from the local catalog."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys


FALLBACK_VERSION = "6.2"


def read_models(path: Path) -> list:
    catalog = json.loads(path.read_text(encoding="utf-8"))
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list):
        raise ValueError("expected a models list")
    return models


def newest_model(family: str, models: list) -> str | None:
    pattern = re.compile(rf"gpt-([0-9]+(?:\.[0-9]+)*)-{re.escape(family)}")
    newest_version = ()
    newest_slug = None
    for model in models:
        if not isinstance(model, dict) or model.get("visibility") != "list":
            continue

        slug = model.get("slug")
        match = pattern.fullmatch(slug) if isinstance(slug, str) else None
        levels = model.get("supported_reasoning_levels")
        if not match or not isinstance(levels, list):
            continue
        if not any(
            isinstance(level, dict) and level.get("effort") == "high"
            for level in levels
        ):
            continue

        try:
            version = tuple(map(int, match[1].split(".")))
        except ValueError:
            continue
        if version > newest_version:
            newest_version, newest_slug = version, slug
    return newest_slug


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("family")
    family = parser.parse_args().family
    if not re.fullmatch(r"[a-z0-9]+", family, re.ASCII | re.IGNORECASE):
        parser.error("family must contain only ASCII letters and digits")
    family = family.lower()

    path = Path(os.environ.get("CODEX_HOME") or "~/.codex") / "models_cache.json"
    try:
        path = path.expanduser()
        models = read_models(path)
    except FileNotFoundError:
        reason = "missing"
    except (ValueError, RecursionError):
        reason = "invalid JSON"
    except (OSError, RuntimeError):
        reason = "unreadable"
    else:
        slug = newest_model(family, models)
        if slug is None:
            raise SystemExit(
                f"error: no listed Codex {family} model supporting high effort in {path}"
            )
        print(slug)
        return

    message = f"Codex catalog {path} is {reason}"
    if family not in ("sol", "astra"):
        raise SystemExit(f"error: {message}")
    slug = f"gpt-{FALLBACK_VERSION}-{family}"
    print(f"warning: using {slug} because {message}", file=sys.stderr)
    print(slug)


if __name__ == "__main__":
    main()
