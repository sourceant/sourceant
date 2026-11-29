from __future__ import annotations

from typing import Protocol, runtime_checkable

from sqlalchemy.exc import SQLAlchemyError

from src.core.code_index import CodeIndexReader, CodeSearch, CodeTraversal
from src.core.groups import GroupsReader
from src.core.knowledge import KnowledgeSelection, KnowledgeSelector
from src.core.requirements import RequirementSelection, RequirementSelector
from src.core.requirements.grouping import TYPE as REQUIREMENT
from src.core.impact import ChangeImpactResolver, ChangeImpactRequest

from .models import ChangeContext, ChangeSet

#: A store that cannot answer leaves a review reading less, never failing.
#: Not every store here is a database: one is a graph over Bolt and one
#: shells out to an indexer, and what those raise is not a database error.
UNAVAILABLE = (OSError, RuntimeError, ValueError, SQLAlchemyError)


@runtime_checkable
class ChangeContextResolver(Protocol):
    """Everything recorded that bears on one change.

    One call rather than four, so a caller that wants more than the core can
    work out replaces this and keeps the rest, and so what reaches a review is
    bounded as a whole rather than four times over.
    """

    def resolve(self, changes: ChangeSet) -> ChangeContext: ...


class DefaultChangeContextResolver:
    def __init__(
        self,
        *,
        code: CodeIndexReader | None = None,
        knowledge: KnowledgeSelector | None = None,
        requirements: RequirementSelector | None = None,
        groups: GroupsReader | None = None,
        impact: ChangeImpactResolver | None = None,
    ) -> None:
        self._code = code
        self._knowledge = knowledge
        self._requirements = requirements
        self._groups = groups
        self._impact = impact

    def resolve(self, changes: ChangeSet) -> ChangeContext:
        code, code_truncated = self._code_for(changes)
        requirements = self._requirements_for(changes)
        return ChangeContext(
            scope=changes.scope,
            code=code,
            knowledge=self._knowledge_for(changes),
            requirements=requirements,
            requirement_groups=self._groups_for(changes, requirements),
            impact=self._impact_for(changes),
            truncated=code_truncated,
        )

    def _groups_for(self, changes: ChangeSet, requirements) -> dict[str, str]:
        """Where each selected requirement is filed, as a path a person reads.

        Groups are filed at the workspace, the things they hold at whichever
        scope those live in, so the lookup names both. A change with no workspace
        has nothing wider than its repository and asks there.
        """
        if self._groups is None or not requirements:
            return {}
        wanted = frozenset(item.id for item in requirements)
        scopes = changes.requirement_scopes or (changes.scope,)
        held = next((one for one in scopes if not one.get("repository")), changes.scope)
        paths: dict[str, str] = {}
        try:
            for scope in scopes:
                for requirement_id, group_ids in self._groups.filed_under(
                    held, REQUIREMENT, wanted, scope
                ).items():
                    if requirement_id in paths:
                        continue
                    # Several groups can hold one requirement, so every path
                    # it sits under is carried.
                    where = [
                        " > ".join(
                            step.name for step in self._groups.ancestry(held, one)
                        )
                        for one in group_ids
                    ]
                    filled = [one for one in where if one]
                    if filled:
                        paths[requirement_id] = "; ".join(filled)
        except UNAVAILABLE:
            return {}
        return paths

    def _code_for(self, changes: ChangeSet):
        if self._code is None:
            return None, False
        seeds = []
        truncated = False
        try:
            for path in changes.paths:
                found = self._code.search(
                    CodeSearch(
                        scope=changes.code_scope,
                        properties={"file_path": path},
                        limit=1,
                    )
                )
                seeds.extend(node.id for node in found.nodes)
                truncated = truncated or found.has_more
            if not seeds:
                return None, truncated
            return (
                self._code.traverse(
                    CodeTraversal(
                        scope=changes.code_scope,
                        node_ids=tuple(dict.fromkeys(seeds))[:100],
                        depth=changes.depth,
                        node_limit=changes.limit,
                    )
                ),
                truncated,
            )
        except UNAVAILABLE:
            return None, truncated

    def _knowledge_for(self, changes: ChangeSet):
        if self._knowledge is None:
            return ()
        found = {}
        for scope in changes.knowledge_scopes or (changes.scope,):
            try:
                selected = self._knowledge.select(
                    KnowledgeSelection(
                        scope=scope,
                        paths=changes.paths,
                        title=changes.title,
                        description=changes.description,
                        diff=changes.diff,
                    )
                )
            except UNAVAILABLE:
                continue
            for knowledge in selected:
                found.setdefault(knowledge.id, knowledge)
        return tuple(found.values())

    def _requirements_for(self, changes: ChangeSet):
        if self._requirements is None:
            return ()
        try:
            found = []
            for scope in changes.requirement_scopes or (changes.scope,):
                found.extend(
                    self._requirements.select(
                        RequirementSelection(
                            scope=scope,
                            paths=changes.paths,
                            title=changes.title,
                            description=changes.description,
                            diff=changes.diff,
                            repository=str(changes.scope.get("repository") or ""),
                        )
                    )
                )
            return tuple(found[:20])
        except UNAVAILABLE:
            return ()

    def _impact_for(self, changes: ChangeSet):
        references = changes.code_references()
        if self._impact is None or not references:
            return None
        try:
            return self._impact.resolve(
                ChangeImpactRequest(
                    scope=changes.impact_scope or changes.scope,
                    changes=references[:100],
                    depth=changes.depth,
                )
            )
        except UNAVAILABLE:
            return None
