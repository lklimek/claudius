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


def newest_model(family: str) -> str | None:
    try:
        codex_home = os.environ.get("CODEX_HOME")
        root = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
        catalog = json.loads((root / "models_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None

    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list):
        return None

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

    slug = newest_model(family)
    if slug is None:
        slug = f"gpt-{FALLBACK_VERSION}-{family}"
        print(
            f"warning: Codex catalog has no usable {family} model with high effort; using {slug}",
            file=sys.stderr,
        )
    print(slug)


if __name__ == "__main__":
    main()
