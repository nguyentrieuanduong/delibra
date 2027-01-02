"""Session CRUD and round-history routes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response

from app import pi_sessions
from app.agent_defaults import EFFORT_LEVELS, typed_model
from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.agents.pi import PiAdapter
from app.models import Project, SessionConfig
from app.pi_turns import known_servers, split_choice
from app.platform_support import code_execution_refusal
from app.project_routing import request_project
from app.prompts import pass_template
from app.routes.auto import project_auto_record
from app.routes.chat import sidebar_response
from app.routes.projects import _writable_roots_field, render_refusal, settings_tab_url
from app.routes.requests import round_access_sections
from app.security import (
    CODE_EXECUTION_HERE,
    is_loopback_client,
    validate_agent_name,
    validate_field,
)
from app.storage import (
    ConflictError,
    NotFoundError,
    ProjectStore,
    StorageError,
    merge_writable_roots,
    normalize_writable_roots,
    utc_now,
    validate_id,
)
from app.urls import project_url
from app.views import accepts_notes, agent_views, chat_notes_context, round_views


router = APIRouter()


def _resume_after_config_change(agent: str) -> bool:
    capabilities = {
        "claude": ClaudeAdapter.RESUME_AFTER_CONFIG_CHANGE,
        "codex": CodexAdapter.RESUME_AFTER_CONFIG_CHANGE,
        "pi": PiAdapter.RESUME_AFTER_CONFIG_CHANGE,
    }
    return capabilities[agent]


def _validated_configuration(
    agent: str,
    model: str,
    effort: str,
    role_instructions: str,
) -> tuple[str, str, str, str]:
    effort_levels = EFFORT_LEVELS
    if agent not in effort_levels:
        raise HTTPException(status_code=422, detail="Agent must be claude, codex or pi")
    # Empty means the CLI's own default model (user decision 2026-11-18).
    model = validate_field(model, "Model", maximum=200, allow_empty=True)
    try:
        model = typed_model(model)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if effort not in effort_levels[agent]:
        allowed = ", ".join(effort_levels[agent])
        raise HTTPException(
            status_code=422,
            detail=f"Effort for {agent} must be one of: {allowed}",
        )
    role_instructions = validate_field(
        role_instructions,
        "Role instructions",
        maximum=20_000,
        allow_empty=True,
    )
    return agent, model, effort, role_instructions


PI_NO_SHELL = "Pi agents have no shell yet, so code execution can't be switched on for them"


def _chosen_agent(request: Request, choice: str, saved: SessionConfig | None = None) -> tuple[str, str]:
    """The agent type and, for Pi, its model server. A removed server is no reason to refuse the agent's other fields."""

    agent, server = split_choice(choice)
    if agent != "pi":
        return choice, ""
    if saved is not None and (agent, server) == (saved.agent, saved.server):
        return agent, server
    if not server:
        raise HTTPException(status_code=422, detail="Choose a model server for Pi; add one in Settings → Agents")
    if server not in known_servers(request.app.state.settings.home):
        raise HTTPException(status_code=422, detail="This model server no longer exists")
    return agent, server


# An agent's writable roots widen what it may write: this machine only (user
# decision 2026-11-18). Network clients may still create and edit agents.
AGENT_ROOTS_HERE = "Only this machine can change an agent's writable roots"


def _refuse_agent_roots() -> None:
    raise HTTPException(status_code=403, detail=AGENT_ROOTS_HERE)


def _refuse_code_execution() -> None:
    raise HTTPException(status_code=403, detail=CODE_EXECUTION_HERE)


async def _refused(reason: str) -> Response:
    """An agent form's action that only refuses, so _on_agents_tab shows the pop-up."""

    raise StorageError(reason)


def _typed_roots(request: Request, roots: str, create_missing: bool) -> dict[str, str]:
    """The roots to show again after a refusal: what was typed, on this machine only.

    A network viewer's box is read-only, so a refused (stale) page shows the saved
    roots again; resending it then keeps them and saves the other fields.
    """

    if not is_loopback_client(request):
        return {}
    return {
        "writable_roots": roots,
        "create_missing_writable_roots": "true" if create_missing else "",
    }


def _roots_differ(sent: str, saved: list[str]) -> bool:
    """Whether a submitted roots box changes the saved list (an invalid one does)."""

    try:
        return _writable_roots_field(sent) != normalize_writable_roots(saved)
    except (HTTPException, StorageError):
        return True


def _back_to_agents_tab(project: Project) -> RedirectResponse:
    """Agent forms on the settings page send return_to=settings and land on Agents."""

    return RedirectResponse(settings_tab_url(project.name, "agents"), status_code=303)


