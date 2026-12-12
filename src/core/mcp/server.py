from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from src.utils.native_callables import NativeFastMCP

from src.core.code_index import CodeIndexReader, CodeSearch, CodeTraversal
from src.core.mcp.capabilities import (
    READ,
    WRITE_GROUPS,
    WRITE_KNOWLEDGE,
    WRITE_REQUIREMENTS,
    WRITE_SYSTEMS,
    scoped,
)
from src.core.context import ContextProvider, ContextRequest
from src.core.contracts import ContractQuery
from src.core.groups import (
    MAX_DEPTH,
    Group,
    GroupMember,
    GroupQuery,
    GroupRollupReader,
    GroupsRepository,
)
from src.core.knowledge import (
    KnowledgeLink,
    KnowledgeLinkWriter,
    KnowledgeObject,
    KnowledgeQuery,
    KnowledgeRelationship,
    KnowledgeRepository,
    KnowledgeTraversal,
)
from src.core.requirements import (
    CoverageQuery,
    Requirement,
    RequirementLink,
    RequirementQuery,
    RequirementsRepository,
)
from src.core.requirements.acceptance import (
    AcceptanceRepository,
    AcceptanceCriterion,
    EvidenceRecord,
    CriterionAssessment,
)
from src.core.review.findings import FindingQuery
from src.core.mcp.surface import Surface
from src.core.scope import Scope
from src.core.services import ServiceRegistry, service_registry
from src.core.skills import SkillLibrary
from src.utils.logger import logger
from src.core.topology import (
    TopologyEntity,
    TopologyEvidence,
    TopologyRelationship,
    TopologyRepository,
    TopologyTraversal,
)


