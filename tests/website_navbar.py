"""Check the public navigation controls in the rendered documentation site."""

from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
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
@pytest.mark.parametrize(
    ("width", "height"),
    [(1440, 375), (667, 375), (320, 180)],
    ids=["desktop", "mobile", "400pct-zoom"],
)
def test_navbar_link_opens_repository(
    page: Page, site_url: str, path: str, width: int, height: int
) -> None:
    repository = re.compile(r"^https://github\.com/posit-dev/mcp-console/?$")
    page.route(repository, lambda route: route.fulfill(body="Repository"))
    page.set_viewport_size({"width": width, "height": height})
    page.goto(site_url + path)
    navbar = page.locator("nav.navbar")
    if width < 992:
        navbar.get_by_role("button", name="Toggle navigation").click()
        navbar = navbar.locator(".navbar-collapse.show")
    navbar.get_by_role("link", name="GitHub").click()
    expect(page).to_have_url(repository)


def test_pkgdown_mobile_navbar_can_select_auto_theme(page: Page, site_url: str) -> None:
    page.set_viewport_size({"width": 667, "height": 375})
    page.emulate_media(color_scheme="light")
    page.goto(site_url + "/r/reference/console_tools/")
    navbar = page.get_by_role("navigation", name="Site navigation")
    navbar.get_by_role("button", name="Toggle navigation").click()
    # Wait for Bootstrap to finish expanding the navbar before opening the menu.
    navbar.locator(".navbar-collapse.show").get_by_role("button", name="Light").click()
    navbar.get_by_role("button", name="Auto").click()
    expect(navbar.get_by_role("button", name="Auto", expanded=False)).to_be_visible()


def test_pkgdown_badge_fits_in_navbar(page: Page, site_url: str) -> None:
    page.set_viewport_size({"width": 1440, "height": 800})
    page.goto(site_url + "/r/reference/console_tools/")
    navbar = page.locator("nav.navbar")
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
