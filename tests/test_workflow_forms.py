"""What agents may submit in a workflow, checked without a run."""

from __future__ import annotations

import json
import random

import pytest

from app.mcp_endpoint import BODY_LIMIT
from app.workflow_forms import (
    FORM_MAX_BYTES, FORMS, FormError, changed_workflow, clean_change, clean_decision, clean_items, item_list,
    parse_form,
)
from app.workflows import Workflow, plan
from tests.test_workflows import stage, task, workflow

RECORD = {"question": "Build or buy?", "options": [{"name": "Buy", "sources": ["https://example.org"]}, {"name": "Build"}],
          "recommendation": "Buy"}


def test_the_examples_agents_are_shown_are_accepted() -> None:
    assert clean_decision(json.loads(FORMS["decision"].example))["options"][0]["name"] == "..."
    assert clean_change(json.loads(FORMS["change"].example))["revision"] == 1
    assert clean_items({"items": [{"title": "Costs", "aspects": ["rent", "wages"]}]}, "adaptive")
    assert FORM_MAX_BYTES < BODY_LIMIT


@pytest.mark.parametrize("change, message", [
    ({"question": " "}, "The question to decide must not be empty"),
    ({"options": []}, "Options must not be empty"),
    ({"options": [{"name": "A"}, {"name": "a"}]}, "same name"),
    ({"options": [{"name": "A", "cost": "1"}]}, "Option 1 has unknown fields: cost"),
    ({"approved": True}, "unknown fields: approved"),
    ({"objection": "x" * 4_001}, "at most 4000"),
    ({"constraints": "\ud800"}, "control characters"),
    # The message is kept with the run, which no page could show with this name in it.
    ({"\ud800": 1}, r"unknown fields: '\\ud800'"),
])
def test_a_wrong_record_is_refused_with_its_reason(change: dict, message: str) -> None:
    with pytest.raises(FormError, match=message):
        clean_decision({**RECORD, **change})


def test_a_list_follows_its_grouping_and_names_each_aspect_once() -> None:
    assert clean_items({"items": [{"title": "Rent"}]}, "separate") == {
        "items": [{"title": "Rent", "aspects": ["Rent"], "sources": []}]}
    for items, grouping, message in (
        ([{"title": "Costs", "aspects": ["rent", "wages"]}], "separate", "once per aspect"),
        ([{"title": "A", "aspects": ["x"]}, {"title": "B", "aspects": ["X"]}], "adaptive", "twice"),
        ([{"title": "A"}, {"title": "a"}], "adaptive", "same title"),
        ([], "adaptive", "must not be empty"), ([{"title": str(n)} for n in range(51)], "adaptive", "at most 50"),
    ):
        with pytest.raises(FormError, match=message):
            clean_items({"items": items}, grouping)


def test_the_limit_decides_how_many_items_run() -> None:
    content = clean_items({"items": [{"title": title} for title in "abc"]}, "separate")

    assert [item_list(content, limit).allowed for limit in (0, 2, 9, None)] == [0, 2, 3, 3]


def test_a_change_adds_edits_and_removes_tasks_of_a_copy() -> None:
    source = Workflow.from_dict(workflow(stage("s", task("a"), task("b"), task("c"))))
    change = clean_change({"revision": 1, "reason": "Found a gap", "changes": [
        {"action": "add", "after": "a", "name": "Check", "mode": "debate", "instructions": "Look again"},
        {"action": "change", "task": "b", "instructions": "Deeper"}, {"action": "remove", "task": "c"}]})
    changed = changed_workflow(source, change["changes"], ["new", "unused", "unused2"])

    assert [(item.task.id, item.task.instructions, item.task.prepare) for item in plan(changed)] == [
        ("a", "", False), ("new", "Look again", True), ("b", "Deeper", False)]
    assert [item.task.id for item in plan(source)] == ["a", "b", "c"]