async def _on_agents_tab(
    request: Request,
    project_id: str,
    return_to: str,
    typed: dict[str, str],
    action: Awaitable[Response],
) -> Response:
    """Run an agent form; from the Agents tab (return_to=settings) a refusal
    re-renders that tab with the pop-up and `typed`. Elsewhere (the chat page)
    every answer is unchanged, and a gone project or other HTTP error keeps its own."""

    try:
        return await action
    except (HTTPException, StorageError) as exc:
        shown = (
            exc.status_code in (403, 409, 422)
            if isinstance(exc, HTTPException)
            else not isinstance(exc, NotFoundError)
        )
        if return_to != "settings" or not shown:
            raise
        return await render_refusal(
            request, request_project(request, project_id), "agents", exc, typed
        )


@router.post("/projects/{project_id}/sessions")
async def create_session(
    request: Request,
    project_id: str,
    name: str = Form(...),
    agent: str = Form(...),
    model: str = Form(""),  # empty: the CLI default model
    effort: str = Form(...),
    role_instructions: str = Form(""),
    writable_roots: str = Form(""),
    create_missing_writable_roots: bool = Form(False),
    code_execution: bool = Form(False),
    web_access: bool = Form(False),
    # Only "settings" changes the redirect (to the Agents tab); anything else is ignored.
    return_to: str = Form(""),
):
    typed = {
        "form": "create", "web_access": "true" if web_access else "", "name": name, "agent": agent, "model": model, "effort": effort,
        "role_instructions": role_instructions,
    } | _typed_roots(request, writable_roots, create_missing_writable_roots) | (
        {"code_execution": "true" if code_execution else ""} if is_loopback_client(request) else {}
    )
    if code_execution and is_loopback_client(request) and (refusal := code_execution_refusal()):
        return await _on_agents_tab(request, project_id, return_to, typed, _refused(refusal))
    return await _on_agents_tab(request, project_id, return_to, typed, _create_session(
        request, project_id, name, agent, model, effort, role_instructions,
        writable_roots, create_missing_writable_roots, return_to, code_execution, web_access,
    ))


