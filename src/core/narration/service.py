"""Narrating an approved spec: its script written once, voiced once, then kept.

Stored artifacts cannot be overwritten, so progress is recorded as markers
beside the clips: one when narration starts, one if it fails, and the manifest
listing every clip only once every clip is stored. A manifest is therefore
never partial.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
from dataclasses import dataclass
from typing import Any, BinaryIO

from src.config.paths import ensure_data_dir
from src.core.scope import Scope
from src.core.services import service_registry
from src.core.storage import (
    ArtifactKey,
    ArtifactStore,
    ArtifactWrite,
    FileSystemArtifactStore,
)
from src.utils.logger import logger

from . import script
from .voices import Voice, VoiceError

NAMESPACE = "narration"
MANIFEST = "application/json"
# A run that has not finished in this long died with its worker.
ABANDONED_AFTER = 30 * 60


def artifacts() -> ArtifactStore:
    """The deployment's store, or one in the data folder on a machine without one."""
    try:
        return service_registry.resolve(ArtifactStore)
    except LookupError:
        return FileSystemArtifactStore(ensure_data_dir() / "artifacts")


@dataclass(frozen=True)
class Narration:
    spec: str
    revision: str
    voice: str

    @property
    def version(self) -> str:
        return f"{self.revision[:16]}-{hashlib.sha256(self.voice.encode()).hexdigest()[:8]}"

    def key(self, scope: Scope, suffix: str = "") -> ArtifactKey:
        return ArtifactKey(scope, NAMESPACE, self.spec, self.version + suffix)


def _put(
    store: ArtifactStore, key: ArtifactKey, content: bytes, media_type: str
) -> None:
    store.put(ArtifactWrite(key=key, media_type=media_type), io.BytesIO(content))


def _read(store: ArtifactStore, key: ArtifactKey) -> dict | None:
    if store.get(key) is None:
        return None
    with store.open(key) as handle:
        return json.loads(handle.read())


def status(store: ArtifactStore, scope: Scope, narration: Narration) -> dict[str, Any]:
    """Where narrating this revision in this voice has got to."""
    ready = _read(store, narration.key(scope))
    if ready is not None:
        return {"state": "ready", **ready}
    failed = _read(store, narration.key(scope, ".failed"))
    if failed is not None:
        return {
            "state": "failed",
            "error": failed.get("error", ""),
            "voice": narration.voice,
        }
    started = _read(store, narration.key(scope, ".started"))
    if started is not None:
        if _abandoned(started):
            return {
                "state": "failed",
                "error": "Narration stopped before it finished",
                "voice": narration.voice,
            }
        return {"state": "running", "voice": narration.voice}
    return {"state": "none", "voice": narration.voice}


def _abandoned(started: dict) -> bool:
    return time.time() - started.get("at", 0) > ABANDONED_AFTER


def start(store: ArtifactStore, scope: Scope, narration: Narration) -> bool:
    """Mark narration as started. False when it already is, or is done."""
    if status(store, scope, narration)["state"] in ("running", "ready"):
        return False
    store.delete(narration.key(scope, ".failed"))
    started = _read(store, narration.key(scope, ".started"))
    if started is not None and _abandoned(started):
        store.delete(narration.key(scope, ".started"))
    try:
        _put(
            store,
            narration.key(scope, ".started"),
            json.dumps({"at": time.time()}).encode(),
            MANIFEST,
        )
    except FileExistsError:
        return False
    return True


def clip(
    store: ArtifactStore, scope: Scope, narration: Narration, name: str
) -> tuple[BinaryIO, str] | None:
    """One stored line, by the clip name its manifest gives."""
    ready = _read(store, narration.key(scope))
    named = {
        line["clip"]
        for lines in (ready or {}).get("runs", {}).values()
        for line in lines
    }
    if name not in named:
        return None
    key = narration.key(scope, f".{name}")
    found = store.get(key)
    if found is None:
        return None
    return store.open(key), found.media_type


def narrate(
    store: ArtifactStore,
    scope: Scope,
    narration: Narration,
    compiled: dict,
    model,
    voice: Voice,
) -> dict:
    """Write and voice every scenario of the spec, then record the manifest.

    Any failure is recorded so the person sees why, and clears the way to try
    again; clips already stored are reused by the next attempt.
    """
    try:
        runs: dict[str, list[dict[str, Any]]] = {}
        for run in compiled.get("runs", []):
            lines = script.write(model, compiled, run)
            spoken = []
            for line in lines:
                name = f"{run['scenario']}.{line['key']}.{hashlib.sha256(line['text'].encode()).hexdigest()[:12]}"
                key = narration.key(scope, f".{name}")
                stored = store.get(key)
                if stored is None:
                    speech = voice.speak(line["text"])
                    store.put(
                        ArtifactWrite(
                            key=key,
                            media_type=speech.media_type,
                            properties={"seconds": f"{speech.seconds:.3f}"},
                        ),
                        io.BytesIO(speech.audio),
                    )
                    seconds = speech.seconds
                else:
                    seconds = float(stored.properties.get("seconds", "0"))
                spoken.append(
                    {
                        "key": line["key"],
                        "text": line["text"],
                        "clip": name,
                        "seconds": round(seconds, 3),
                    }
                )
            runs[run["scenario"]] = spoken
        manifest = {
            "revision": narration.revision,
            "voice": narration.voice,
            "runs": runs,
        }
        _put(store, narration.key(scope), json.dumps(manifest).encode(), MANIFEST)
        return {"state": "ready", **manifest}
    except (script.ScriptError, VoiceError) as error:
        logger.warning(f"Narration of {narration.spec} failed: {error}")
        return _failed(store, scope, narration, str(error))
    except Exception as error:
        logger.exception(f"Narration of {narration.spec} failed")
        return _failed(store, scope, narration, f"Narration failed: {error}")
    finally:
        store.delete(narration.key(scope, ".started"))


def _failed(
    store: ArtifactStore, scope: Scope, narration: Narration, error: str
) -> dict:
    store.delete(narration.key(scope, ".failed"))
    _put(
        store,
        narration.key(scope, ".failed"),
        json.dumps({"error": error}).encode(),
        MANIFEST,
    )
    return {"state": "failed", "error": error, "voice": narration.voice}