def create_mcp_server(
    provider: ContextProvider,
    *,
    code: CodeIndexReader | None = None,
    knowledge: KnowledgeRepository | None = None,
    topology: TopologyRepository | None = None,
    requirements: RequirementsRepository | None = None,
    acceptance: AcceptanceRepository | None = None,
    groups: GroupsRepository | None = None,
    surface: "Surface | None" = None,
    services: ServiceRegistry = service_registry,
    skills: SkillLibrary | None = None,
    specs=None,
) -> FastMCP:
    from src.core.knowledge.recording import recording

    if knowledge is not None:
        knowledge = recording(knowledge, services)
    server = NativeFastMCP(
        name="SourceAnt",
        instructions=(
            "An indexed graph of this codebase and the engineering knowledge "
            "recorded against it. Search and traverse code structure, read and "
            "write decisions, rules, constraints, conventions, API contracts, "
            "and system topology, and combine any of them into one bounded "
            "context pack. Write what you learn back so it outlives this "
            "session. Requirements are designed with the person, in turns: "
            "write the spec yourself in Flowspec (get_spec_language has the "
            "language, including the look block that stages it when it plays; "
            "find_icons finds icon names) and save it with put_spec, which "
            "answers with the link; "
            "draft_spec only when you cannot write it; check_spec to try a "
            "change; edit_spec to make it; ask the person every open question rather "
            "than answering it yourself; show_flow to walk them through a "
            "scenario; review_spec for an outside reading; compare_spec to "
            "say what approving would change. Approval is theirs alone: give "
            "them the link, where they confirm the spec is what they want."
        ),
        auth=surface.auth if surface else None,
        token_verifier=surface.token_verifier if surface else None,
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=surface.transport_security if surface else None,
    )
    resolve_scope = (surface.scope_resolver if surface else None) or (
        lambda scope: scope
    )

    requirement_scope = (
        surface.requirement_scope_resolver if surface else None
    ) or resolve_scope

    def group_scope(raw: dict[str, str]) -> Scope:
        """Where a group is filed: one partition per workspace.

        A group written with a repository named and searched for without one
        would land in a different partition from the one it is read back out of,
        because a scope matches by equality. What a group holds names its own
        scope, so a workspace's group still holds work from any repository in it.
        """
        resolved = requirement_scope(Scope.from_mapping(raw))
        workspace = resolved.get("workspace")
        return Scope.from_mapping({"workspace": workspace}) if workspace else resolved

    @server.tool(
        name="search_code",
        description=(
            "Search structural code nodes. Pass query to rank symbols by the words in "
            "their names and paths, or filter by labels and exact properties."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def search_code(
        scope: dict[str, str],
        labels: list[str] | None = None,
        properties: dict[str, Any] | None = None,
        node_ids: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
        query: str = "",
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        if query.strip():
            from src.core.search import ranked_nodes

            from src.core.code_index import CodeGraphQuery, CodeGraphReader

            index = _require_code(code)
            where = resolve_scope(Scope.from_mapping(scope))
            if isinstance(index, CodeGraphReader) and not (
                labels or properties or node_ids
            ):
                found = index.graph(CodeGraphQuery(where, include_tests=True))
                examined, partial = list(found.nodes), found.truncated
            else:
                examined, partial, start = [], True, 0
                while start < 2000:
                    page = index.search(
                        CodeSearch(
                            where,
                            labels=frozenset(labels or ()),
                            properties=properties or {},
                            node_ids=frozenset(node_ids or ()),
                            limit=100,
                            offset=start,
                        )
                    )
                    examined.extend(page.nodes)
                    if not page.has_more:
                        partial = False
                        break
                    start += 100
            nodes, more = ranked_nodes(examined, query, limit)
            return {
                "nodes": [asdict(node) for node in nodes],
                "has_more": more,
                "partial": partial,
                "examined": len(examined),
            }
        result = _require_code(code).search(
            CodeSearch(
                resolve_scope(Scope.from_mapping(scope)),
                labels=frozenset(labels or ()),
                properties=properties or {},
                node_ids=frozenset(node_ids or ()),
                limit=limit,
                offset=offset,
            )
        )
        return asdict(result)

    @server.tool(
        name="trace_code",
        description="Traverse a bounded structural code neighborhood and its references.",
        structured_output=True,
    )
    @scoped(READ)
    def trace_code(
        scope: dict[str, str],
        node_ids: list[str],
        depth: int = 2,
        edge_types: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
    ) -> dict[str, Any]:
        if not 1 <= depth <= 3:
            raise ValueError("depth must be between 1 and 3")
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        result = _require_code(code).traverse(
            CodeTraversal(
                resolve_scope(Scope.from_mapping(scope)),
                tuple(node_ids),
                depth=depth,
                edge_types=frozenset(edge_types or ()),
                direction=direction,
                node_limit=limit,
            )
        )
        return asdict(result)

    @server.tool(
        name="get_context",
        description=(
            "Retrieve a bounded context pack from configured code, knowledge, "
            "topology, contract, requirement, and review state sources."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_context(
        scope: dict[str, str],
        code_node_ids: list[str] | None = None,
        knowledge_ids: list[str] | None = None,
        topology_entity_ids: list[str] | None = None,
        contract_document_ids: list[str] | None = None,
        finding_states: list[str] | None = None,
        requirement_ids: list[str] | None = None,
        depth: int = 2,
        limit: int = 50,
    ) -> dict[str, Any]:
        if not 1 <= depth <= 3:
            raise ValueError("depth must be between 1 and 3")
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        active_scope = resolve_scope(Scope.from_mapping(scope))
        request = ContextRequest(
            scope=active_scope,
            code=(
                CodeTraversal(
                    active_scope,
                    tuple(code_node_ids),
                    depth=depth,
                    node_limit=limit,
                )
                if code_node_ids
                else None
            ),
            knowledge=(
                KnowledgeTraversal(
                    active_scope,
                    tuple(knowledge_ids),
                    depth=depth,
                    knowledge_limit=limit,
                )
                if knowledge_ids
                else None
            ),
            topology=(
                TopologyTraversal(
                    active_scope,
                    tuple(topology_entity_ids),
                    depth=depth,
                    entity_limit=limit,
                )
                if topology_entity_ids
                else None
            ),
            contracts=(
                ContractQuery(
                    active_scope,
                    document_ids=frozenset(contract_document_ids),
                    limit=limit,
                )
                if contract_document_ids
                else None
            ),
            findings=(
                FindingQuery(
                    active_scope,
                    states=frozenset(finding_states),
                    limit=limit,
                )
                if finding_states
                else None
            ),
            requirements=(
                RequirementQuery(
                    requirement_scope(Scope.from_mapping(scope)),
                    ids=frozenset(requirement_ids),
                    limit=limit,
                )
                if requirement_ids
                else None
            ),
        )
        result = provider.get_context(request)
        pack = asdict(result)
        pack["scope"] = dict(active_scope.values)
        pack["truncated"] = result.truncated
        return pack

    @server.tool(
        name="put_knowledge",
        description="Deprecated alias for capture_context and update_context.",
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def put_knowledge(
        scope: dict[str, str],
        id: str,
        status: str,
        summary: str,
        type: str | None = None,
        properties: dict[str, Any] | None = None,
        kind: Annotated[
            str | None, Field(deprecated=True, description="Deprecated alias for type.")
        ] = None,
    ) -> dict[str, Any]:
        return write_context(
            scope, id, type if type is not None else kind, status, summary, properties
        )

    def write_context(scope, id, item_type, status, summary, properties, mode="upsert"):
        if item_type is None:
            raise ValueError("type is required (kind is a deprecated alias)")
        repository = _require_knowledge(knowledge)
        active = resolve_scope(Scope.from_mapping(scope))
        existing = repository.search(
            KnowledgeQuery(active, ids=frozenset({id}), limit=1)
        )
        if mode == "create" and existing.items:
            raise ValueError("A knowledge item with this id already exists")
        if mode == "update" and not existing.items:
            raise ValueError("The knowledge item does not exist")
        item = KnowledgeObject(id, item_type, status, summary, properties or {})
        repository.put(active, item)
        return asdict(item)

    @server.tool(
        name="capture_context",
        description="Create a scoped engineering knowledge item.",
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def capture_context(
        scope: dict[str, str],
        id: str,
        status: str,
        summary: str,
        type: str | None = None,
        properties: dict[str, Any] | None = None,
        kind: Annotated[
            str | None, Field(deprecated=True, description="Deprecated alias for type.")
        ] = None,
    ) -> dict[str, Any]:
        return write_context(
            scope,
            id,
            type if type is not None else kind,
            status,
            summary,
            properties,
            "create",
        )

    @server.tool(
        name="update_context",
        description="Change an existing scoped engineering knowledge item.",
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def update_context(
        scope: dict[str, str],
        id: str,
        status: str,
        summary: str,
        type: str | None = None,
        properties: dict[str, Any] | None = None,
        kind: Annotated[
            str | None, Field(deprecated=True, description="Deprecated alias for type.")
        ] = None,
    ) -> dict[str, Any]:
        return write_context(
            scope,
            id,
            type if type is not None else kind,
            status,
            summary,
            properties,
            "update",
        )

    @server.tool(
        name="remember",
        description="Record what happened, when, why and who.",
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def remember(
        scope: dict[str, str],
        text: str,
        when: str,
        why: str = "",
        who: str = "",
        paths: list[str] | None = None,
        valence: int | None = None,
        importance: int | None = None,
        type: str = "sourceant.observation",
    ) -> dict[str, Any]:
        from datetime import datetime
        from uuid import uuid4
        from src.core.memory import Event, Actor, Subject, Source
        from src.core.principal import actor_in, actor_type_in
        from src.core.services import memory_services

        active = resolve_scope(Scope.from_mapping(scope))
        memory = memory_services(services)
        instant = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if not text.strip():
            raise ValueError("text must not be empty")
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("when must include a timezone")
        if valence is not None and not -2 <= valence <= 2:
            raise ValueError("valence must be between -2 and 2")
        if importance is not None and not 1 <= importance <= 5:
            raise ValueError("importance must be between 1 and 5")
        actor = who or actor_in(active)
        event = Event(
            id=uuid4().hex,
            type=type,
            source=Source.for_scope(active),
            when=instant,
            why=why,
            what=text,
            actors=[
                Actor(id=actor, name=actor, type=actor_type_in(active), role="author")
            ],
            subjects=[
                Subject(id=path, type="code.path", name=path) for path in paths or []
            ],
            valence=valence,
            importance=importance,
        )
        stored = memory.record(active, [event])
        return {
            "id": stored[0].id if stored else "",
            "when": instant,
            "why": why,
            "who": actor if memory.configured else who,
            "what": text,
            "type": type,
            "configured": memory.configured,
            "score": 0.0,
        }

    @server.tool(
        name="recall",
        description="Search events with when, why and who.",
        structured_output=True,
    )
    @scoped(READ)
    def recall(scope: dict[str, str], query: str, limit: int = 10) -> dict[str, Any]:
        from src.core.services import memory_services

        if not query.strip() or not 1 <= limit <= 100:
            raise ValueError("recall needs a query and a limit between 1 and 100")
        active = resolve_scope(Scope.from_mapping(scope))
        memory = memory_services(services)
        return {
            "results": [
                _event_response(event) for event in memory.recall(active, query, limit)
            ],
            "configured": memory.configured,
        }

    @server.tool(
        name="put_knowledge_relationship",
        description="Create or update a relationship between scoped knowledge items.",
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def put_knowledge_relationship(
        scope: dict[str, str],
        id: str,
        source_id: str,
        target_id: str,
        type: str,
        status: str = "",
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        repository = _require_knowledge(knowledge)
        relationship = KnowledgeRelationship(
            id,
            source_id,
            target_id,
            type,
            status,
            properties or {},
        )
        repository.put_relationship(
            resolve_scope(Scope.from_mapping(scope)), relationship
        )
        return asdict(relationship)

    @server.tool(
        name="link_knowledge",
        description=(
            "Attach a knowledge object to the code, test, or system it governs, "
            "so a change to those files is judged against it."
        ),
        structured_output=True,
    )
    @scoped(WRITE_KNOWLEDGE)
    def link_knowledge(
        scope: dict[str, str],
        id: str,
        knowledge_id: str,
        target_kind: str,
        target_id: str,
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        repository = _require_knowledge(knowledge)
        if not isinstance(repository, KnowledgeLinkWriter):
            raise ValueError("the configured knowledge store does not hold links")
        link = KnowledgeLink(id, knowledge_id, target_kind, target_id, properties or {})
        repository.put_link(resolve_scope(Scope.from_mapping(scope)), link)
        return asdict(link)

    @server.tool(
        name="search_knowledge",
        description="Search scoped engineering knowledge by identity and lifecycle.",
        structured_output=True,
    )
    @scoped(READ)
    def search_knowledge(
        scope: dict[str, str],
        ids: list[str] | None = None,
        kinds: list[str] | None = None,
        statuses: list[str] | None = None,
        properties: dict[str, Any] | None = None,
        limit: int = 50,
        offset: int = 0,
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        repository = _require_knowledge(knowledge)
        result = repository.search(
            KnowledgeQuery(
                resolve_scope(Scope.from_mapping(scope)),
                ids=frozenset(ids or ()),
                types=frozenset(types if types is not None else kinds or ()),
                statuses=frozenset(statuses or ()),
                properties=properties or {},
                limit=limit,
                offset=offset,
            )
        )
        return asdict(result)

    @server.tool(
        name="put_topology_entity",
        description="Create or update a scoped software topology entity.",
        structured_output=True,
    )
    @scoped(WRITE_SYSTEMS)
    def put_topology_entity(
        scope: dict[str, str],
        id: str,
        kind: str,
        status: str,
        confidence: float = 1.0,
        stale: bool = False,
        properties: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        repository = _require_topology(topology)
        entity = TopologyEntity(
            id,
            kind,
            status,
            confidence,
            stale,
            properties or {},
            _build_evidence(evidence),
        )
        repository.put_entity(resolve_scope(Scope.from_mapping(scope)), entity)
        return asdict(entity)

    @server.tool(
        name="put_topology_relationship",
        description="Create or update a relationship between scoped topology entities.",
        structured_output=True,
    )
    @scoped(WRITE_SYSTEMS)
    def put_topology_relationship(
        scope: dict[str, str],
        id: str,
        source_id: str,
        target_id: str,
        type: str,
        status: str,
        confidence: float = 1.0,
        stale: bool = False,
        properties: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        repository = _require_topology(topology)
        relationship = TopologyRelationship(
            id,
            source_id,
            target_id,
            type,
            status,
            confidence,
            stale,
            properties or {},
            _build_evidence(evidence),
        )
        repository.put_relationship(
            resolve_scope(Scope.from_mapping(scope)), relationship
        )
        return asdict(relationship)

    @server.tool(
        name="traverse_topology",
        description="Traverse scoped software topology from a set of seed entities.",
        structured_output=True,
    )
    @scoped(READ)
    def traverse_topology(
        scope: dict[str, str],
        entity_ids: list[str],
        depth: int = 2,
        entity_kinds: list[str] | None = None,
        entity_statuses: list[str] | None = None,
        relationship_types: list[str] | None = None,
        relationship_statuses: list[str] | None = None,
        direction: str = "both",
        minimum_confidence: float = 0.0,
        include_stale: bool = False,
        entity_limit: int = 50,
        relationship_limit: int = 100,
    ) -> dict[str, Any]:
        repository = _require_topology(topology)
        result = repository.traverse(
            TopologyTraversal(
                resolve_scope(Scope.from_mapping(scope)),
                tuple(entity_ids),
                depth=depth,
                entity_kinds=frozenset(entity_kinds or ()),
                entity_statuses=frozenset(entity_statuses or ()),
                relationship_types=frozenset(relationship_types or ()),
                relationship_statuses=frozenset(relationship_statuses or ()),
                direction=direction,
                minimum_confidence=minimum_confidence,
                include_stale=include_stale,
                entity_limit=entity_limit,
                relationship_limit=relationship_limit,
            )
        )
        return asdict(result)

    @server.tool(name="parse_requirement_scenarios", structured_output=True)
    @scoped(READ)
    def parse_requirement_scenarios(source: str) -> dict[str, Any]:
        """Validate Gherkin behavior scenarios without executing them. Save the result
        in a requirement's properties.behavior using put_requirement. Link optional
        evidence with properties.scenario_id using link_requirement.
        """
        from src.core.requirements.scenarios import parse_scenarios

        return parse_scenarios(source)

    @server.tool(
        name="put_requirement",
        description=(
            "Create or update a scoped requirement, also discoverable through knowledge tools."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def put_requirement(
        scope: dict[str, str],
        id: str,
        summary: str,
        type: str = "requirement",
        status: str = "open",
        external_ref: str = "",
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        repository = _require_requirements(requirements)
        item = Requirement(id, type, status, summary, external_ref, properties or {})
        target = requirement_scope(Scope.from_mapping(scope))
        from src.core.flowspec.service import guard_edit

        guard_edit(repository, target, item.id)
        repository.put(target, item)
        return asdict(item)

    @server.tool(
        name="link_requirement",
        description=(
            "Point a requirement at the code, test, knowledge, or topology that "
            "carries it."
        ),
        structured_output=True,
    )
    @scoped(WRITE_REQUIREMENTS)
    def link_requirement(
        scope: dict[str, str],
        id: str,
        requirement_id: str,
        target_type: str,
        target_id: str,
        properties: dict[str, Any] | None = None,
        relation: str = "",
    ) -> dict[str, Any]:
        repository = _require_requirements(requirements)
        link = RequirementLink(
            id, requirement_id, target_type, target_id, properties or {}, relation
        )
        repository.put_link(requirement_scope(Scope.from_mapping(scope)), link)
        return asdict(link)

    def acceptance_actor():
        from mcp.server.auth.middleware.auth_context import get_access_token

        token = get_access_token()
        return str(token.subject or token.client_id) if token else "local"

    def acceptance_store():
        if acceptance is None:
            raise ValueError("Acceptance and evidence storage is unavailable")
        return acceptance

    @server.tool(name="put_acceptance_criterion", structured_output=True)
    @scoped(WRITE_REQUIREMENTS)
    def put_acceptance_criterion(
        scope: dict[str, str],
        criterion: AcceptanceCriterion,
        expected_revision: str = "",
    ) -> dict[str, Any]:
        """Define or revise a measurable criterion. Supply the previous revision when editing."""
        return acceptance_store().put_criterion(
            requirement_scope(Scope.from_mapping(scope)),
            criterion,
            expected_revision,
            acceptance_actor(),
        )

    @server.tool(name="record_requirement_evidence", structured_output=True)
    @scoped(WRITE_REQUIREMENTS)
    def record_requirement_evidence(
        scope: dict[str, str], evidence: EvidenceRecord
    ) -> dict[str, Any]:
        """Record immutable observations or results, reusable across requirements. Never infer results from file links."""
        return acceptance_store().record_evidence(
            requirement_scope(Scope.from_mapping(scope)), evidence, acceptance_actor()
        )

    @server.tool(name="assess_requirement_criterion", structured_output=True)
    @scoped(WRITE_REQUIREMENTS)
    def assess_requirement_criterion(
        scope: dict[str, str], assessment: CriterionAssessment
    ) -> dict[str, Any]:
        """Record a criterion decision with evidence and rationale. Bind current revisions and supersede the preceding decision explicitly."""
        return acceptance_store().assess(
            requirement_scope(Scope.from_mapping(scope)), assessment, acceptance_actor()
        )

    @server.tool(name="get_requirement_acceptance", structured_output=True)
    @scoped(READ)
    def get_requirement_acceptance(
        scope: dict[str, str], requirement_id: str
    ) -> dict[str, Any]:
        """Read acceptance criteria and current assessments. Use the history tool for earlier decisions. References alone never establish satisfaction."""
        return acceptance_store().report(
            requirement_scope(Scope.from_mapping(scope)), requirement_id
        )

    @server.tool(name="get_requirement_assessment_history", structured_output=True)
    @scoped(READ)
    def get_requirement_assessment_history(
        scope: dict[str, str], requirement_id: str, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """Read paginated criterion revisions and assessment decisions, newest first."""
        return acceptance_store().history(
            requirement_scope(Scope.from_mapping(scope)), requirement_id, limit, offset
        )

    @server.tool(name="get_requirement_evidence", structured_output=True)
    @scoped(READ)
    def get_requirement_evidence(
        scope: dict[str, str], evidence_id: str
    ) -> dict[str, Any]:
        """Read the observations and provenance behind an assessment."""
        return acceptance_store().get_evidence(
            requirement_scope(Scope.from_mapping(scope)), evidence_id
        )

    @server.tool(name="search_requirement_evidence", structured_output=True)
    @scoped(READ)
    def search_requirement_evidence(
        scope: dict[str, str], limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """Browse reusable evidence records in the authorized scope."""
        return acceptance_store().evidence(
            requirement_scope(Scope.from_mapping(scope)), limit, offset
        )

    @server.tool(
        name="search_requirements",
        description="Search scoped requirements by identity, type, status, or origin.",
        structured_output=True,
    )
    @scoped(READ)
    def search_requirements(
        scope: dict[str, str],
        ids: list[str] | None = None,
        types: list[str] | None = None,
        statuses: list[str] | None = None,
        external_refs: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        repository = _require_requirements(requirements)
        result = repository.search(
            RequirementQuery(
                scope=requirement_scope(Scope.from_mapping(scope)),
                ids=frozenset(ids or ()),
                types=frozenset(types or ()),
                statuses=frozenset(statuses or ()),
                external_refs=frozenset(external_refs or ()),
                limit=limit,
                offset=offset,
            )
        )
        return asdict(result)

    @server.tool(
        name="get_requirement_coverage",
        description=(
            "Which requirements have code, which have tests, and which of them "
            "a set of changed files touches."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_requirement_coverage(
        scope: dict[str, str],
        requirement_ids: list[str] | None = None,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        repository = _require_requirements(requirements)
        report = repository.coverage(
            CoverageQuery(
                scope=requirement_scope(Scope.from_mapping(scope)),
                requirement_ids=frozenset(requirement_ids or ()),
                paths=frozenset(paths or ()),
            )
        )
        return {
            "items": [asdict(item) for item in report.items],
            "uncovered": list(report.uncovered),
            "untested": list(report.untested),
            "truncated": report.truncated,
        }

    if requirements is not None:

        @server.prompt(
            name="check_requirements",
            title="Check requirements coverage",
            description="Find requirements missing implementation or tests.",
        )
        def check_requirements(repository: str = "") -> str:
            import json

            scope = {"repository": repository} if repository else {}
            requirement_scope(Scope.from_mapping(scope))
            return (
                "Check the recorded requirements and their implementation coverage. "
                f"Use search_requirements and get_requirement_coverage with scope {json.dumps(scope)}. "
                "Report requirements with no code links or no test links, and distinguish "
                "missing links from confirmed missing implementation. Do not create or "
                "change requirements unless I ask."
            )

    from src.core.mcp.skills import add_skill_tools

    add_skill_tools(server, services, requirement_scope, surface, skills)

    from src.core.mcp.specs import add_spec_tools

    def spec_model(scope: Scope):
        from src.core.model import provider_for
        from src.core.settings.configuration import Configuration

        return provider_for(Configuration(workspace=scope.get("workspace")), services)

    add_spec_tools(
        server,
        specs,
        requirement_scope,
        spec_model,
        acceptance=acceptance,
        requirements=requirements,
    )

    @server.tool(
        name="put_group",
        description=(
            "Create or update a group: a project, a feature, a task, a release. "
            "Name a parent to nest it. A group belongs to the workspace rather "
            "than to one repository, so it holds work from any of them."
        ),
        structured_output=True,
    )
    @scoped(WRITE_GROUPS)
    def put_group(
        scope: dict[str, str],
        id: str,
        name: str,
        type: str = "feature",
        status: str = "open",
        parent_id: str = "",
        external_ref: str = "",
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        store = _require_groups(groups)
        group = Group(id, type, status, name, parent_id, external_ref, properties or {})
        store.put(group_scope(scope), group)
        return asdict(group)

    @server.tool(
        name="place_in_group",
        description=(
            "File something under a group. It keeps whatever other groups hold "
            "it, so a requirement every project answers to can sit in each of "
            "them. Name the repository the thing itself belongs to."
        ),
        structured_output=True,
    )
    @scoped(WRITE_GROUPS)
    def place_in_group(
        scope: dict[str, str],
        group_id: str,
        member_type: str,
        member_id: str,
        repository: str = "",
    ) -> dict[str, Any]:
        store = _require_groups(groups)
        held = group_scope(scope)
        member_scope = (
            requirement_scope(Scope.from_mapping({**scope, "repository": repository}))
            if repository
            else requirement_scope(Scope.from_mapping(scope))
        )
        store.place(held, GroupMember(group_id, member_type, member_id, member_scope))
        return {
            "group_id": group_id,
            "member_type": member_type,
            "member_id": member_id,
            "scope": dict(member_scope.values),
        }

    @server.tool(
        name="unfile_from_group",
        description=(
            "Take something out of one group, leaving any other group that "
            "holds it alone."
        ),
        structured_output=True,
    )
    @scoped(WRITE_GROUPS)
    def unfile_from_group(
        scope: dict[str, str],
        group_id: str,
        member_type: str,
        member_id: str,
        repository: str = "",
    ) -> dict[str, Any]:
        store = _require_groups(groups)
        member_scope = (
            requirement_scope(Scope.from_mapping({**scope, "repository": repository}))
            if repository
            else requirement_scope(Scope.from_mapping(scope))
        )
        unfiled = store.unfile(
            group_scope(scope), group_id, member_type, member_id, member_scope
        )
        return {"unfiled": unfiled, "group_id": group_id, "member_id": member_id}

    @server.tool(
        name="search_groups",
        description=(
            "Search groups by identity, kind, status, or what they are nested "
            'in. Ask with parent_ids [""] for the outermost ones.'
        ),
        structured_output=True,
    )
    @scoped(READ)
    def search_groups(
        scope: dict[str, str],
        ids: list[str] | None = None,
        types: list[str] | None = None,
        statuses: list[str] | None = None,
        parent_ids: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        store = _require_groups(groups)
        result = store.search(
            GroupQuery(
                scope=group_scope(scope),
                ids=frozenset(ids or ()),
                types=frozenset(types or ()),
                statuses=frozenset(statuses or ()),
                parent_ids=frozenset(parent_ids or ()),
                limit=limit,
                offset=offset,
            )
        )
        return asdict(result)

    @server.tool(
        name="get_group_rollup",
        description=(
            "What a group adds up to, itself and everything nested in it: for "
            "requirements, how many there are, how many have code, how many "
            "have tests."
        ),
        structured_output=True,
    )
    @scoped(READ)
    def get_group_rollup(
        scope: dict[str, str],
        group_ids: list[str],
        depth: int = MAX_DEPTH,
    ) -> dict[str, Any]:
        store = _require_groups(groups)
        if not isinstance(store, GroupRollupReader):
            raise ValueError("this group store cannot add a group up")
        if not 1 <= depth <= MAX_DEPTH:
            raise ValueError(f"depth must be between 1 and {MAX_DEPTH}")
        if not 1 <= len(group_ids) <= 100:
            raise ValueError("ask about between 1 and 100 groups")
        rolled = store.rollup(group_scope(scope), frozenset(group_ids), depth=depth)
        return {"items": [asdict(item) for item in rolled]}

    _add_registered_tools(server, surface, services)
    return server


def _require_requirements(
    requirements: RequirementsRepository | None,
) -> RequirementsRepository:
    if requirements is None:
        raise ValueError("requirements are not configured")
    return requirements


def _require_groups(groups: GroupsRepository | None) -> GroupsRepository:
    if groups is None:
        raise ValueError("grouping is not configured")
    return groups


def _require_knowledge(
    knowledge: KnowledgeRepository | None,
) -> KnowledgeRepository:
    if knowledge is None:
        raise ValueError("knowledge management is not configured")
    return knowledge


def _require_code(code: CodeIndexReader | None) -> CodeIndexReader:
    if code is None:
        raise ValueError("code discovery is not configured")
    return code


def _require_topology(
    topology: TopologyRepository | None,
) -> TopologyRepository:
    if topology is None:
        raise ValueError("topology management is not configured")
    return topology


def _build_evidence(
    evidence: list[dict[str, Any]] | None,
) -> tuple[TopologyEvidence, ...]:
    return tuple(
        TopologyEvidence(
            item["id"],
            item["kind"],
            item["source"],
            item.get("revision", ""),
            item.get("properties", {}),
        )
        for item in evidence or ()
    )


def _add_registered_tools(
    server: FastMCP, surface: Surface | None, services: ServiceRegistry
) -> None:
    """Let anything that registered a ToolProvider add its own tools."""
    from src.core.mcp.interfaces import ToolProvider

    for provider in services.contributions(ToolProvider):
        try:
            provider.add_tools(server, surface)
        except Exception as error:  # noqa: BLE001 - one bad provider is not all of them
            logger.warning(f"MCP tools from {provider.name} were not added: {error}")


def _event_response(event):
    subjects = {subject.id: subject for subject in event.subjects}
    root = next(
        (
            subject
            for subject in event.subjects
            if subject.role == "place" and not subject.parent
        ),
        None,
    )
    nested_place = any(
        subject.role == "place" and subject.parent for subject in event.subjects
    )
    return {
        "id": event.id,
        "type": event.type,
        "when": event.when,
        "ended_at": event.ended_at,
        "why": event.why,
        "what": event.what,
        "title": event.title,
        "part_of": event.part_of,
        "source": {
            "system": event.source.system,
            "container": root.name if root else event.source.container,
            "url": event.source.url,
            "container_url": event.source.container_url,
        },
        "actors": [
            {
                "name": actor.name,
                "image": actor.image,
                "url": actor.url,
                "role": actor.role,
                "type": actor.type,
            }
            for actor in event.actors
        ],
        "subjects": [
            {
                "type": subject.type,
                "name": subject.name,
                "url": subject.url,
                "role": subject.role,
                "parent": (
                    subjects[subject.parent].name
                    if subject.parent in subjects
                    else None
                ),
            }
            for subject in event.subjects
            if not (subject.role == "place" and not subject.parent and nested_place)
        ],
        "attributes": event.attributes,
        "valence": event.valence,
        "importance": event.importance,
        "score": event.score,
        "outside_window": event.outside_window,
    }
