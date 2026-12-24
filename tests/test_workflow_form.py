"""The workflow editor's form."""

from __future__ import annotations

import pytest
from starlette.datastructures import FormData

from app.workflow_form import edit, editor_view, new_workflow, parse_form
from app.workflows import Workflow, WorkflowError, plan
from tests.test_workflows import stage, task, workflow


def as_form(data: dict, **changes: str) -> FormData:
    """The fields the page sends for a definition, in page order."""

    fields = [("name", data["name"]), ("description", data["description"])]
    for role in [*data["roles"], ""]:
        fields += [("role_was", role), ("role", changes.pop(f"role:{role}", role) if role else "")]
    fields += [("workflow.agents", role) for role in data["agents"]]

    def head(kind: str, item: dict) -> None:
        fields.extend([("item", f"{kind}:{item['id']}"), (f"{item['id']}.name", item["name"])])
        fields.extend((f"{item['id']}.agents", role) for role in item["agents"] or [""])
        fields.extend((f"{item['id']}.{flag}", "true") for flag in
                      ("approval", "decision", "prepare", "with_previous", "compare") if item.get(flag))

    def one(item: dict) -> None:
        head("task", item)
        fields.extend((f"{item['id']}.{key}", str(item[key]))
                      for key in ("mode", "instructions", "agreement", "max_cycles"))
        fields.append((f"{item['id']}.agreement_threshold", str(item["agreement_threshold"] or "")))
        repeat(item)

    def repeat(item: dict) -> None:
        setting = item["repeat"] or {"grouping": ""}
        fields.append((f"{item['id']}.repeat", setting["grouping"]))
        if item["repeat"]:
            fields.extend([(f"{item['id']}.repeat_limit", str(setting["limit"] or "")),
                           (f"{item['id']}.repeat_source", setting["source"])])

    for entry in data["stages"]:
        head("stage", entry)
        for item in entry["items"]:
            if item["kind"] == "substage":
                head("substage", item)
                repeat(item)
                for inner in item["tasks"]:
                    one(inner)
                fields.append(("item", f"end:{item['id']}"))
            else:
                one(item)
    return FormData([(key, changes.get(key, value)) for key, value in fields])


def nested() -> dict:
    return Workflow.from_dict(workflow(
        stage("s1", task("a"), {"kind": "substage", "id": "u", "name": "u", "tasks": [task("b"), task("c", repeat={"grouping": "adaptive", "limit": None, "source": "b"})],
                      "repeat": {"grouping": "separate", "limit": 4, "source": "a"}},
              task("d", mode="debate", prepare=True, compare=True, agents=["Third", "Lead"], agreement="n_agree",
                   agreement_threshold=1)),
        stage("s2", task("e", decision=True)),
    )).to_dict()


def test_the_form_gives_back_the_definition_it_shows() -> None:
    assert Workflow.from_dict(parse_form("one", as_form(nested()))) == Workflow.from_dict(nested())


def test_renaming_a_role_renames_it_everywhere() -> None:
    draft = parse_form("one", as_form(nested(), **{"role:Third": "Critic"}))

    assert draft["roles"] == ["Lead", "Second", "Critic"]
    assert draft["stages"][0]["items"][2]["agents"] == ["Critic", "Lead"]


def test_removing_a_role_returns_its_tasks_to_the_inherited_agents() -> None:
    draft = parse_form("one", as_form(nested(), **{"role:Third": ""}))

    assert draft["roles"] == ["Lead", "Second"]
    assert draft["agents"] == ["Lead", "Second"]
    assert draft["stages"][0]["items"][2]["agents"] == ["Lead"]


def test_edit_buttons_move_add_and_remove_items() -> None:
    draft = nested()
    edit(draft, "up:d")
    edit(draft, "remove:b")
    edit(draft, "add-task:u")
    edit(draft, "down:s1")
    edit(draft, "add-stage")

    assert [item["id"] for item in draft["stages"][:2]] == ["s2", "s1"]
    assert [item["id"] for item in draft["stages"][1]["items"]] == ["a", "d", "u"]
    assert [item["name"] for item in draft["stages"][1]["items"][2]["tasks"]] == ["c", "New task"]
    assert draft["stages"][1]["items"][2]["tasks"][0]["repeat"]["source"] == ""  # b wrote its list
    Workflow.from_dict(draft)
    with pytest.raises(WorkflowError, match="no longer in the workflow"):
        edit(draft, "remove:b")


def test_the_editor_shows_what_each_level_inherits() -> None:
    data = nested()
    data["stages"][0]["agents"] = ["Second"]
    items = editor_view(data)["draft"]["stages"][0]["items"]

    assert (items[0]["inherited"], items[0]["inherited_from"]) == (["Second"], "stage")
    assert (items[1]["tasks"][0]["inherited"], items[1]["tasks"][0]["inherited_from"]) == (["Second"], "stage")


def test_a_new_workflow_can_be_saved_at_once_and_starts_with_a_prepared_debate() -> None:
    made = Workflow.from_dict(new_workflow("Mine"))

    assert [(item.task.mode, item.task.prepare) for item in plan(made)] == [("debate", True)]


@pytest.mark.parametrize("level, operation", [("workflow", "add-stage"), ("s1", "add-task:s1"), ("u", "add-task:u")])
def test_a_new_task_for_one_agent_is_no_debate_and_can_be_saved(level: str, operation: str) -> None:
    def added(agents: list[str]):
        draft = new_workflow("Mine")
        stage = draft["stages"][0]
        stage["id"] = "s1"
        edit(draft, "add-substage:s1")
        substage = stage["items"][-1]
        substage["id"] = "u"
        {"workflow": draft, "s1": stage, "u": substage}[level]["agents"] = agents
        for task in (stage["items"][0], substage["tasks"][0]):
            task["mode"] = "single"
        known = {item.task.id for item in plan(Workflow.from_dict(draft))}
        edit(draft, operation)
        return next(item.task for item in plan(Workflow.from_dict(draft)) if item.task.id not in known)

    assert added(["Second"]).mode == "single"
    assert (added(["Second", "Lead"]).mode, added(["Second", "Lead"]).prepare) == ("debate", True)


def test_a_cycle_count_that_is_no_number_is_refused_on_save() -> None:
    with pytest.raises(WorkflowError, match="cycles must be a whole number"):
        Workflow.from_dict(parse_form("one", as_form(nested(), **{"d.max_cycles": "many"})))


def test_a_new_debate_has_at_most_three_cycles() -> None:
    (first,) = new_workflow("W")["stages"]
    assert [item["max_cycles"] for item in first["items"]] == [3]


def test_a_list_can_be_written_only_by_an_earlier_task_that_runs_once() -> None:
    items = editor_view(nested())["draft"]["stages"][0]["items"]

    def writers(item: dict) -> list[str]:
        return [other["id"] for other in item["writers"]]

    assert [writers(item) for item in items] == [[], ["a"], ["a"]]  # u repeats, so its tasks write no later list
    assert [writers(item) for item in items[1]["tasks"]] == [["a"], ["a", "b"]]