async def _create_session(
    request: Request,
    project_id: str,
    name: str,
    agent: str,
    model: str,
    effort: str,
    role_instructions: str,
    writable_roots: str,
    create_missing_writable_roots: bool,
    return_to: str,
    code_execution: bool,
    web_access: bool,
):
    if (writable_roots.strip() or create_missing_writable_roots) and not is_loopback_client(request):
        _refuse_agent_roots()
    if code_execution and not is_loopback_client(request):
        _refuse_code_execution()
    name = validate_agent_name(name)
    agent, server = _chosen_agent(request, agent)
    if code_execution and agent == "pi":
        raise ConflictError(PI_NO_SHELL)
    agent, model, effort, role_instructions = _validated_configuration(
        agent, model, effort, role_instructions
    )
    project = request_project(request, project_id)
    resolved_project_id = project.id
    session_id = uuid4().hex
    async with request.app.state.locks.project_sessions(
        resolved_project_id,
        [session_id],
    ):
        project = request.app.state.registry.get(resolved_project_id)
        store = ProjectStore(project)
        # Creating is allowed during Auto (user decision 2026-11-18): a run's
        # participants are fixed when it starts, so the new agent never joins it.
        # An active run whose record cannot be read still refuses, actionably.
        store.require_active_auto_readable()
        validated_writable_roots = store.validate_session_writable_roots(
            _writable_roots_field(writable_roots),
            create_missing=create_missing_writable_roots,
        )
        config = SessionConfig(
            id=session_id,
            name=name,
            agent=agent,
            model=model,
            effort=effort,
            role_instructions=role_instructions,
            cli_session_id=None,
            status="idle",
            created_at=utc_now(),
            rounds=[],
            writable_roots=validated_writable_roots,
            create_missing_writable_roots=create_missing_writable_roots,
            code_execution=code_execution,
            server=server,
            web_access=web_access and agent == "pi",  # the others have web tools of their own
        )
        store.create_session(config)
    if request.headers.get("HX-Request") == "true":
        return sidebar_response(
            request,
            project,
            selected_id=session_id,
            composer_oob=True,
            headers={
                "HX-Push-Url": project_url(
                    project.name,
                    f"/chat?agent={session_id}",
                )
            },
        )
    if return_to == "settings":
        return _back_to_agents_tab(project)
    return RedirectResponse(
        project_url(project.name, f"/chat?agent={session_id}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/sessions/{session_id}/edit")
async def edit_session(
    request: Request,
    project_id: str,
    session_id: str,
    name: str | None = Form(None),
    agent: str | None = Form(None),
    model: str | None = Form(None),
    effort: str | None = Form(None),
    role_instructions: str | None = Form(None),
    writable_roots: str | None = Form(None),
    # Read only with the roots it governs: an unticked box sends nothing, so
    # a form without the roots field must leave the tick alone.
    create_missing_writable_roots: bool = Form(False),
    # Read only with the roots box it sits under, like the create-missing tick.
    code_execution: bool = Form(False),
    web_access: bool = Form(False),
    return_to: str = Form(""),
    selected_agent: str | None = Query(None, alias="agent"),
):
    # From the form itself: FastAPI hands an emptied box over as None.
    sent = await request.form()
    typed = {"form": f"edit:{session_id}"} | {
        key: str(sent[key])
        for key in ("agent", "model", "effort", "role_instructions")
        if key in sent
    }
    if "writable_roots" in sent:
        typed |= _typed_roots(request, str(sent["writable_roots"]), create_missing_writable_roots)
        if is_loopback_client(request):
            typed["code_execution"] = "true" if code_execution else ""
    # An unticked box sends nothing, so the form says that it has one.
    wanted_web = web_access if {"web_access", "web_access_shown"} & sent.keys() else None
    if wanted_web is not None:
        typed["web_access"] = "true" if wanted_web else ""
    if "model" in sent:
        model = str(sent["model"])  # an emptied box is a choice: the CLI default (review round 1)
    # An unticked box sends nothing: only a form with the roots box decides it.
    # A network form's box is disabled, so it sends nothing and changes nothing.
    wanted_code = code_execution if "writable_roots" in sent and is_loopback_client(request) else None
    if wanted_code is not None and (refusal := code_execution_refusal()):
        # Ubuntu U1: the form has no checkbox here, so saving it leaves a flag copied
        # from macOS as it is; asking to switch it on is refused.
        if wanted_code:
            return await _on_agents_tab(request, project_id, return_to, typed, _refused(refusal))
        wanted_code = None
    return await _on_agents_tab(request, project_id, return_to, typed, _edit_session(
        request, project_id, session_id, name, agent, model, effort, role_instructions,
        writable_roots, create_missing_writable_roots, return_to, selected_agent,
        wanted_code, refuse_code="code_execution" in sent and not is_loopback_client(request), web_access=wanted_web,
    ))


def _project_agent(store: ProjectStore, session_id: str) -> SessionConfig:
    """An agent the user manages. A workflow's copy of one is steered only on the workflow's page,
    where the check counts every agent of the run (R7)."""

    config = store.load_session(session_id)
    if config.workflow is not None:
        raise ConflictError("This conversation belongs to a workflow; use the workflow page")
    return config


async def _edit_session(
    request: Request,
    project_id: str,
    session_id: str,
    name: str | None,
    agent: str | None,
    model: str | None,
    effort: str | None,
    role_instructions: str | None,
    writable_roots: str | None,
    create_missing_writable_roots: bool,
    return_to: str,
    selected_agent: str | None,
    code_execution: bool | None = None,
    *,
    refuse_code: bool = False,
    web_access: bool | None = None,
):
    if writable_roots is None:
        submitted_form = await request.form()
        if "writable_roots" in submitted_form:
            submitted_writable_roots = submitted_form["writable_roots"]
            if not isinstance(submitted_writable_roots, str):
                raise HTTPException(
                    status_code=422,
                    detail="Writable roots must be text",
                )
            writable_roots = submitted_writable_roots
    supplied_configuration = any(
        value is not None
        for value in (agent, model, effort, role_instructions, writable_roots)
    )
    project = request_project(request, project_id)
    resolved_project_id = project.id
    async with request.app.state.locks.project_sessions(
        resolved_project_id,
        [session_id],
    ):
        project = request.app.state.registry.get(resolved_project_id)
        store = ProjectStore(project)
        store.require_auto_inactive()
        config = _project_agent(store, session_id)
        if config.status == "running":
            raise ConflictError("cannot edit a running session")
        if refuse_code:
            _refuse_code_execution()
        if not is_loopback_client(request) and (
            create_missing_writable_roots or writable_roots is not None
        ):
            if create_missing_writable_roots or _roots_differ(writable_roots, config.writable_roots):
                _refuse_agent_roots()
            # The same roots from a network form (it has no tick): leave the roots
            # and their create-missing tick as they are.
            writable_roots = None
        project_writable_roots = store.effective_writable_roots()
        old_effective_writable_roots = (
            merge_writable_roots(project_writable_roots, config.writable_roots)
            if writable_roots is not None
            else None
        )
        if writable_roots is not None:
            config.writable_roots = store.validate_session_writable_roots(
                _writable_roots_field(writable_roots),
                create_missing=create_missing_writable_roots,
            )
            config.create_missing_writable_roots = create_missing_writable_roots
        if name is not None and validate_agent_name(name) != config.name:
            raise ConflictError("agent name is immutable")
        if config.rounds:
            if agent is not None and _chosen_agent(request, agent, config) != (config.agent, config.server):
                raise ConflictError("the agent cannot change after the first round")
            if (
                role_instructions is not None
                and role_instructions != config.role_instructions
            ):
                raise ConflictError(
                    "role instructions cannot change after the first round"
                )
            updated = _validated_configuration(
                config.agent,
                model if model is not None else config.model,
                effort if effort is not None else config.effort,
                config.role_instructions,
            )
            model_changed = updated[1] != config.model
            effort_changed = updated[2] != config.effort
            config.model = updated[1]
            config.effort = updated[2]
            if model_changed:
                # A window measured against one model does not describe
                # another. This is unconditional on purpose: whether to keep
                # the native session is a separate provider-policy decision,
                # and its branch below never runs for either built-in adapter.
                config.context_observation = None
            if (
                (model_changed or effort_changed)
                and not _resume_after_config_change(config.agent)
            ):
                config.cli_session_id = None
        elif supplied_configuration:
            chosen, server = (config.agent, config.server) if agent is None else _chosen_agent(request, agent, config)
            if server != config.server:
                config.server, config.server_url = server, ""  # an address is approved for one server
            updated = _validated_configuration(
                chosen,
                model if model is not None else config.model,
                effort if effort is not None else config.effort,
                (
                    role_instructions
                    if role_instructions is not None
                    else config.role_instructions
                ),
            )
            config.agent, config.model, config.effort, config.role_instructions = updated
        new_effective_writable_roots = (
            merge_writable_roots(project_writable_roots, config.writable_roots)
            if old_effective_writable_roots is not None
            else None
        )
        writable_roots_changed = (
            old_effective_writable_roots is not None
            and old_effective_writable_roots != new_effective_writable_roots
        )
        if writable_roots_changed:
            config.cli_session_id = None
        if config.agent == "pi" and (config.code_execution if code_execution is None else code_execution):
            raise ConflictError(PI_NO_SHELL)
        # Pi gets its tools and rules anew on every turn, so its chat goes on.
        had_web = config.web_access
        config.web_access = config.agent == "pi" and (config.web_access if web_access is None else web_access)
        code_changed = code_execution is not None and code_execution != config.code_execution
        if code_changed:
            # The tools and sandbox change, so the next reply starts a fresh
            # provider session from staged history (design, Native resume).
            config.code_execution = code_execution
            config.cli_session_id = None
            config.context_observation = None
        store.save_session(config, replace_recovery=writable_roots_changed or code_changed or had_web and not config.web_access)
    if request.headers.get("HX-Request") == "true":
        return sidebar_response(
            request,
            project,
            selected_id=selected_agent or session_id,
            composer_oob=True,
        )
    if return_to == "settings":
        return _back_to_agents_tab(project)
    return RedirectResponse(
        project_url(project.name, f"/sessions/{session_id}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/sessions/{session_id}/permanent-name")
async def set_permanent_session_name(
    request: Request,
    project_id: str,
    session_id: str,
    name: str = Form(...),
    return_to: str = Form(""),
):
    return await _on_agents_tab(
        request, project_id, return_to, {"form": f"name:{session_id}", "name": name},
        _set_permanent_session_name(request, project_id, session_id, name, return_to),
    )


async def _set_permanent_session_name(
    request: Request,
    project_id: str,
    session_id: str,
    name: str,
    return_to: str,
):
    validate_id(session_id, "session id")
    name = validate_agent_name(name)
    project = request_project(request, project_id)
    resolved_project_id = project.id
    async with request.app.state.locks.project_sessions(
        resolved_project_id,
        [session_id],
    ):
        project = request.app.state.registry.get(resolved_project_id)
        store = ProjectStore(project)
        store.require_auto_inactive()
        config = _project_agent(store, session_id)
        if config.status == "running":
            raise ConflictError("cannot name a running session")
        store.set_legacy_session_name(session_id, name)
    if return_to == "settings":
        return _back_to_agents_tab(project)
    return RedirectResponse(
        project_url(project.name, "/settings"),
        status_code=303,
    )


@router.post("/projects/{project_id}/sessions/{session_id}/context/clear")
async def clear_session_context(
    request: Request,
    project_id: str,
    session_id: str,
    agent: str | None = Query(None),
):
    """Retire this session's context without spending a provider call."""

    validate_id(session_id, "session id")
    project = request_project(request, project_id)
    await request.app.state.manager.clear_context(project.id, session_id)
    return sidebar_response(
        request,
        request.app.state.registry.get(project.id),
        selected_id=agent or session_id,
        composer_oob=False,
    )


@router.post("/projects/{project_id}/sessions/{session_id}/continue-here")
async def continue_here(
    request: Request, project_id: str, session_id: str, address: str = Form(...), agent: str | None = Query(None),
):
    """The user agreed that this agent's chat goes to the new address of its model server."""

    validate_id(session_id, "session id")
    project = request_project(request, project_id)
    await request.app.state.manager.continue_on_server(project.id, session_id, address)
    return sidebar_response(
        request, request.app.state.registry.get(project.id), selected_id=agent or session_id, composer_oob=False)


@router.post("/projects/{project_id}/sessions/{session_id}/delete")
async def delete_session(
    request: Request,
    project_id: str,
    session_id: str,
    return_to: str = Form(""),
):
    return await _on_agents_tab(
        request, project_id, return_to, {},
        _delete_session(request, project_id, session_id, return_to),
    )


async def _delete_session(
    request: Request,
    project_id: str,
    session_id: str,
    return_to: str,
):
    project = request_project(request, project_id)
    resolved_project_id = project.id
    async with request.app.state.locks.project_sessions(
        resolved_project_id,
        [session_id],
    ):
        project = request.app.state.registry.get(resolved_project_id)
        store = ProjectStore(project)
        store.require_auto_inactive()
        _project_agent(store, session_id)
        store.delete_session(session_id)
        await asyncio.to_thread(
            pi_sessions.forget, request.app.state.settings.home, project=resolved_project_id, agent=session_id)
    if return_to == "settings":
        return _back_to_agents_tab(project)
    return RedirectResponse(project_url(project.name), status_code=303)


@router.get("/projects/{project_id}/sessions/{session_id}")
async def session_page(request: Request, project_id: str, session_id: str):
    project = request_project(request, project_id)
    resolved_project_id = project.id
    store = ProjectStore(project)
    session = store.load_session(session_id)
    sessions = store.list_sessions()
    active_key = request.app.state.manager.active_key(resolved_project_id, session_id)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="session.html",
        context={
            "project": project,
            "session": session,
            "rounds": round_views(store, session_id),
            "sessions": sessions,
            "active_key": active_key,
            "auto_active": store.active_auto_run_id() is not None,
            "health": request.app.state.health,
            "pass_prompt_template": pass_template(request.app.state.settings.home, store),
        },
    )


@router.get("/projects/{project_id}/sessions/{session_id}/rounds/{round_n}")
async def round_fragment(
    request: Request,
    project_id: str,
    session_id: str,
    round_n: int,
    display: str | None = Query(None, alias="view"),
):
    project = request_project(request, project_id)
    store = ProjectStore(project)
    session = store.load_session(session_id)
    sessions = store.list_sessions()
    view = next(
        (item for item in round_views(store, session_id) if item["n"] == round_n),
        None,
    )
    if view is None:
        raise NotFoundError(f"round not found: {round_n}")
    chat_view = display == "chat"
    if chat_view:
        round_access_sections(request, project, [view], session_id)
    # Only the chat view has a sidebar to refresh; the session page does not.
    # Project only the affected card: agent_views reads each supplied session's
    # latest output artifact, so passing every session adds unrelated I/O.
    card = agent_views(store, [session], None)[0] if chat_view else None
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="_round.html",
        context={
            "project": project,
            "session": session,
            "session_id": session_id,
            "round": view,
            "sessions": sessions,
            "chat_view": chat_view,
            "agent_card_oob": chat_view,
            "agent_view": card,
            "auto_active": store.active_auto_run_id() is not None,
            "pass_prompt_template": pass_template(request.app.state.settings.home, store),
            **(
                chat_notes_context(
                    store,
                    session,
                    auto_active=store.active_auto_run_id() is not None,
                    auto_open=accepts_notes(project_auto_record(request, project.id).record),
                )
                if chat_view
                else {}
            ),
            "chat_notes_oob": chat_view,
        },
    )
