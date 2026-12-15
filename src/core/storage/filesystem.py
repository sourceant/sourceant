from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from src.core.scope import Scope

from .models import (
    Artifact,
    ArtifactKey,
    ArtifactWrite,
    ContentDigest,
    WorkingArea,
    WorkingAreaRequest,
)


def _component(value: str) -> str:
    if value in {".", ".."} or not value or any(char in value for char in "/\\\0"):
        raise ValueError("storage identifiers must be single path components")
    return value


def _scope_id(scope: Scope) -> str:
    encoded = json.dumps(scope.values, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class FileSystemArtifactStore:
    def __init__(self, root: Path):
        self._root = root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def get(self, key: ArtifactKey) -> Artifact | None:
        metadata = self._metadata_path(key)
        if not metadata.is_file():
            return None
        payload = json.loads(metadata.read_text(encoding="utf-8"))
        return Artifact(
            key=key,
            digest=ContentDigest(payload["digest_algorithm"], payload["digest"]),
            size=payload["size"],
            media_type=payload["media_type"],
            created_at=datetime.fromisoformat(payload["created_at"]),
            properties=payload["properties"],
        )

    def open(self, key: ArtifactKey) -> BinaryIO:
        return self._content_path(key).open("rb")

    def list(
        self, scope: Scope, namespace: str, name: str | None = None
    ) -> tuple[Artifact, ...]:
        base = self._root / _scope_id(scope) / _component(namespace)
        if name is not None:
            base /= _component(name)
        if not base.exists():
            return ()
        artifacts = []
        for metadata in sorted(base.rglob("metadata.json")):
            relative = metadata.relative_to(self._root / _scope_id(scope))
            parts = relative.parts
            key = ArtifactKey(scope, parts[0], parts[1], parts[2])
            artifact = self.get(key)
            if artifact is not None:
                artifacts.append(artifact)
        return tuple(artifacts)

    def put(self, request: ArtifactWrite, content: BinaryIO) -> Artifact:
        directory = self._directory(request.key)
        if self._metadata_path(request.key).exists():
            raise FileExistsError(f"artifact already exists: {request.key.version}")
        directory.parent.mkdir(parents=True, exist_ok=True)
        staging_root = self._root / ".staging"
        staging_root.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=staging_root))
        try:
            digest = hashlib.new(request.digest_algorithm)
            size = 0
            with (staging / "content").open("wb") as written:
                while chunk := content.read(1024 * 1024):
                    written.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            actual = ContentDigest(request.digest_algorithm, digest.hexdigest())
            if (
                request.expected_digest is not None
                and request.expected_digest != actual
            ):
                raise ValueError("artifact content does not match expected digest")
            artifact = Artifact(
                key=request.key,
                digest=actual,
                size=size,
                media_type=request.media_type,
                created_at=datetime.now(timezone.utc),
                properties=dict(request.properties),
            )
            _write_metadata(artifact, staging / "metadata.json")
            if not self._claim(staging, directory, staging_root):
                raise FileExistsError(f"artifact already exists: {request.key.version}")
            return artifact
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _claim(self, staging: Path, directory: Path, staging_root: Path) -> bool:
        """Move a finished artifact into place, unless another write got there first.

        A directory without metadata is content an interrupted write left behind; it
        is moved aside and replaced. One that turns out to hold metadata by the time
        it is moved belongs to a concurrent write and goes back.
        """
        try:
            os.rename(staging, directory)
            return True
        except OSError:
            if (directory / "metadata.json").exists():
                return False
        aside = Path(tempfile.mkdtemp(dir=staging_root)) / "orphan"
        try:
            os.rename(directory, aside)
        except FileNotFoundError:
            pass
        else:
            if (aside / "metadata.json").exists():
                os.rename(aside, directory)
                return False
        finally:
            if not (aside / "metadata.json").exists():
                shutil.rmtree(aside.parent, ignore_errors=True)
        try:
            os.rename(staging, directory)
            return True
        except OSError:
            return False

    def delete(self, key: ArtifactKey) -> bool:
        directory = self._directory(key)
        if not directory.exists():
            return False
        shutil.rmtree(directory)
        return True

    def _directory(self, key: ArtifactKey) -> Path:
        return (
            self._root
            / _scope_id(key.scope)
            / _component(key.namespace)
            / _component(key.name)
            / _component(key.version)
        )

    def _content_path(self, key: ArtifactKey) -> Path:
        return self._directory(key) / "content"

    def _metadata_path(self, key: ArtifactKey) -> Path:
        return self._directory(key) / "metadata.json"


def _write_metadata(artifact: Artifact, path: Path) -> None:
    payload = {
        "created_at": artifact.created_at.isoformat(),
        "digest": artifact.digest.value,
        "digest_algorithm": artifact.digest.algorithm,
        "media_type": artifact.media_type,
        "properties": dict(artifact.properties),
        "size": artifact.size,
    }
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


class FileSystemWorkingAreaStore:
    def __init__(self, root: Path):
        self._root = root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def provision(self, request: WorkingAreaRequest) -> WorkingArea:
        area = self._area(request)
        area.path.mkdir(parents=True, exist_ok=True)
        return area

    def path(self, request: WorkingAreaRequest) -> Path:
        return self._area(request).path

    def get(self, request: WorkingAreaRequest) -> WorkingArea | None:
        area = self._area(request)
        return area if area.path.is_dir() else None

    def remove(self, request: WorkingAreaRequest) -> bool:
        area = self.get(request)
        if area is None:
            return False
        shutil.rmtree(area.path)
        return True

    def list(self, scope: Scope, purpose: str | None = None) -> tuple[WorkingArea, ...]:
        scope_root = self._root / _scope_id(scope)
        purposes = (
            [scope_root / _component(purpose)] if purpose else scope_root.glob("*")
        )
        areas = []
        for purpose_path in purposes:
            if not purpose_path.is_dir():
                continue
            for path in sorted(purpose_path.iterdir()):
                if path.is_dir():
                    request = WorkingAreaRequest(scope, purpose_path.name, path.name)
                    areas.append(WorkingArea(request, path))
        return tuple(areas)

    def _area(self, request: WorkingAreaRequest) -> WorkingArea:
        path = (
            self._root
            / _scope_id(request.scope)
            / _component(request.purpose)
            / _component(request.name)
        )
        return WorkingArea(request, path)
