"""Check the public navigation controls in the rendered documentation site."""

from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import Page, expect
import pytest


@pytest.fixture(scope="session")
def site_url() -> Iterator[str]:
    site = Path(__file__).resolve().parents[1] / "docs/_site"
    assert (site / "index.html").is_file(), "run scripts/render-site first"
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=site)
    ) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("path", ["/", "/r/reference/console_tools/"])
def test_repository_actions_fit_short_screens(
    page: Page, site_url: str, path: str
) -> None:
    page.set_viewport_size({"width": 667, "height": 375})
    page.goto(site_url + path)
    navbar = page.locator("nav.navbar")
    navbar.get_by_role("button", name="Toggle navigation").click()
    # Scrolling during Bootstrap's opening transition is lost when it finishes.
    widget = navbar.locator(".navbar-collapse.show #repository-widget")
    widget.get_by_role("button").click()
    for name in ("Add a Star", "Create a Fork"):
        action = widget.locator("a").filter(has_text=name)
        action.click(trial=True)
        expect(action).to_be_in_viewport(ratio=1)


def test_pkgdown_badge_fits_beside_repository_counts(page: Page, site_url: str) -> None:
    page.set_viewport_size({"width": 1440, "height": 800})
    page.goto(site_url + "/r/reference/console_tools/")
    navbar = page.locator("nav.navbar")
    expect(
        navbar.locator("#repository-widget[data-stars][data-forks]").get_by_role(
            "button"
        )
    ).to_be_visible()
    badge = navbar.get_by_role(
        "link", name="Supported by Posit", exact=True, include_hidden=True
    )
    expect(badge).to_be_in_viewport(ratio=1)
    for width in (992, 1024, 1199):
        page.set_viewport_size({"width": width, "height": 800})
        if badge.is_visible():
            expect(badge).to_be_in_viewport(ratio=1)
    page.set_viewport_size({"width": 1200, "height": 800})
    expect(badge).to_be_in_viewport(ratio=1)


@pytest.mark.parametrize("path", ["/", "/r/reference/console_tools/"])
def test_keyboard_navigation_through_repository_links(
    page: Page, site_url: str, path: str
) -> None:
    page.goto(site_url + path)
    widget = page.locator("nav.navbar #repository-widget")
    trigger = widget.get_by_role("button", name="GitHub repository")
    trigger.press("Enter")
    expect(trigger).to_have_attribute("aria-expanded", "true")
    assert trigger.get_attribute("aria-haspopup") in (None, "false")
    expect(widget.get_by_role("menu")).to_have_count(0)
    links = widget.get_by_role("link")
    expect(links).to_have_count(6)
    for link in links.all():
        page.keyboard.press("Tab")
        expect(link).to_be_focused()
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    expect(trigger).to_have_attribute("aria-expanded", "false")
    trigger.press("Space")
    page.keyboard.press("Tab")
    expect(links.first).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(trigger).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(trigger).to_have_attribute("aria-expanded", "false")
