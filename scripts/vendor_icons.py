"""Rebuild the icon catalogue that Flowspec looks can name.

Each library is fetched from the npm registry at a pinned version, trimmed to
the styles worth offering, and written as one gzip file of
``{"prefix", "width", "height", "license", "icons": {name: {"body", ...}}}``.

    python scripts/vendor_icons.py
"""

from __future__ import annotations

import gzip
import io
import json
import re
import tarfile
import urllib.request
from pathlib import Path

DESTINATION = Path(__file__).resolve().parents[1] / "src/core/flowspec/icons"

LIBRARIES = {
    # name: (version, keep)
    "solar": ("1.2.17", re.compile(r"-(bold-duotone|linear)$")),
    "lucide": ("1.2.161", None),
    "tabler": ("1.2.47", re.compile(r"^(?!.*-filled$)")),
    "logos": ("1.2.21", None),
}


def fetch(name: str, version: str) -> dict:
    url = f"https://registry.npmjs.org/@iconify-json/{name}/-/{name}-{version}.tgz"
    with urllib.request.urlopen(url, timeout=120) as response:
        archive = tarfile.open(fileobj=io.BytesIO(response.read()), mode="r:gz")
    icons, info = (
        archive.extractfile(f"package/{file}") for file in ("icons.json", "info.json")
    )
    if icons is None or info is None:
        raise RuntimeError(f"{url} has no icons.json or info.json")
    return {**json.load(icons), "info": json.load(info)}


def trim(data: dict, keep: re.Pattern | None) -> dict:
    width, height = data.get("width", 16), data.get("height", 16)
    icons = {}
    for name, icon in sorted(data["icons"].items()):
        if keep is not None and not keep.search(name):
            continue
        entry = {"body": icon["body"]}
        if icon.get("width", width) != width:
            entry["width"] = icon["width"]
        if icon.get("height", height) != height:
            entry["height"] = icon["height"]
        if icon.get("left") or icon.get("top"):
            entry["left"], entry["top"] = icon.get("left", 0), icon.get("top", 0)
        icons[name] = entry
    aliases = {
        alias: target["parent"]
        for alias, target in sorted(data.get("aliases", {}).items())
        if target.get("parent") in icons and len(target) == 1
    }
    info = data.get("info", {})
    return {
        "prefix": data["prefix"],
        "title": info.get("name", data["prefix"]),
        "license": (info.get("license") or {}).get("title", ""),
        "author": (info.get("author") or {}).get("name", ""),
        "width": width,
        "height": height,
        "icons": icons,
        "aliases": aliases,
    }


def main() -> None:
    DESTINATION.mkdir(parents=True, exist_ok=True)
    for name, (version, keep) in LIBRARIES.items():
        catalogue = trim(fetch(name, version), keep)
        catalogue["version"] = version
        raw = json.dumps(catalogue, separators=(",", ":"), sort_keys=True).encode()
        path = DESTINATION / f"{name}.json.gz"
        path.write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))
        print(
            f"{name}: {len(catalogue['icons'])} icons, {path.stat().st_size // 1024} KB"
        )


if __name__ == "__main__":
    main()
