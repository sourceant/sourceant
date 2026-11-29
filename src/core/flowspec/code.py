"""Where a spec's requirements live in the code."""

from __future__ import annotations

from src.core.requirements import RequirementLink
from src.core.requirements.models import CODE, TEST
from src.core.scope import Scope


def link(
    requirements,
    scope: Scope,
    requirement_id: str,
    repository: str,
    path: str,
    test: bool,
    actor: str,
) -> RequirementLink:
    target = TEST if test else CODE
    one = RequirementLink(
        id=f"{requirement_id}:{target}:{path}",
        requirement_id=requirement_id,
        target_type=target,
        target_id=path,
        properties={
            "repository": repository,
            "source": "assistant",
            "linked_by": actor,
        },
    )
    requirements.put_link(scope, one)
    return one
