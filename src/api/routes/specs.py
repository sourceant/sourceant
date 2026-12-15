from functools import lru_cache
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import inspect

from src.api.routes.requirements import get_requirements, write_scope
from src.auth import get_current_user
from src.config.db import get_engine
from src.core.conversations import SQLConversationStore, owner as owner_of
from src.core.flowspec import compile_spec
from src.core.flowspec.compiler import MAX_SOURCE
from src.core.flowspec.document import render
from src.core.flowspec.service import (
    SpecConflict,
    SpecNotReady,
    SpecStale,
    approve as approve_spec,
    resolve_finding,
    with_results,
)
from src.core.flowspec.store import SpecNotFound, SQLSpecRepository
from src.core.principal import acting_as
from src.core.responses import success_response
from src.utils.logger import logger

router = APIRouter()


class NarrationOff(HTTPException):
    def __init__(self):
        super().__init__(409, "Narration is off; choose a voice in Settings")


@lru_cache(maxsize=1)
def sql_specs(engine):
    return SQLSpecRepository(engine)


@lru_cache(maxsize=1)
def sql_conversations(engine):
    return SQLConversationStore(engine)


def get_conversations():
    engine = get_engine()
    if engine is None or not inspect(engine).has_table("conversations"):
        raise HTTPException(503, "Conversations require the conversations migration")
    return sql_conversations(engine)


def get_specs():
    engine = get_engine()
    if engine is None or not inspect(engine).has_table("specs"):
        raise HTTPException(503, "Spec storage requires the specs migration")
    return sql_specs(engine)


def optional_acceptance():
    engine = get_engine()
    if engine is None or not inspect(engine).has_table("requirement_assessments"):
        return None
    from src.core.requirements.acceptance_sql import SQLAcceptanceRepository

    return SQLAcceptanceRepository(engine)


def actor(user: dict) -> str:
    return str(user.get("user_id") or "local")


class SourceInput(BaseModel):
    source: str = Field(min_length=1, max_length=MAX_SOURCE)


class DraftInput(BaseModel):
    summary: str = Field(min_length=1, max_length=20_000)
    context: str | None = Field(default=None, max_length=50_000)


class ApproveInput(BaseModel):
    revision: str = Field(min_length=64, max_length=64)


class FileAttachment(BaseModel):
    type: Literal["file"]
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=100_000)


class ReferenceAttachment(BaseModel):
    type: Literal["reference"]
    target: str = Field(min_length=1, max_length=200)


class MessageInput(BaseModel):
    message: str = Field(min_length=1, max_length=10_000)
    attachments: list[
        Annotated[FileAttachment | ReferenceAttachment, Field(discriminator="type")]
    ] = Field(default_factory=list, max_length=10)


class RevertInput(BaseModel):
    revision: str = Field(min_length=64, max_length=64)


class ResolveInput(BaseModel):
    revision: str = Field(min_length=64, max_length=64)
    resolution: Literal["contested", "fixed"]
    note: str | None = Field(default=None, max_length=2_000)


def model_for(scope):
    from src.core.model import provider_for
    from src.core.settings.configuration import Configuration

    model = provider_for(Configuration(workspace=scope.get("workspace")))
    if model is None:
        from src.core.mcp.specs import no_model

        raise HTTPException(409, no_model())
    return model


def found(action):
    try:
        return action()
    except SpecNotFound as error:
        raise HTTPException(404, str(error)) from error


@router.post("/compile")
def compile_source(payload: SourceInput, user: dict = Depends(get_current_user)):
    return success_response(compile_spec(payload.source))


@router.get("")
def list_specs(
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
    requirements=Depends(get_requirements),
    acceptance=Depends(optional_acceptance),
):
    from src.core.flowspec.service import overviews

    return success_response(
        overviews(specs, requirements, acceptance, write_scope(user, repo))
    )


