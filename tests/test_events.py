"""The page channel's fan-out: typed, coalesced wake-ups per open page."""

from __future__ import annotations

import asyncio

import pytest

from app.events import ACCOUNT_KINDS, EventHub


async def next_kinds(stream, timeout: float = 1.0) -> set[str]:
    return await asyncio.wait_for(anext(stream), timeout)


async def stays_quiet(stream, timeout: float = 0.1) -> bool:
    task = asyncio.ensure_future(anext(stream))
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if done:
        return False
    task.cancel()
    # Let the cancellation finish, or aclose() finds the generator still running.
    await asyncio.gather(task, return_exceptions=True)
    return True


@pytest.mark.asyncio
async def test_a_new_subscriber_first_gets_every_kind_it_accepts() -> None:
    # Closes the gap between rendering the page and subscribing (S1).
    hub = EventHub(coalesce_seconds=0)
    project_page = hub.subscribe("p1")
    global_page = hub.subscribe(None)

    assert await next_kinds(project_page) == {"notes", "notices", "transfers", "usage", "workflow"}
    assert await next_kinds(global_page) == set(ACCOUNT_KINDS)
    await project_page.aclose()
    await global_page.aclose()


@pytest.mark.asyncio
async def test_a_project_event_reaches_only_that_projects_pages() -> None:
    hub = EventHub(coalesce_seconds=0)
    first, second, global_page = hub.subscribe("p1"), hub.subscribe("p2"), hub.subscribe(None)
    for stream in (first, second, global_page):
        await next_kinds(stream)

    hub.publish("transfers", "p1")

    assert await next_kinds(first) == {"transfers"}
    assert await stays_quiet(second)
    assert await stays_quiet(global_page)
    for stream in (first, second, global_page):
        await stream.aclose()


@pytest.mark.asyncio
async def test_an_account_event_reaches_every_page() -> None:
    hub = EventHub(coalesce_seconds=0)
    pages = [hub.subscribe("p1"), hub.subscribe("p2"), hub.subscribe(None)]
    for stream in pages:
        await next_kinds(stream)

    hub.publish("usage")

    for stream in pages:
        assert await next_kinds(stream) == {"usage"}
        await stream.aclose()


@pytest.mark.asyncio
async def test_project_kinds_published_account_wide_skip_pages_without_a_project() -> None:
    # A conversion ending moves queue positions in every project.
    hub = EventHub(coalesce_seconds=0)
    project_page, global_page = hub.subscribe("p1"), hub.subscribe(None)
    await next_kinds(project_page)
    await next_kinds(global_page)

    hub.publish("transfers")

    assert await next_kinds(project_page) == {"transfers"}
    assert await stays_quiet(global_page)
    await project_page.aclose()
    await global_page.aclose()


@pytest.mark.asyncio
async def test_a_burst_from_parallel_turns_becomes_one_wake() -> None:
    # Several turns record quota within the window: the page fetches its badge once.
    hub = EventHub(coalesce_seconds=0.2)
    page = hub.subscribe("p1")
    await next_kinds(page)

    hub.publish("usage")
    pending = asyncio.ensure_future(anext(page))
    await asyncio.sleep(0.05)
    for _ in range(5):
        hub.publish("usage")
    hub.publish("transfers", "p1")

    assert await asyncio.wait_for(pending, 1) == {"usage", "transfers"}
    assert await stays_quiet(page, 0.3)
    await page.aclose()


@pytest.mark.asyncio
async def test_a_closed_page_is_forgotten() -> None:
    hub = EventHub(coalesce_seconds=0)
    page = hub.subscribe("p1")
    await next_kinds(page)

    await page.aclose()

    assert hub.subscriber_count == 0
    hub.publish("usage")  # nothing left to wake, and nothing raises


@pytest.mark.asyncio
async def test_the_first_wake_is_not_held_for_coalescing() -> None:
    # It catches the page up with what it just rendered; nothing to fold yet.
    hub = EventHub(coalesce_seconds=5)
    page = hub.subscribe("p1")

    assert await next_kinds(page, timeout=1) == {"notes", "notices", "transfers", "usage", "workflow"}
    await page.aclose()
