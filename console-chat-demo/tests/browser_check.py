"""Drive the running app in Chromium, optionally with real model tool calls."""

import argparse
import asyncio
import json
import os
import re
import sys
import zipfile
from pathlib import Path

from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]


def worker_pid(checkpoint: Path) -> int:
    pid, fd = map(int, checkpoint.read_text().split())
    if sys.platform != "linux":
        return pid
    # The sandbox PID is local to its namespace. Find the host process
    # holding this exact file open while the worker waits for release.
    for path in Path("/proc").glob(f"[0-9]*/fd/{fd}"):
        try:
            if path.samefile(checkpoint):
                return int(path.parents[1].name)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    raise AssertionError("No worker holds the browser checkpoint")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--browser", required=True, help="Path to Chrome or Chromium")
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--skip-dynamic",
        action="store_true",
        help="For deployments with DEMO_DYNAMIC_PACKAGES=0",
    )
    parser.add_argument(
        "--lifecycle",
        action="store_true",
        help="Test live cancellation and concurrent progress",
    )
    args = parser.parse_args()
    artifacts = ROOT / ".runtime" / "browser"
    artifacts.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=args.browser)
        errors = []
        context = await browser.new_context(viewport={"width": 1440, "height": 1000})
        first = await context.new_page()
        first.on("pageerror", lambda error: errors.append(str(error)))
        await first.goto(args.url)
        await expect(first.locator("#connection_status")).to_have_text("Ready")
        await expect(first.get_by_role("tab", name="About the demo")).to_have_attribute(
            "aria-selected", "true"
        )
        await expect(first.get_by_text("336,776", exact=True)).to_be_visible()
        await expect(first.get_by_role("button", name="Expand card")).to_be_hidden()
        for language in ("SQL", "R", "Python"):
            await expect(
                first.locator(f'.suggestion[data-runtime="{language}"]')
            ).to_be_visible()
        await first.get_by_role("tab", name="Table views").click()
        await first.get_by_role("button", name="Expand card").click()
        await expect(first.get_by_role("button", name="Close card")).to_be_visible()
        assert await first.locator("#data_preview").evaluate(
            "el => el.getBoundingClientRect().width > innerWidth * 0.9"
        ), "The expanded grid should use the window's width"
        await first.screenshot(path=str(artifacts / "table-full-screen.png"))
        await first.get_by_label("View", exact=True).select_option("airlines")
        await expect(first.locator(".data-caption")).to_contain_text("16 rows")
        await first.get_by_role("button", name="Close card").click()
        await expect(first.get_by_label("View", exact=True)).to_have_value("airlines")
        await first.get_by_role("tab", name="About the demo").click()
        await expect(first.get_by_role("button", name="Expand card")).to_be_hidden()
        await first.screenshot(path=str(artifacts / "initial.png"), full_page=True)

        async def start_turn(page, action):
            # A fast turn can return to Ready before Playwright's first check.
            # Observe Working before triggering either kind of submission.
            status = page.locator("#connection_status")
            await status.evaluate("""el => {
                el.sawWorking = false;
                const observer = new MutationObserver(() => {
                    if (el.textContent.trim() === "Working") {
                        observer.disconnect();
                        el.sawWorking = true;
                    }
                });
                observer.observe(el, {childList: true, characterData: true, subtree: true});
            }""")
            await action()
            await expect(status).to_have_js_property("sawWorking", True, timeout=30000)

        async def submit(page, prompt):
            editor = page.locator('[contenteditable="true"]')
            # Filling the contenteditable with a multiline string loses the
            # line breaks in the Python cells sent to the model.
            first_line, *rest = prompt.splitlines()
            await editor.fill(first_line)
            for line in rest:
                await editor.press("Shift+Enter")
                await page.keyboard.insert_text(line)
            # ShinyChat enables submission after accepting the previous reply
            # and the editor's new contents, independently of the app's status.
            send = page.get_by_role("button", name="Send message", exact=True)
            await expect(send).to_be_enabled()
            await start_turn(page, lambda: editor.press("Enter"))

        async def completed(page, *, timeout_ms=180_000):
            await expect(page.locator("#connection_status")).to_have_text(
                "Ready", timeout=timeout_ms
            )
            assert "could not complete" not in await page.locator("body").inner_text()

        async def check_python_output(page, expected):
            button = page.get_by_role("button", name="Python output", exact=True).last
            await button.click()
            detail = await button.get_attribute("aria-controls")
            await expect(page.locator(f"#{detail} pre")).to_have_text(expected)

        if args.live:
            # Separate browser contexts are separate users on the same server.
            second_context = await browser.new_context()
            second = await second_context.new_page()
            second.on("pageerror", lambda error: errors.append(str(error)))
            await second.goto(args.url)
            await expect(second.locator("#connection_status")).to_have_text("Ready")
            await submit(
                first,
                "First execute this complete Python cell:\n"
                "import pandas as pd\n"
                "browser_marker = 'alpha'\n"
                "print(browser_marker, len(pd.read_parquet('nycflights13/airlines.parquet')))\n\n"
                "Then use base R graphics to plot the number of flights per month, "
                "and use SQL to count the flights from each origin airport. "
                "You must execute Python, R and SQL. End your answer with ALPHA_DONE.",
            )
            # Establish the marker before the other visitor checks for it.
            await completed(first)
            await expect(
                first.get_by_role("log").get_by_text("ALPHA_DONE", exact=True)
            ).to_be_visible()
            await check_python_output(first, "alpha 16")
            await submit(
                second,
                "Execute this complete Python cell:\n"
                "import pandas as pd\n"
                "print(globals().get('browser_marker', 'absent'))\n"
                "browser_marker = 'beta'\n"
                "print(browser_marker, len(pd.read_parquet('nycflights13/planes.parquet')))\n\n"
                "Report the isolation check and count. End with BETA_DONE.",
            )
            await completed(second)
            await expect(
                second.get_by_role("log").get_by_text("BETA_DONE", exact=True)
            ).to_be_visible()
            await check_python_output(second, "absent beta 3322")
            await expect(first.locator("#session_info")).to_contain_text(
                "prepared packages"
            )
            await expect(
                first.locator('.chat-card img[src^="data:image/"]')
            ).to_have_count(1)
            await expect(
                first.locator('.chat-card img[src^="data:image/"]')
            ).to_be_visible()
            assert await first.locator(
                '.chat-card img[src^="data:image/"]'
            ).evaluate_all(
                "images => images.every(x => x.complete && x.naturalWidth > 0)"
            )
            # Code appears inline; the Format code switch picks a version with CSS.
            await expect(
                first.locator('.code-cell[data-language="Python"]:visible')
            ).not_to_have_count(0)
            await expect(
                first.locator('.code-cell[data-language="SQL"]:visible')
            ).not_to_have_count(0)
            await first.get_by_label("Format code").uncheck()
            await expect(first.locator(".code-formatted:visible")).to_have_count(0)
            assert (
                "browser_marker = 'alpha'"
                in await first.locator(
                    '.code-cell[data-language="Python"]:visible'
                ).first.inner_text()
            )
            await first.get_by_label("Format code").check()
            await expect(first.locator(".code-written:visible")).to_have_count(0)
            await expect(
                first.locator('.code-cell[data-language="Python"]:visible').first
            ).to_contain_text('browser_marker = "alpha"')
            for kind in ("visualize", "investigate", "method"):
                await expect(
                    first.locator(f'.next-question[data-kind="{kind}"]')
                ).to_have_count(1)
                await expect(
                    first.locator(f'.next-question[data-kind="{kind}"] .next-language')
                ).to_have_text(re.compile(r"^(R|Python|SQL)$"))
            assert set(await first.locator(".next-language").all_text_contents()) == {
                "R",
                "Python",
                "SQL",
            }
            suggestion = first.locator('.next-question[data-kind="investigate"]')
            await expect(suggestion).to_be_visible()
            question = await suggestion.get_attribute("data-suggestion")
            await start_turn(first, suggestion.click)
            await completed(first)
            await expect(
                first.get_by_role("log").get_by_text(question, exact=True).last
            ).to_be_visible()
            await submit(
                first,
                "Run print(browser_marker) in Python. End with PERSISTENCE_DONE.",
            )
            await completed(first)
            await expect(
                first.get_by_role("log").get_by_text("PERSISTENCE_DONE", exact=True)
            ).to_be_visible()
            await check_python_output(first, "alpha")
            await submit(
                first,
                "Show the flights from LGA to ORD on New Year's Day as a table view titled New Year flights.",
            )
            await completed(first)
            panel = first.get_by_role("tabpanel")
            await expect(
                first.get_by_role("tab", name="Table views")
            ).to_have_attribute("aria-selected", "true")
            await expect(panel.locator("h2:visible")).to_have_text("New Year flights")
            await first.get_by_label("View", exact=True).select_option("airlines")
            await expect(panel.locator(".data-caption")).to_contain_text("16 rows")
            await first.get_by_label("View", exact=True).select_option(
                label="New Year flights"
            )
            await expect(panel.locator("h2:visible")).to_have_text("New Year flights")
            async with first.expect_download() as download:
                await first.get_by_role("link", name="Download report").click()
            await (await download.value).save_as(artifacts / "analysis.zip")
            with zipfile.ZipFile(artifacts / "analysis.zip") as archive:
                names = set(archive.namelist())
                exported = archive.read("console-chat-analysis/analysis.qmd").decode()
            assert "console-chat-analysis/nycflights13/flights.parquet" in names
            assert "#| label: setup" in exported and "ALPHA_DONE" in exported
            assert "Shown in Table views" in exported
            for chunk in ("```{python}", "```{r}", "```{sql}"):
                assert chunk in exported, chunk
            await first.screenshot(path=str(artifacts / "analysis.png"), full_page=True)
            await second.screenshot(
                path=str(artifacts / "second-client.png"), full_page=True
            )
            await first.get_by_role("button", name="New session", exact=True).click()
            await expect(first.locator("#session_info")).to_contain_text(
                "next question"
            )
            await expect(
                first.locator('.chat-card img[src^="data:image/"]')
            ).to_have_count(0)
            if args.skip_dynamic:
                await expect(
                    first.get_by_label("Allow package installs")
                ).to_have_count(0)
            else:
                await first.get_by_label("Allow package installs").check()
                await submit(
                    first,
                    "Use the requirements parameter to add the Python package humanize, "
                    "then run Python to print humanize.intcomma(12345).",
                )
                # Cold package preparation has the app's ten-minute turn budget.
                await completed(first, timeout_ms=600_000)
                await expect(first.locator("#session_info")).to_contain_text(
                    "dynamic packages"
                )
                await expect(first.get_by_role("log")).to_contain_text("12,345")
            await second_context.close()
        if args.lifecycle:
            session_dir = Path(
                os.environ.get("DEMO_SESSION_DIR", ROOT / ".runtime/server")
            )
            other_context = await browser.new_context()
            other = await other_context.new_page()
            await other.goto(args.url)
            await expect(other.locator("#connection_status")).to_have_text("Ready")
            await submit(
                first,
                "We are testing this app's Stop button. Use the send tool now to run "
                "exactly this Python cell with timeout_ms=1000. A human will press Stop "
                "to interrupt it. Do not create the release file. Keep polling after "
                "submission until it stops:\n"
                "from pathlib import Path\nimport os, time, tempfile\n"
                "temporary = Path(tempfile.gettempdir())\n"
                "marker = temporary / 'browser-starting'\n"
                "with marker.open('w') as checkpoint:\n"
                "    print(os.getpid(), checkpoint.fileno(), file=checkpoint, flush=True)\n"
                "    marker.rename(temporary / 'browser-waiting')\n"
                "    while not (temporary / 'browser-release').exists():\n"
                "        time.sleep(0.05)\n",
            )
            async with asyncio.timeout(90):
                while True:
                    checkpoints = list(
                        session_dir.glob("console-*/tmp/**/browser-waiting")
                    )
                    if checkpoints:
                        break
                    if (
                        await first.locator("#connection_status").inner_text()
                        != "Working"
                    ):
                        await first.screenshot(
                            path=str(artifacts / "lifecycle-failure.png")
                        )
                        raise AssertionError(
                            await first.get_by_role("log").inner_text()
                        )
                    await asyncio.sleep(0.01)
            checkpoint = checkpoints[0]
            worker = worker_pid(checkpoint)
            await submit(
                other,
                "Use Python to calculate 123 * 456. End with a separate paragraph containing only CONCURRENT_DONE.",
            )
            await completed(other)
            await expect(
                other.get_by_role("log").get_by_text("CONCURRENT_DONE", exact=True)
            ).to_be_visible()
            await expect(first.locator("#connection_status")).to_have_text("Working")
            assert checkpoint.exists(), "The first client should still be gated"
            await first.get_by_role("button", name="Stop", exact=True).click()
            await expect(first.locator("#connection_status")).to_have_text(
                "Ready", timeout=30000
            )
            assert not checkpoint.parent.exists(), (
                "Stopped temporary files were retained"
            )
            try:
                os.kill(worker, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError("Stopped Console worker is still alive")
            await first.screenshot(path=str(artifacts / "stopped.png"), full_page=True)
            await other_context.close()
        await first.set_viewport_size({"width": 390, "height": 844})
        await first.locator(".chat-card").scroll_into_view_if_needed()
        chat_box = await first.locator(".chat-card").bounding_box()
        data_box = await first.get_by_role("tablist").bounding_box()
        assert data_box["y"] >= chat_box["y"] + chat_box["height"] + 10
        editor = first.locator('[contenteditable="true"]')
        await editor.scroll_into_view_if_needed()
        assert await editor.evaluate("""el => {
            const r = el.getBoundingClientRect();
            const card = el.closest('.chat-card').getBoundingClientRect();
            const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            return r.height > 0 && r.top >= card.top && r.bottom <= card.bottom
                && (hit === el || el.contains(hit));
        }""")
        await first.screenshot(path=str(artifacts / "mobile.png"), full_page=True)
        assert await first.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        ), "The mobile layout overflows horizontally"
        assert not errors, errors
        (
            artifacts / ("lifecycle-result.json" if args.lifecycle else "result.json")
        ).write_text(
            json.dumps(
                {
                    "live": args.live or args.lifecycle,
                    "session": await first.locator("#session_info").inner_text(),
                    "browser_errors": errors,
                }
            )
        )
        await browser.close()
        print(
            "Browser checks passed"
            + (" with live model tool calls" if args.live or args.lifecycle else "")
        )


if __name__ == "__main__":
    asyncio.run(main())
