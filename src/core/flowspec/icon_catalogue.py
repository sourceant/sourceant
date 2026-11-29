"""Icon libraries a Flowspec look can name, as ``library:icon``."""

from __future__ import annotations

import difflib
import gzip
import json
import re
from functools import cache
from importlib import import_module
from pathlib import Path

LIBRARIES = ("solar", "lucide", "tabler", "logos")
NAME = re.compile(r"^([a-z0-9]+):([a-z0-9]+(?:-[a-z0-9]+)*)$")


@cache
def _library(prefix: str) -> dict:
    relative = f"icons/{prefix}.json.gz"
    path = Path(__file__).parent / relative
    if path.is_file():
        raw = path.read_bytes()
    else:
        # A compiled build ships data files inside the package, not beside it.
        resources = import_module("src._compiled_resources").resources()
        raw = resources[f"core/flowspec/{relative}"]
    return json.loads(gzip.decompress(raw))


def libraries() -> list[dict]:
    return [
        {
            "library": prefix,
            "title": data["title"],
            "license": data["license"],
            "author": data["author"],
            "icons": len(data["icons"]),
        }
        for prefix in LIBRARIES
        for data in [_library(prefix)]
    ]


def resolve(name: str) -> dict | None:
    """The drawing for ``library:icon``, or None when there is no such icon."""
    match = NAME.match(name or "")
    if not match or match.group(1) not in LIBRARIES:
        return None
    data = _library(match.group(1))
    icon = match.group(2)
    icon = data["aliases"].get(icon, icon)
    found = data["icons"].get(icon)
    if found is None:
        return None
    return {
        "body": found["body"],
        "width": found.get("width", data["width"]),
        "height": found.get("height", data["height"]),
        "left": found.get("left", 0),
        "top": found.get("top", 0),
    }


STYLE_WORDS = {"bold", "duotone", "linear", "filled"}


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[^a-z0-9]+", text.lower()) if word]


def search(query: str, library: str | None = None, limit: int = 40) -> list[str]:
    """Icon names whose words match the query, best first.

    A name matches when at least one word of the query starts one of its
    words. Names matching more of the query rank first, then whole words over
    prefixes, then fewer extra words, so "key" finds a key before a keyboard
    and "insurance shield" still finds a shield.
    """
    words = _words(query)
    if not words:
        return []
    chosen = [library] if library else list(LIBRARIES)
    scored: list[tuple[tuple, str]] = []
    for prefix in chosen:
        if prefix not in LIBRARIES:
            continue
        for icon in _library(prefix)["icons"]:
            parts = _words(icon)
            extra = len([part for part in parts if part not in STYLE_WORDS])
            exact = sum(word in parts for word in words)
            starts = sum(any(part.startswith(word) for part in parts) for word in words)
            if not starts:
                continue
            scored.append(
                (
                    (
                        -starts,
                        -exact,
                        extra - starts,
                        LIBRARIES.index(prefix),
                        "linear" in parts,
                        icon,
                    ),
                    f"{prefix}:{icon}",
                )
            )
    scored.sort()
    return [name for _, name in scored[:limit]]


def closest(name: str, limit: int = 3) -> list[str]:
    """Names to suggest when ``name`` does not exist."""
    match = re.match(r"^([a-z0-9]+):(.+)$", name or "")
    library, icon = (match.group(1), match.group(2)) if match else (None, name or "")
    chosen = [library] if library in LIBRARIES else list(LIBRARIES)
    names = [
        f"{prefix}:{one}" for prefix in chosen for one in _library(prefix)["icons"]
    ]
    wanted = f"{chosen[0]}:{icon}" if len(chosen) == 1 else icon
    pool = names if len(chosen) == 1 else [one.split(":", 1)[1] for one in names]
    found = difflib.get_close_matches(wanted, pool, n=limit, cutoff=0.6)
    if len(chosen) == 1:
        return found
    return [one for match in found for one in names if one.endswith(":" + match)][
        :limit
    ]
