"""The whole trip in WebKit (Safari's engine) at iPhone size, including a dead server."""

import re

import pytest
from playwright.sync_api import expect, sync_playwright
from test_server import desktop_reviews


@pytest.fixture
def page(world):
    with sync_playwright() as p:
        browser = p.webkit.launch()
        context = browser.new_context(**{k: v for k, v in p.devices["iPhone 15 Pro"].items() if k != "default_browser_type"}, locale="zh-CN")
        page = context.new_page()
        page.problems = []
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.goto(f"{world.url}/#pair={world.pairing_code()}")
        expect(page.locator("#show")).to_be_visible()
        assert "pair" not in page.url
        yield page
        assert page.problems == []
        browser.close()


def word(page):
    text = page.frame_locator("#card").locator("#qa")
    expect(text).to_contain_text(re.compile(r"\w+"))
    return text.inner_text().split()[0]


def answer(page, rating):
    shown = word(page)
    page.click("#show")
    expect(page.frame_locator("#card").locator("#qa")).to_contain_text("meaning of " + shown)
    page.click(f'[data-rating="{rating}"]')
    return shown


def test_review_undo_and_sync(page, world):
    expect(page.locator("#counts .new")).to_have_text("8")
    first = answer(page, 3)
    expect(page.locator("#counts .new")).to_have_text("7")
    page.click("#undo")
    assert word(page) == first
    expect(page.locator("#counts .new")).to_have_text("8")
    answer(page, 2)
    answer(page, 3)
    rows = desktop_reviews(world, 2)
    assert [r[1] for r in rows] == [3, 4]  # the undone tap never left the phone


def test_typing_the_code_instead_of_opening_the_link(world):
    with sync_playwright() as p:
        page = p.webkit.launch().new_page()
        page.goto(world.url)
        page.fill("#code", "WRONG234")
        page.click("#login button")
        expect(page.locator("#login-error")).not_to_be_empty()
        page.fill("#code", world.pairing_code())
        page.click("#login button")
        expect(page.locator("#show")).to_be_visible()


def test_offline_reviews_survive_a_reload_and_arrive_later(page, world):
    page.evaluate("navigator.serviceWorker.ready")
    page.wait_for_function("caches.open('shell-1').then(c => c.match('/app.js')).then(Boolean)")
    page.reload()
    expect(page.locator("#show")).to_be_visible()
    world.stop()

    seen = [answer(page, 3), answer(page, 3)]
    page.reload()  # the app itself must open with no server
    expect(page.locator("#show")).to_be_visible(timeout=15_000)
    expect(page.locator("#notice")).to_be_visible()
    assert word(page) not in seen
    seen.append(answer(page, 3))
    assert len(set(seen)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 3

    world.start()
    page.reload()
    expect(page.locator("#counts .new")).to_have_text("5")
    assert len(desktop_reviews(world, 3)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 0


def test_the_end_of_the_day_says_so_and_offers_more(page, world):
    col = world.desktop
    conf = col.decks.config_dict_for_deck_id(col.decks.id("Words"))
    conf["new"]["perDay"] = 2
    col.decks.update_config(conf)
    world.desktop_sync()
    page.wait_for_timeout(1500)  # the server syncs every second here
    page.reload()
    expect(page.locator("#counts .new")).to_have_text("2")
    answer(page, 3)
    last = answer(page, 3)
    page.click("#undo")  # the last card can still be taken back
    assert word(page) == last
    answer(page, 3)
    expect(page.locator("#done-title")).to_have_text("今天的背完了", timeout=10_000)  # without pressing anything
    before = page.locator("#done-text").inner_text()
    page.wait_for_timeout(1100)
    page.click("#reload")
    expect(page.locator("#done-text")).not_to_have_text(before)
    expect(page.locator("#done-text")).to_contain_text("今天复习了 2 次")
    page.click("#more")
    expect(page.locator("#counts .new")).to_have_text("6")


def test_look_up_promote_and_add(page, world):
    page.click("#open-add")
    page.fill("#word", "honey")
    page.click("#lookup .primary")
    expect(page.frame_locator("#preview").locator("#qa")).to_contain_text("meaning of honey")
    page.click("#promote")
    page.fill("#word", "zebra")
    page.click("#lookup .primary")
    page.fill("#back", "striped animal")
    page.click("#new-card .primary")
    expect(page.locator("#new-card")).to_be_hidden()
    page.click("#close-add")
    page.wait_for_function("JSON.parse(localStorage.outbox).length === 0")
    page.reload()
    assert word(page) == "honey"