@router.put("/{spec_id}")
def save(
    spec_id: str,
    payload: SourceInput,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    try:
        return success_response(
            specs.save(write_scope(user, repo), spec_id, payload.source, actor(user))
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.post("/{spec_id}/draft")
def draft_spec(
    spec_id: str,
    payload: DraftInput,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    from src.core.flowspec.drafting import draft
    from src.core.flowspec.store import check_id

    scope = write_scope(user, repo)
    try:
        check_id(spec_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    model = model_for(scope)
    result = draft(model, payload.summary, payload.context or "")
    saved = specs.save(
        scope, spec_id, result["source"], actor(user), review=result["review"]
    )
    return success_response(saved)


@router.get("/{spec_id}")
def get(
    spec_id: str,
    revision: str = "",
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
    requirements=Depends(get_requirements),
    acceptance=Depends(optional_acceptance),
):
    scope = write_scope(user, repo)
    spec = found(lambda: specs.get(scope, spec_id, revision or None))
    return success_response(with_results(spec, requirements, acceptance, scope))


@router.get("/{spec_id}/history")
def history(
    spec_id: str,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    return success_response(
        found(lambda: specs.history(write_scope(user, repo), spec_id))
    )


@router.get("/{spec_id}/document")
def document(
    spec_id: str,
    revision: str = "",
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    scope = write_scope(user, repo)
    spec = found(lambda: specs.get(scope, spec_id))
    chosen = revision or spec["current_revision"]
    current = found(lambda: specs.get(scope, spec_id, chosen))
    if not current["compiled"]["ok"] and not current["compiled"]["requirements"]:
        raise HTTPException(
            422, "This revision has errors; there is no document until it compiles"
        )
    return success_response(
        {
            "spec": spec_id,
            "revision": chosen,
            "approved": chosen == spec["approved_revision"],
            "markdown": render(current["compiled"]),
        }
    )


@router.post("/{spec_id}/approve")
def approve(
    spec_id: str,
    payload: ApproveInput,
    background: BackgroundTasks,
    repo: str = "",
    narrate: bool = False,
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
    requirements=Depends(get_requirements),
):
    scope = write_scope(user, repo)
    try:
        with acting_as(actor(user)):
            approved = found(
                lambda: approve_spec(
                    specs,
                    requirements,
                    scope,
                    spec_id,
                    payload.revision,
                    actor(user),
                )
            )
    except (SpecConflict, SpecStale) as error:
        raise HTTPException(409, str(error)) from error
    except SpecNotReady as error:
        raise HTTPException(422, str(error)) from error
    if narrate:
        approved = {
            **approved,
            "narration": _narration_after_approval(
                scope, user, spec_id, payload.revision, specs, background
            ),
        }
    return success_response(approved)


def _narration_after_approval(scope, user, spec_id, revision, specs, background):
    try:
        return _narrate(scope, user, spec_id, revision, specs, background)
    except NarrationOff as error:
        return {"state": "off", "message": error.detail}
    except HTTPException as error:
        logger.info(f"Spec {spec_id} approved without narration: {error.detail}")
        return {"state": "failed", "error": str(error.detail)}


def _voice(scope, user: dict):
    from src.core.narration import VoiceError, voice_for
    from src.core.settings.configuration import Configuration

    try:
        return voice_for(
            Configuration(workspace=scope.get("workspace"), user=actor(user))
        )
    except VoiceError as error:
        raise HTTPException(409, str(error)) from error


def _narration(scope, user: dict, spec_id: str, revision: str, specs):
    from src.core.narration import Narration

    spec = found(lambda: specs.get(scope, spec_id))
    chosen = revision or spec["approved_revision"] or spec["current_revision"]
    voice = _voice(scope, user)
    if voice is None:
        return None, chosen
    return Narration(spec_id, chosen, voice.name), chosen


def _narrate(scope, user: dict, spec_id: str, revision: str, specs, background):
    from src.core import narration as narrating

    narration, chosen = _narration(scope, user, spec_id, revision, specs)
    if narration is None:
        raise NarrationOff()
    compiled = found(lambda: specs.get(scope, spec_id, chosen))["compiled"]
    store = narrating.artifacts()
    if not narrating.start(store, scope, narration):
        return narrating.status(store, scope, narration)
    try:
        model = model_for(scope)
        voice = _voice(scope, user)
    except HTTPException:
        store.delete(narration.key(scope, ".started"))
        raise
    background.add_task(
        narrating.narrate, store, scope, narration, compiled, model, voice
    )
    return narrating.status(store, scope, narration)


@router.get("/{spec_id}/narration")
def narration_status(
    spec_id: str,
    revision: str = "",
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    from src.core import narration as narrating

    scope = write_scope(user, repo)
    narration, chosen = _narration(scope, user, spec_id, revision, specs)
    if narration is None:
        return success_response({"state": "off", "revision": chosen})
    found_status = narrating.status(narrating.artifacts(), scope, narration)
    return success_response({"revision": chosen, **found_status})


@router.post("/{spec_id}/narration")
def narrate(
    spec_id: str,
    background: BackgroundTasks,
    revision: str = "",
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    scope = write_scope(user, repo)
    return success_response(_narrate(scope, user, spec_id, revision, specs, background))


@router.get("/{spec_id}/narration/{clip}")
def narration_clip(
    spec_id: str,
    clip: str,
    revision: str = "",
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    from src.core import narration as narrating

    scope = write_scope(user, repo)
    narration, _ = _narration(scope, user, spec_id, revision, specs)
    if narration is None:
        raise HTTPException(404, "Narration is off")
    opened = narrating.clip(narrating.artifacts(), scope, narration, clip)
    if opened is None:
        raise HTTPException(404, "No such clip")
    handle, media_type = opened
    return StreamingResponse(
        handle,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/{spec_id}/conversation")
def conversation(
    spec_id: str,
    repo: str = "",
    user: dict = Depends(get_current_user),
    conversations=Depends(get_conversations),
):
    owner = owner_of(conversations.engine, write_scope(user, repo))
    thread = owner and conversations.find(owner, ("spec", spec_id))
    return success_response(conversations.messages(thread["id"]) if thread else [])


@router.post("/{spec_id}/conversation")
def say(
    spec_id: str,
    payload: MessageInput,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
    conversations=Depends(get_conversations),
    requirements=Depends(get_requirements),
):
    from src.core.flowspec.assistant import converse
    from src.core.flowspec.store import check_id

    scope = write_scope(user, repo)
    try:
        check_id(spec_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    model = model_for(scope)
    if not hasattr(model, "ask_with_tools"):
        raise HTTPException(409, "This workspace's model cannot use tools")
    with acting_as(actor(user)):
        exchange = converse(
            model,
            specs,
            conversations,
            owner_of(conversations.engine, scope, record=True),
            scope,
            spec_id,
            actor(user),
            payload.message,
            [one.model_dump() for one in payload.attachments],
            code=code_access(user),
            requirements=requirements,
        )
    return success_response({"messages": [exchange.asked, exchange.answered]})


@router.post("/{spec_id}/revert")
def revert(
    spec_id: str,
    payload: RevertInput,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    scope = write_scope(user, repo)
    earlier = found(lambda: specs.get(scope, spec_id, payload.revision))
    return success_response(specs.save(scope, spec_id, earlier["source"], actor(user)))


@router.post("/{spec_id}/findings/{index}")
def resolve(
    spec_id: str,
    index: int,
    payload: ResolveInput,
    repo: str = "",
    user: dict = Depends(get_current_user),
    specs=Depends(get_specs),
):
    scope = write_scope(user, repo)
    try:
        return success_response(
            resolve_finding(
                specs,
                scope,
                spec_id,
                payload.revision,
                index,
                payload.resolution,
                payload.note or "",
                actor(user),
            )
        )
    except SpecNotFound as error:
        raise HTTPException(404, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


def code_access(user: dict):
    """The shared code tools over the workspace's repositories: a deployment's
    own index and readers where it registers them, GitHub with the person's
    token otherwise."""
    from src.api.routes.requirements import connected_names
    from src.core.code_index import CodeIndexReader
    from src.core.scope import Scope
    from src.core.search import CodeReader, CodeTools, FirstReader, Searcher
    from src.core.services import service_registry

    hosted = None
    if user.get("github_token"):
        from src.integrations.github.code import GitHubCode

        hosted = GitHubCode(user["github_token"])

    def registered(interface, otherwise=None):
        try:
            return service_registry.resolve(interface)
        except LookupError:
            return otherwise

    return CodeTools(
        {
            name: Scope.from_mapping({"provider": "github", "repository": name})
            for name in connected_names(user)
        },
        searcher=registered(Searcher),
        reader=FirstReader(registered(CodeReader), hosted),
        index=registered(CodeIndexReader),
        host=hosted,
    )
