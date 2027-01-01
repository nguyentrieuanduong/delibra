"""A project's workflows: start one, follow it and steer it."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.models import Project, RunKey
from app.project_routing import request_project
from app.routes.guards import require_local_for_agents, require_local_for_workflow
from app.routes.settings import _sentence
from app.security import is_loopback_client
from app.storage import NotFoundError, ProjectStore, StorageError
from app.urls import project_url
from app.views import round_views
from app.workflow_forms import OPTION_TEXTS, RECORD_TEXTS
from app.workflow_library import WorkflowLibrary
from app.workflow_manager import WorkflowManager
from app.workflow_runs import WorkflowRun
from app.workflow_views import alone_agents, change_context, run_context, start_context, turn_of
from app.workflows import used_roles

router = APIRouter()


def _manager(request: Request) -> WorkflowManager:
    return request.app.state.workflow_manager


async def _start_page(request: Request, project: Project, workflow_id: str | None, *, error: str | None = None,
                      typed: dict[str, Any] | None = None, status_code: int = 200) -> HTMLResponse:
    store = ProjectStore(project)
    context = await asyncio.to_thread(start_context, request.app.state.settings.home, store, workflow_id)
    alone = await asyncio.to_thread(alone_agents, store, context["agents"], _manager(request).access)
    return request.app.state.templates.TemplateResponse(
        request=request, name="workflows.html", status_code=status_code,
        context={"project": project, "error": error, "typed": typed or {}, "alone_agents": alone, **context},
    )


@router.get("/projects/{project_id}/workflows", response_class=HTMLResponse)
async def project_workflows(request: Request, project_id: str, workflow: str | None = None):
    return await _start_page(request, request_project(request, project_id), workflow)


@router.post("/projects/{project_id}/workflows", response_class=HTMLResponse)
async def start_workflow(request: Request, project_id: str):
    project = request_project(request, project_id)
    form = await request.form()
    workflow_id, topic = str(form.get("workflow", "")), str(form.get("topic", ""))
    workflow = await asyncio.to_thread(WorkflowLibrary(request.app.state.settings.home).get, workflow_id)
    chosen = {role: str(form.get(f"agent_{index}", "")) for index, role in enumerate(used_roles(workflow))}
    require_local_for_agents(request, ProjectStore(project), chosen.values())
    try:
        run = await _manager(request).start(project.id, workflow, topic, chosen, local=is_loopback_client(request),
                                           limits=_limits(form), auto_branches=_auto_branches(form))
    except StorageError as exc:
        return await _start_page(request, project, workflow_id, error=_sentence(str(exc)),
                                 typed={"topic": topic, "agents": chosen, "form": dict(form)}, status_code=422)
    return RedirectResponse(_run_url(project, run.number), status_code=303)


def _run_url(project: Project, number: int) -> str:
    return project_url(project.name, f"/workflows/{number}")


def _run_page(request: Request, project: Project, number: int, name: str) -> HTMLResponse:
    manager = _manager(request)
    run = manager.get(project.id, number)
    store = ProjectStore(project)
    sessions = [item for item in store.list_all_sessions()
                if item.id in {agent.session_id for agent in run.agents.values()}]
    context = run_context(run, busy=manager.busy_tasks(project.id, number),
                          waiting=manager.pool.waiting_sessions(project.id),
                          questions=manager.questions(manager.files(project.id), run).load().questions)
    live = {item.id: item for item in store.list_workflow_sessions()
            if any(turn.session_id == item.id for task in run.tasks.values() for turn in task.active())}
    return request.app.state.templates.TemplateResponse(
        request=request, name=name,
        context={"project": project, "live_sessions": live, "live_key": RunKey, "run_url": _run_url(project, number),
                 "alone_agents": alone_agents(store, sessions, manager.access), **context},
    )


@router.get("/projects/{project_id}/workflows/{number}", response_class=HTMLResponse)
async def workflow_run(request: Request, project_id: str, number: int):
    return _run_page(request, request_project(request, project_id), number, "workflow_run.html")


@router.get("/projects/{project_id}/workflows/{number}/status", response_class=HTMLResponse)
async def workflow_run_status(request: Request, project_id: str, number: int):
    return _run_page(request, request_project(request, project_id), number, "_workflow_status.html")


@router.get("/projects/{project_id}/workflows/{number}/turns/{session_id}/{round_n}", response_class=HTMLResponse)
async def workflow_turn(request: Request, project_id: str, number: int, session_id: str, round_n: int):
    project = request_project(request, project_id)
    turn = turn_of(_manager(request).get(project.id, number), session_id, round_n)
    store = ProjectStore(project)

    def read() -> tuple[Any, dict[str, Any]]:
        view = next((item for item in round_views(store, turn.session_id, auto_numbers={})
                     if item["n"] == turn.round_n), None)
        if view is None:
            raise NotFoundError("turn not found")
        return store.load_session(turn.session_id), view

    session, view = await asyncio.to_thread(read)
    return request.app.state.templates.TemplateResponse(
        request=request, name="_round.html",
        context={"project": project, "session": session, "session_id": session.id, "round": view, "sessions": [],
                 "chat_view": False},
    )


def _steering(request: Request, project_id: str, number: int) -> tuple[Project, WorkflowRun]:
    """For every action that starts or steers a turn: all of the run's agents count (R7)."""

    project = request_project(request, project_id)
    run = _manager(request).get(project.id, number)
    require_local_for_workflow(request, ProjectStore(project), run)
    return project, run


