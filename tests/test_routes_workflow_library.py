"""Settings → Workflows over HTTP."""

from __future__ import annotations

from app.config import read_workflow_pools
from app.workflow_library import WorkflowLibrary
from tests.test_workflow_form import as_form
from tests.test_workflow_wiring import LAN, Site, approval_site, definition, task  # noqa: F401  (a fixture)


def test_the_editor_changes_a_draft_and_saves_only_on_save(approval_site: Site) -> None:
    site, url = approval_site, "/settings/workflows/mine"
    fields = as_form(definition(task("a", approval=True), task("b", agents=["Second"])).to_dict())
    with site.client() as client:
        assert "Same as workflow (Lead, Second)" in client.get(url).text
        draft = client.post(f"{url}/draft", data=_multi([*fields.multi_items(), ("operation", "remove:b")]))
        assert draft.status_code == 200 and "Task a" in draft.text and "Task b" not in draft.text
        assert len(WorkflowLibrary(site.home).get("mine").stages[0].items) == 2
        renamed = [(key, "Renamed" if key == "name" else value) for key, value in fields.multi_items()]
        assert client.post(url, data=_multi(renamed)).status_code == 303
        assert WorkflowLibrary(site.home).get("mine").name == "Renamed"
        empty = [(key, "" if key == "a.name" else value) for key, value in renamed]
        refused = client.post(url, data=_multi(empty))
        assert refused.status_code == 422 and "Task name must not be empty" in refused.text
        assert client.post(f"{url}/delete").status_code == 303
        assert client.post(url, data=_multi(renamed)).status_code == 404


def _multi(fields: list[tuple[str, str]]) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    for key, value in fields:
        data.setdefault(key, []).append(value)
    return data


def test_built_in_workflows_are_copied_to_edit(approval_site: Site) -> None:
    with approval_site.client() as client:
        assert "Copy to edit" in client.get("/settings/workflows/research-report").text
        made = client.post("/settings/workflows/research-report/copy")
        assert "Research and report copy" in client.get(made.headers["location"]).text
        created = client.post("/settings/workflows", data={"name": "Research and report"})
        assert created.status_code == 422 and "already has this name" in created.text


def test_limits_are_saved_and_a_wrong_pair_is_refused(approval_site: Site) -> None:
    with approval_site.client() as client:
        assert read_workflow_pools(approval_site.home) == (2, 1)
        assert client.post("/settings/workflow-pools", data={"global": "4", "project": "3"}).status_code == 303
        wrong = client.post("/settings/workflow-pools", data={"global": "2", "project": "3"})
        assert wrong.status_code == 422 and "cannot be above" in wrong.text
        assert read_workflow_pools(approval_site.home) == (4, 3)


def test_only_this_machine_edits_workflows(approval_site: Site) -> None:
    with approval_site.client(LAN) as lan:
        for method, path in (("GET", ""), ("GET", "/mine"), ("POST", ""), ("POST", "/mine"), ("POST", "/mine/draft"),
                             ("POST", "/mine/copy"), ("POST", "/mine/delete")):
            assert lan.request(method, f"/settings/workflows{path}").status_code == 403, (method, path)
        assert lan.post("/settings/workflow-pools", data={"global": "1", "project": "1"}).status_code == 403


def _import(client, content: bytes, name: str = "shared.json"):
    return client.post("/settings/workflow-import", files={"file": (name, content, "application/json")})


def test_a_shared_file_is_added_and_never_replaces_a_workflow(approval_site: Site) -> None:
    library = WorkflowLibrary(approval_site.home)
    mine = library.get("mine")
    content = (approval_site.home / "workflows" / "mine.json").read_bytes()
    with approval_site.client() as client:
        assert "mine.json" in client.get("/settings/workflows").text  # which file to share
        library.delete("mine")
        assert _import(client, content).headers["location"] == "/settings/workflows/mine"
        assert library.get("mine") == mine

        again = _import(client, content)
        assert again.status_code == 422 and "already have this workflow" in again.text

        changed = content.replace(b"Task a", b"Task other")
        made = library.get(_import(client, changed).headers["location"].rpartition("/")[2])
        assert (made.name, made.stages[0].items[0].name) == ("Mine copy", "Task other")
        assert library.get("mine") == mine and len(library.saved()[0]) == 2


def test_a_file_never_replaces_a_built_in_or_an_unreadable_workflow(approval_site: Site) -> None:
    folder = approval_site.home / "workflows"
    content = (folder / "mine.json").read_bytes()
    (folder / "mine.json").write_text("{", encoding="utf-8")
    (folder / "mine.json.bak").unlink(missing_ok=True)
    with approval_site.client() as client:
        assert _import(client, content).headers["location"] != "/settings/workflows/mine"
        assert (folder / "mine.json").read_text(encoding="utf-8") == "{"
        built_in = _import(client, content.replace(b'"id": "mine"', b'"id": "research-report"'))
        assert built_in.status_code == 303 and "research-report" not in built_in.headers["location"]


def test_a_file_that_is_no_workflow_is_refused_with_its_reason(approval_site: Site) -> None:
    content = (approval_site.home / "workflows" / "mine.json").read_bytes()
    with approval_site.client() as client:
        for wrong, reason in (
            (b"", "not a workflow file"), (b"\xff\xfe", "not a workflow file"), (b"name: Mine", "not a workflow file"),
            (b"[" * 200_000, "not a workflow file"),
            (b'{"format": ' + b"9" * 5_000 + b"}", "not a workflow file"),
            (content.replace(b'"name": "Mine"', b'"name": "\\ud800"'), "control characters"), (b"[]", "must be an object"),
            (content.replace(b'"name": "Mine"', b'"name": "Mine", "later": 1'), "unknown fields: later"),
        ):
            refused = _import(client, wrong)
            assert refused.status_code == 422 and "Nothing was imported" in refused.text and reason in refused.text, wrong[:40]
        assert client.post("/settings/workflow-import", data={"file": "x"}).status_code == 422
        assert client.post("/settings/workflow-import").status_code == 422
    assert [item.id for item in WorkflowLibrary(approval_site.home).saved()[0]] == ["mine"]


def test_only_this_machine_imports_workflows(approval_site: Site) -> None:
    with approval_site.client(LAN) as lan:
        assert _import(lan, b"{}").status_code == 403
