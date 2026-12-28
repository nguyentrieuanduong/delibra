"""Three real tabs and the real page script; only the operating system's notification is recorded."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.models import RateLimitObservation
from tests.browser.conftest import LiveServer

RECORD = """
  window.shownNotices = [];
  window.lookedAt = false;
  document.hasFocus = () => window.lookedAt;
  window.Notification = class {
    constructor(title, options) { window.shownNotices.push([title, options.body]); window.lastNotice = this; }
    close() {}
    static permission = "granted";
  };
"""


def _look(page: Any, at_it: bool) -> None:
    page.evaluate("(on) => { window.lookedAt = on; window.dispatchEvent(new Event(on ? 'focus' : 'blur')); }", at_it)


@pytest.mark.browser
def test_three_tabs_show_one_notification_and_the_one_looked_at_blinks(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    context = page.context
    context.add_init_script(RECORD)
    chat = f"{app['base_url']}/projects/Verify/chat"
    tabs = [context.new_page() for _ in range(3)]
    for tab, url in zip(tabs, (chat, chat, app["base_url"] + "/")):
        tab.goto(url)
        tab.wait_for_function("htmx && document.querySelector('[data-notice-views]')")
    hub, notices = app["app"].state.events, app["app"].state.notices
    for _ in range(100):
        if hub.subscriber_count == 3:
            break
        tabs[0].wait_for_timeout(50)

    async def tell(body: str) -> None:
        notices.send("ended", app["project_id"], "Auto 1", body)

    def shown() -> list[list[str]]:
        tabs[0].wait_for_timeout(700)
        return [item for tab in tabs for item in tab.evaluate("window.shownNotices")]

    app["run"](tell("Converged"))
    assert shown() == [["Verify · Auto 1", "Converged"]]

    _look(tabs[0], True)
    app["run"](tell("Failed"))
    tabs[0].wait_for_selector("main.notice-blink")
    assert len(shown()) == 1

    _look(tabs[0], False)
    app["run"](tell("Converged again"))
    assert len(shown()) == 2

    # A click opens the page it is about; a click on the page itself only brings it to the front.
    notified = next(tab for tab in tabs if tab.evaluate("window.lastNotice !== undefined"))
    notified.evaluate("window.lastNotice.onclick()")
    notified.wait_for_url("**/projects/Verify/chat")


@pytest.mark.browser
def test_a_page_looked_at_that_hears_nothing_leaves_the_notice_to_another_tab(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    page.context.add_init_script(RECORD)
    deaf, other = page.context.new_page(), page.context.new_page()
    deaf.route("**/events?*", lambda route: route.abort())
    deaf.goto(f"{app['base_url']}/projects/Verify/chat")
    _look(deaf, True)
    other.goto(app["base_url"] + "/")
    other.wait_for_timeout(500)

    async def tell() -> None:
        app["app"].state.notices.send("ended", app["project_id"], "Auto 1", "Converged")

    app["run"](tell())
    other.wait_for_function("window.shownNotices.length === 1")
    assert deaf.evaluate("window.shownNotices") == []


@pytest.mark.browser
def test_projects_pages_share_one_stream_and_the_next_takes_over(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    page.context.add_init_script(RECORD)
    hub = app["app"].state.events

    def streams(tab: Any, number: int) -> bool:
        for _ in range(60):
            if hub.subscriber_count == number:
                return True
            tab.wait_for_timeout(50)
        return False

    tabs = [page.context.new_page() for _ in range(7)]  # one more than the browser's connections per host
    for tab in tabs:
        tab.goto(app["base_url"] + "/", timeout=5_000)
    tabs[-1].wait_for_timeout(300)
    assert streams(tabs[-1], 1)
    assert tabs[-1].evaluate("fetch('/').then((answer) => answer.status)") == 200

    tabs[0].close()  # it was the first to listen
    tabs[-1].wait_for_timeout(500)
    assert streams(tabs[-1], 1)

    async def tell() -> None:
        app["app"].state.notices.send("ended", app["project_id"], "Auto 1", "Converged")

    app["run"](tell())
    tabs[-1].wait_for_timeout(700)
    assert sum(len(tab.evaluate("window.shownNotices")) for tab in tabs[1:]) == 1


@pytest.mark.browser
def test_a_notice_told_while_the_shared_stream_changes_hands_is_shown_once(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    page.context.add_init_script(RECORD)
    first, second = page.context.new_page(), page.context.new_page()
    first.goto(app["base_url"] + "/")
    first.wait_for_timeout(400)

    async def tell(body: str) -> None:
        app["app"].state.notices.send("ended", app["project_id"], "Auto 1", body)

    app["run"](tell("Before it was open"))
    first.wait_for_function("window.shownNotices.length === 1")
    held: list[Any] = []
    second.route("**/events*", lambda route: held.append(route))
    second.goto(app["base_url"] + "/")
    second.wait_for_timeout(300)
    assert held == []  # the first page listens
    first.close()
    for _ in range(60):
        if held:
            break
        second.wait_for_timeout(50)
    app["run"](tell("In between"))
    held[0].continue_()
    second.wait_for_function("window.shownNotices.length > 0")
    app["run"](tell("After"))
    second.wait_for_timeout(700)
    assert [body for _title, body in second.evaluate("window.shownNotices")] == ["In between", "After"]


@pytest.mark.browser
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_the_quota_blink_outlasts_the_new_quota_table(
    live_server: LiveServer, page: Any, tmp_path: Path, motion: str,
) -> None:
    app = live_server(["success"], tmp_path)
    page.emulate_media(reduced_motion=motion)
    page.context.add_init_script(RECORD)
    page.goto(f"{app['base_url']}/projects/Verify/chat")
    page.wait_for_timeout(500)
    _look(page, True)
    page.evaluate("""() => {
      document.getElementById("usage-badge").dataset.old = "1";
      window.blinked = [];
      const look = () => {
        const area = document.querySelector(".notice-blink");
        window.blinked.push([performance.now(), Boolean(area && area.querySelector("#usage-badge")),
                             area ? getComputedStyle(area, "::after").animationName : ""]);
        requestAnimationFrame(look);
      };
      look();
    }""")

    async def low() -> None:
        now = datetime.now(timezone.utc)
        app["app"].state.usage_monitor.record(RateLimitObservation(
            provider="claude", account_key="default", window="five_hour", used_percent=85, status="unknown",
            resets_at=now + timedelta(hours=2), observed_at=now, source="claude_rate_limit_event"))

    app["run"](low())
    page.wait_for_timeout(2_500)
    assert page.locator("#usage-badge").get_attribute("data-old") is None  # it was replaced meanwhile
    seen = [(at, name) for at, on, name in page.evaluate("window.blinked") if on]
    assert seen[-1][0] - seen[0][0] > 1_100
    assert {name for _at, name in seen} == {"none" if motion == "reduce" else "notice-blink"}
    assert page.evaluate("window.shownNotices") == []


@pytest.mark.browser
def test_a_click_keeps_what_was_typed_and_opens_the_page_beside_it(
    live_server: LiveServer, page: Any, tmp_path: Path,
) -> None:
    app = live_server(["success"], tmp_path)
    page.context.add_init_script(RECORD)
    page.goto(app["base_url"] + "/")
    page.locator("summary", has_text="Register project").click()
    page.locator("input[name=name]").first.fill("Half typed")

    async def tell() -> None:
        app["app"].state.notices.send("quota_paused", app["project_id"], "Auto 1", "Stopped", view="quota")

    page.wait_for_timeout(300)
    app["run"](tell())
    page.wait_for_function("window.lastNotice !== undefined")
    with page.context.expect_page() as opened:
        page.evaluate("window.lastNotice.onclick()")
    opened.value.wait_for_url("**/projects/Verify/chat")
    assert page.locator("input[name=name]").first.input_value() == "Half typed"


@pytest.mark.browser
def test_the_settings_tab_saves_the_switches(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    page.goto(f"{app['base_url']}/settings/notifications")
    assert page.locator("#notify-state").inner_text() != "Notifications need JavaScript."
    page.locator("input[name=quota_back]").check()
    page.locator("input[name=ended]").uncheck()
    page.get_by_role("button", name="Save notifications").click()
    page.wait_for_load_state()
    assert page.locator("input[name=quota_back]").is_checked()
    assert not page.locator("input[name=ended]").is_checked()


@pytest.mark.browser
def test_a_browser_that_cannot_show_notifications_is_told_so(live_server: LiveServer, page: Any, tmp_path: Path) -> None:
    app = live_server(["success"], tmp_path)
    page.add_init_script("""window.Notification = class {
      constructor() { throw new TypeError("Illegal constructor"); }
      static permission = "granted";
    };""")
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{app['base_url']}/settings/notifications")
    page.get_by_role("button", name="Send a test notification").click()
    assert "cannot show" in page.locator("#notify-state").inner_text()
    assert page.locator("#notify-test").is_hidden()
    assert errors == []