def _done() -> Response:
    return Response(status_code=204)  # the page hears `workflow` on /events and draws itself again


RUN = "/projects/{project_id}/workflows/{number}"
TASK = RUN + "/tasks/{task_id}"


@router.get(RUN + "/paths/{path}", response_class=HTMLResponse)
async def change_path(request: Request, project_id: str, number: int, path: int):
    """Go back, branch or close: a page of its own, so the run's updates never touch what is typed."""

    project = request_project(request, project_id)
    run = _manager(request).get(project.id, number)
    if run.status in ("done", "stopped"):
        return RedirectResponse(_run_url(project, number), status_code=303)
    return request.app.state.templates.TemplateResponse(
        request=request, name="workflow_path.html",
        context={"project": project, "run_url": _run_url(project, number), **change_context(run, path)})


def _changed(project: Project, number: int) -> Response:
    return Response(status_code=204, headers={"HX-Redirect": _run_url(project, number)})


def _chosen(boxes: list[str]) -> dict[str, str]:
    """The ticked tasks, each with the state in which the page showed it."""

    return {name: shown for name, _colon, shown in (box.partition(":") for box in boxes)}


@router.post(RUN + "/return")
async def go_back(request: Request, project_id: str, number: int, task: list[str] = Form([]),
                  question: str = Form(""), returns: int = Form(0)):
    project, _run = _steering(request, project_id, number)
    await _manager(request).go_back(project.id, number, _chosen(task), question, returns=returns)
    return _changed(project, number)


@router.post(RUN + "/branch")
async def branch(request: Request, project_id: str, number: int, task: list[str] = Form([]),
                 name: str = Form(""), question: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).branch(project.id, number, _chosen(task), name, question)
    return _changed(project, number)


@router.post(RUN + "/paths/{path}/close")
async def close_path(request: Request, project_id: str, number: int, path: int, reason: str = Form("")):
    project, _run = _steering(request, project_id, number)  # closing can start the comparison
    await _manager(request).close_path(project.id, number, path, reason)
    return _changed(project, number)


@router.post(RUN + "/pause")
async def pause_run(request: Request, project_id: str, number: int):
    await _manager(request).pause(request_project(request, project_id).id, number)
    return _done()


@router.post(RUN + "/end")
async def end_run(request: Request, project_id: str, number: int):
    await _manager(request).end(request_project(request, project_id).id, number)
    return _done()


@router.post(RUN + "/resume")
async def resume_run(request: Request, project_id: str, number: int):
    project, _run = _steering(request, project_id, number)
    await _manager(request).resume(project.id, number, local=is_loopback_client(request))
    return _done()


@router.post(RUN + "/approve/{item_id}")
async def approve_stage(request: Request, project_id: str, number: int, item_id: str, shown: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).approve_stage(project.id, number, item_id, shown=shown)
    return _done()


@router.post(TASK + "/stop")
async def stop_task(request: Request, project_id: str, number: int, task_id: str):
    await _manager(request).stop_task(request_project(request, project_id).id, number, task_id)
    return _done()


@router.post(TASK + "/retry")
async def retry_task(request: Request, project_id: str, number: int, task_id: str):
    project, _run = _steering(request, project_id, number)
    await _manager(request).retry(project.id, number, task_id)
    return _done()


@router.post(TASK + "/cycles")
async def add_cycles(request: Request, project_id: str, number: int, task_id: str, cycles: int = Form(...)):
    project, _run = _steering(request, project_id, number)
    await _manager(request).add_cycles(project.id, number, task_id, cycles)
    return _done()


@router.post(TASK + "/message")
async def send_message(request: Request, project_id: str, number: int, task_id: str,
                       text: str = Form(""), role: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).ask(project.id, number, task_id, role or None, text)
    return _done()


@router.post(TASK + "/note")
async def add_note(request: Request, project_id: str, number: int, task_id: str, text: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).note(project.id, number, task_id, text)
    return _done()


def _whole(value: object, label: str) -> int | None:
    """A number typed in a form; None when left empty."""

    text = str(value or "").strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < 5):
        raise StorageError(f"{label} must be a whole number")
    return int(text)


def _typed(form: Any, name: str) -> list[str]:
    return [value if isinstance(value, str) else "" for value in form.getlist(name)]


def _limits(form: Any) -> dict[str, int | None]:
    """The numbers of runs. One the page showed (`limit_was`) and the user left alone is not sent on:
    it may have changed elsewhere since."""

    typed = {key.removeprefix("limit."): value for key, value in form.multi_items() if key.startswith("limit.")}
    return {name: _whole(value, "The number of runs") for name, value in typed.items()
            if value != form.get(f"limit_was.{name}")}


def _typed_record(form: Any) -> dict[str, Any] | None:
    """The decision record as edited; None when the user left all of it empty."""

    names = _typed(form, "option_name")
    columns = {key: _typed(form, f"option_{key}") for key in (*(key for key, _ in OPTION_TEXTS), "sources")}
    if any(len(column) != len(names) for column in columns.values()):
        raise StorageError("The form is incomplete; reload the page")
    options = []
    for place, name in enumerate(names):
        cells = {key: column[place] for key, column in columns.items()}
        if name.strip() or any(cell.strip() for cell in cells.values()):
            sources = _lines(cells.pop("sources"))
            options.append({"name": name, **cells, "sources": sources})
    texts = {key: str(form.get(f"record_{key}", "")) for key, _ in RECORD_TEXTS}
    return {**texts, "options": options} if options or any(text.strip() for text in texts.values()) else None


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _typed_items(form: Any) -> dict[str, Any]:
    titles, aspects, sources = (_typed(form, f"item_{name}") for name in ("title", "aspects", "sources"))
    if not len(titles) == len(aspects) == len(sources):
        raise StorageError("The form is incomplete; reload the page")
    return {"items": [{"title": title, "aspects": _lines(lines), "sources": _lines(places)}
                      for title, lines, places in zip(titles, aspects, sources)
                      if title.strip() or lines.strip() or places.strip()]}


def _auto_branches(form: Any) -> int:
    if form.get("branches") != "true":
        return 0
    allowed = _whole(form.get("auto_branches"), "The number of branches")
    if not allowed:
        raise StorageError("Say how many branches the agents may create, or untick the box")
    return allowed


@router.post(TASK + "/follow")
async def follow_review(request: Request, project_id: str, number: int, task_id: str, shown: int = Form(...),
                        attempt: int = Form(...)):
    project, _run = _steering(request, project_id, number)
    await _manager(request).follow_review(project.id, number, task_id, shown=shown, attempt=attempt)
    return _done()


@router.post(TASK + "/approve")
async def approve_task(request: Request, project_id: str, number: int, task_id: str):
    form = await request.form()  # it can take long to arrive: who may act is checked after it
    project, _run = _steering(request, project_id, number)
    shown, attempt = _whole(form.get("shown"), "shown"), _whole(form.get("attempt"), "attempt")
    if shown is None or attempt is None:
        raise StorageError("The form is incomplete; reload the page")
    await _manager(request).approve(
        project.id, number, task_id, shown=shown, attempt=attempt, choice=str(form.get("choice", "")),
        reason=str(form.get("reason", "")), constraints=str(form.get("constraints", "")),
        action=str(form.get("next_step", "approve")), record=_typed_record(form), items=_typed_items(form),
        limits=_limits(form), accepted=[number for value in _typed(form, "accept")
                                        if (number := _whole(value, "A path")) is not None],
        report=str(form.get("report", "joint")))
    return _done()


@router.post(RUN + "/questions/{question_id}")
async def answer_question(request: Request, project_id: str, number: int, question_id: str,
                          answer: str = Form(""), dismiss: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).answer(project.id, number, question_id, None if dismiss == "true" else answer)
    return _done()


@router.post(RUN + "/continue-here")
async def continue_here(request: Request, project_id: str, number: int, role: str = Form(...), address: str = Form(...)):
    project, _run = _steering(request, project_id, number)
    await _manager(request).continue_on_server(project.id, number, role, address)
    return _done()


@router.post(RUN + "/lists/{key}")
async def write_list(request: Request, project_id: str, number: int, key: str):
    form = await request.form()
    project, _run = _steering(request, project_id, number)
    await _manager(request).write_list(project.id, number, key, _typed_items(form))
    return _done()


@router.post(RUN + "/lists/{key}/extra")
async def settle_extra(request: Request, project_id: str, number: int, key: str,
                       shown: str = Form(...), allow: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).settle_extra(project.id, number, key, shown=shown, allow=allow == "true")
    return _done()


@router.post(RUN + "/changes/{proposal_id}")
async def decide_change(request: Request, project_id: str, number: int, proposal_id: int, approve: str = Form("")):
    project, _run = _steering(request, project_id, number)
    await _manager(request).decide_change(project.id, number, proposal_id, approve=approve == "true")
    return _done()