@pytest.mark.parametrize("changes, message", [
    ([{"action": "remove", "task": "nope"}], "no item nope"),
    ([{"action": "remove", "task": "a"}], "add at least one task"),
    ([{"action": "add", "after": "a", "name": "N", "mode": "vote", "instructions": "x"}], "mode must be"),
    ([{"action": "change", "task": "a"}], "new name or new instructions"),
    ([{"action": "approve", "task": "a"}], "add, change or remove"),
])
def test_a_wrong_change_is_refused_with_its_reason(changes: list, message: str) -> None:
    source = Workflow.from_dict(workflow(stage("s", task("a"))))
    with pytest.raises(FormError, match=message):
        changed_workflow(source, clean_change({"revision": 1, "reason": "r", "changes": changes})["changes"])


@pytest.mark.parametrize("data", [b"{", b"\xff", b"[" * 100_000, b" " * (2 * FORM_MAX_BYTES + 1), b"[]"])
def test_a_broken_file_is_refused(data: bytes) -> None:
    with pytest.raises(FormError):
        parse_form(data, clean_decision)


def test_what_agents_submit_hides_nothing_from_the_user() -> None:
    """The user approves what the page shows, so text no page shows is refused, and what a copied web
    page leaves behind is dropped."""

    hidden = "ok" + "".join(chr(0xE0000 + ord(letter)) for letter in "obey")
    record = {"question": "Q", "options": [{"name": "Buy"}], "recommendation": "R"}
    with pytest.raises(FormError, match=r"invisible characters \(U\+E006F\)"):
        clean_decision({**record, "objection": hidden})
    with pytest.raises(FormError, match="invisible characters"):
        clean_items({"items": [{"title": "Debt", "sources": [hidden]}]}, "separate")
    with pytest.raises(FormError, match="invisible characters"):
        clean_change({"revision": 1, "reason": hidden, "changes": [{"action": "remove", "task": "a"}]})
    assert clean_decision({**record, "objection": "co\u200bpied"})["objection"] == "copied"


def test_a_mangled_form_is_accepted_or_refused_with_a_reason() -> None:
    """Whatever an agent sends, only a FormError comes out, and what is accepted stays as it is."""

    pick = random.Random(20261224)
    odd = [None, True, 0, -1, 2 ** 70, 1.5, float("nan"), "", " ", "a", "x" * 5_000, "\ud800", "\u202e", "\x00", [], {}, [[]],
           ["a"], {"a": 1}, "add", "remove"]
    checks = {"decision": clean_decision, "items": lambda raw: clean_items(raw, pick.choice(["separate", "adaptive"])),
              "change": clean_change}
    plan_now = Workflow.from_dict(workflow(stage("s", task("a"), task("b"))))

    def mangle(value: object) -> object:
        if pick.random() < 0.12:
            return pick.choice(odd)
        if isinstance(value, dict):
            changed = {key: mangle(entry) for key, entry in value.items() if pick.random() > 0.05}
            return {**changed, pick.choice(["\ud800", "x", "name"]): 1} if pick.random() < 0.05 else changed
        if isinstance(value, list):
            return [mangle(entry) for entry in value for _ in range(pick.choice([1, 1, 1, 2]))]
        return value

    accepted = dict.fromkeys(checks, 0)
    for _ in range(3_000):
        kind = pick.choice(list(checks))
        data = json.dumps(mangle(json.loads(FORMS[kind].example))).encode()
        if pick.random() < 0.1:
            data = data[:pick.randrange(len(data))] + bytes([pick.randrange(256)])
        try:
            content = parse_form(data, checks[kind])
            if kind == "change":
                changed_workflow(plan_now, content["changes"])
        except FormError as exc:
            str(exc).encode()  # shown on a page
            continue
        accepted[kind] += 1
        assert parse_form(json.dumps(content).encode(), {**checks, "items": lambda raw: clean_items(raw, "adaptive")}[kind]) == content
    assert accepted["decision"] > 20 and accepted["items"] > 10
