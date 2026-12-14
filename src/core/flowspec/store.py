from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import RLock

from sqlalchemy import (
    BigInteger,
    Column,
    Engine,
    Index,
    MetaData,
    String,
    Table,
    Text,
    select,
    update,
)

from src.core import scopes
from src.core.scope import Scope

from .compiler import compile_spec
from .drafting import review_state

DRAFT = "draft"
APPROVED = "approved"
SPEC_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")

metadata = MetaData()

spec_table = Table(
    "specs",
    metadata,
    Column("scope_id", BigInteger, primary_key=True),
    Column("id", String(100), primary_key=True),
    Column("title", String(500), nullable=False),
    Column("state", String(32), nullable=False),
    Column("revision", String(64), nullable=False),
    Column("approved_revision", String(64), nullable=False, default=""),
    Column("approved_by", String(255), nullable=False, default=""),
    Column("approved_at", String(40), nullable=False, default=""),
    Column("updated_by", String(255), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

revision_table = Table(
    "spec_revisions",
    metadata,
    Column("scope_id", BigInteger, primary_key=True),
    Column("spec_id", String(100), primary_key=True),
    Column("revision", String(64), primary_key=True),
    Column("source", Text, nullable=False),
    Column("compiled", Text, nullable=False),
    Column("review", Text, nullable=False, default="{}"),
    Column("recorded_by", String(255), nullable=False),
    Column("recorded_at", String(40), nullable=False),
    Index("ix_spec_revisions_recorded", "scope_id", "spec_id", "recorded_at"),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def check_id(spec_id: str) -> None:
    if not SPEC_ID.match(spec_id or ""):
        raise ValueError("A spec id is 1 to 100 lowercase letters, digits and hyphens")


class SpecStale(ValueError):
    def __init__(self, revision: str):
        super().__init__(
            f"Revision {revision[:12]} is no longer the current one; reload the spec and approve again"
        )


class SpecNotFound(LookupError):
    def __str__(self) -> str:
        return f"No spec called {self.args[0]}" if self.args else "No such spec"


class SQLSpecRepository:
    """Specs and every revision of their source, with the IR each compiled to."""

    def __init__(self, engine: Engine, *, create_schema: bool = False) -> None:
        self._engine = engine
        self._lock = RLock()
        if create_schema:
            scopes.ensure(engine)
            metadata.create_all(engine)

    def save(
        self,
        scope: Scope,
        spec_id: str,
        source: str,
        actor: str,
        review: dict | None = None,
    ) -> dict:
        """Store a revision of the source. Saving changed source makes the spec a draft again."""
        check_id(spec_id)
        ir = compile_spec(source)
        title = ir["system"]["name"] or spec_id
        now = _now()
        with self._lock, self._engine.begin() as connection:
            key = scopes.remembered(connection, scope)
            known = connection.execute(
                select(revision_table.c.revision).where(
                    revision_table.c.scope_id == key,
                    revision_table.c.spec_id == spec_id,
                    revision_table.c.revision == ir["revision"],
                )
            ).first()
            if known is None:
                connection.execute(
                    revision_table.insert().values(
                        scope_id=key,
                        spec_id=spec_id,
                        revision=ir["revision"],
                        source=source,
                        compiled=json.dumps(ir),
                        review=json.dumps(review or {}),
                        recorded_by=actor,
                        recorded_at=now,
                    )
                )
            row = (
                connection.execute(
                    select(spec_table)
                    .where(spec_table.c.scope_id == key, spec_table.c.id == spec_id)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            if row is None:
                connection.execute(
                    spec_table.insert().values(
                        scope_id=key,
                        id=spec_id,
                        title=title,
                        state=DRAFT,
                        revision=ir["revision"],
                        approved_revision="",
                        approved_by="",
                        approved_at="",
                        updated_by=actor,
                        updated_at=now,
                    )
                )
            elif row["revision"] != ir["revision"]:
                approved = row["approved_revision"]
                if ir["revision"] != approved and self._same_behaviour(
                    connection, key, spec_id, approved, ir
                ):
                    # Only the look changed, so what was approved still holds.
                    approved = ir["revision"]
                state = APPROVED if ir["revision"] == approved else DRAFT
                connection.execute(
                    update(spec_table)
                    .where(spec_table.c.scope_id == key, spec_table.c.id == spec_id)
                    .values(
                        title=title,
                        state=state,
                        revision=ir["revision"],
                        approved_revision=approved,
                        updated_by=actor,
                        updated_at=now,
                    )
                )
        return self.get(scope, spec_id)

    def _same_behaviour(self, connection, key, spec_id, revision, ir) -> bool:
        if not revision or not ir.get("behaviour"):
            return False
        compiled = connection.execute(
            select(revision_table.c.compiled).where(
                revision_table.c.scope_id == key,
                revision_table.c.spec_id == spec_id,
                revision_table.c.revision == revision,
            )
        ).scalar()
        return (
            bool(compiled) and json.loads(compiled).get("behaviour") == ir["behaviour"]
        )

    def _row(self, connection, key, spec_id):
        row = (
            connection.execute(
                select(spec_table).where(
                    spec_table.c.scope_id == key, spec_table.c.id == spec_id
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SpecNotFound(spec_id)
        return dict(row)

    def _revision(self, connection, key, spec_id, revision) -> dict:
        row = (
            connection.execute(
                select(revision_table).where(
                    revision_table.c.scope_id == key,
                    revision_table.c.spec_id == spec_id,
                    revision_table.c.revision == revision,
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SpecNotFound(f"{spec_id}@{revision}")
        compiled = json.loads(row["compiled"])
        review = json.loads(row["review"] or "{}")
        return {
            "revision": row["revision"],
            "source": row["source"],
            "compiled": compiled,
            "review": review,
            "review_state": review_state(compiled, review),
            "recorded_by": row["recorded_by"],
            "recorded_at": row["recorded_at"],
        }

    def get(self, scope: Scope, spec_id: str, revision: str | None = None) -> dict:
        key = scopes.known_id(self._engine, scope)
        if key is None:
            raise SpecNotFound(spec_id)
        with self._engine.connect() as connection:
            row = self._row(connection, key, spec_id)
            current = self._revision(
                connection, key, spec_id, revision or row["revision"]
            )
        return {**_summary(row), **current}

    def list(self, scope: Scope) -> list[dict]:
        key = scopes.known_id(self._engine, scope)
        if key is None:
            return []
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(spec_table)
                .where(spec_table.c.scope_id == key)
                .order_by(spec_table.c.updated_at.desc())
            ).mappings()
            return [_summary(dict(row)) for row in rows]

    def history(self, scope: Scope, spec_id: str) -> list[dict]:
        key = scopes.known_id(self._engine, scope)
        if key is None:
            raise SpecNotFound(spec_id)
        with self._engine.connect() as connection:
            self._row(connection, key, spec_id)
            rows = connection.execute(
                select(
                    revision_table.c.revision,
                    revision_table.c.recorded_by,
                    revision_table.c.recorded_at,
                    revision_table.c.compiled,
                )
                .where(
                    revision_table.c.scope_id == key,
                    revision_table.c.spec_id == spec_id,
                )
                .order_by(revision_table.c.recorded_at.desc())
            ).mappings()
            out = []
            for row in rows:
                ir = json.loads(row["compiled"])
                out.append(
                    {
                        "revision": row["revision"],
                        "recorded_by": row["recorded_by"],
                        "recorded_at": row["recorded_at"],
                        "ok": ir["ok"],
                        "errors": sum(
                            d["severity"] == "error" for d in ir["diagnostics"]
                        ),
                        "warnings": sum(
                            d["severity"] == "warning" for d in ir["diagnostics"]
                        ),
                    }
                )
            return out

    @contextmanager
    def approving(self, scope: Scope, spec_id: str, revision: str, actor: str):
        """Hold the spec while its requirements are written, then record the approval.

        The spec row stays locked from the revision check to the approval, so a
        save that arrives meanwhile waits and lands as a new draft afterwards.
        """
        key = scopes.known_id(self._engine, scope)
        if key is None:
            raise SpecNotFound(spec_id)
        with self._lock, self._engine.begin() as connection:
            row = (
                connection.execute(
                    select(spec_table)
                    .where(spec_table.c.scope_id == key, spec_table.c.id == spec_id)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            if row is None:
                raise SpecNotFound(spec_id)
            if row["revision"] != revision:
                raise SpecStale(revision)
            yield
            connection.execute(
                update(spec_table)
                .where(spec_table.c.scope_id == key, spec_table.c.id == spec_id)
                .values(
                    approved_revision=revision,
                    approved_by=actor,
                    approved_at=_now(),
                    state=APPROVED,
                )
            )

    def set_review(
        self, scope: Scope, spec_id: str, revision: str, review: dict
    ) -> dict:
        key = scopes.known_id(self._engine, scope)
        if key is None:
            raise SpecNotFound(spec_id)
        with self._lock, self._engine.begin() as connection:
            self._revision(connection, key, spec_id, revision)
            connection.execute(
                update(revision_table)
                .where(
                    revision_table.c.scope_id == key,
                    revision_table.c.spec_id == spec_id,
                    revision_table.c.revision == revision,
                )
                .values(review=json.dumps(review))
            )
        return self.get(scope, spec_id, revision)


def _summary(row: dict) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "state": row["state"],
        "current_revision": row["revision"],
        "approved_revision": row["approved_revision"] or None,
        "approved_by": row["approved_by"] or None,
        "approved_at": row["approved_at"] or None,
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }
