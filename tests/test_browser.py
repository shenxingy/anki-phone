"""The whole trip in WebKit (Safari's engine) at iPhone size, including a dead server."""

import os
import re
import signal

import pytest
from conftest import ROOT
from playwright.sync_api import Error, expect, sync_playwright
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
        start(page)
        assert "pair" not in page.url
        yield page
        assert page.problems == []
        browser.close()


def until(page, expression):
    """Like wait_for_function, which needs eval and so clashes with the page's own security policy."""
    for _ in range(100):
        try:
            if page.evaluate(expression):
                return
        except Error:  # the page is just being replaced
            pass
        page.wait_for_timeout(100)
    raise AssertionError(f"never true: {expression}")


def start(page):
    page.click("#start")  # waits until there is something to review
    expect(page.locator("#show")).to_be_visible()


def updated(page):
    expect(page.locator("#status")).to_contain_text("更新，")
    return page.locator("#status").inner_text()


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
        start(page)


def test_offline_reviews_survive_a_reload_and_arrive_later(page, world):
    page.evaluate("navigator.serviceWorker.ready")
    until(page, "caches.open('shell-2').then(c => c.match('/')).then(Boolean)")
    page.reload()
    updated(page)
    start(page)
    world.stop()

    seen = [answer(page, 3), answer(page, 3)]
    page.reload()  # the app itself must open with no server
    expect(page.locator("#status")).to_contain_text("没连上服务器", timeout=15_000)
    expect(page.locator("#s-done")).to_have_text("2 次")
    start(page)
    expect(page.locator("#notice")).to_be_visible()
    assert word(page) not in seen
    seen.append(answer(page, 3))
    assert len(set(seen)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 3

    world.start()
    page.reload()
    updated(page)
    expect(page.locator("#headline")).to_have_text("今天还有 5 张")
    assert len(desktop_reviews(world, 3)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 0


def limit_new(world, page, count):
    col = world.desktop
    conf = col.decks.config_dict_for_deck_id(col.decks.id("Words"))
    conf["new"]["perDay"] = count
    col.decks.update_config(conf)
    world.desktop_sync()
    page.wait_for_timeout(1500)  # the server syncs every second here
    page.click("#go-home")
    expect(page.locator("#headline")).to_have_text(f"今天还有 {count} 张")


def test_home_shows_today_and_adds_words_at_any_time(page, world):
    limit_new(world, page, 2)
    expect(page.locator("#s-done")).to_have_text("0 次")
    start(page)
    answer(page, 3)
    page.click("#go-home")  # in the middle of the set
    expect(page.locator("#headline")).to_have_text("今天还有 1 张")
    expect(page.locator("#s-done")).to_have_text("1 次")
    expect(page.locator("#s-new")).to_have_text("1 个")
    expect(page.locator("#s-streak")).to_have_text("1 天")
    expect(page.locator("#week li").last).to_contain_text("1")
    expect(page.locator("#decks [aria-checked=true]")).to_contain_text("新词 1")
    page.click('[data-count="20"]')
    expect(page.locator("#more-note")).to_have_text("加好了，今天还有 7 个新词")  # all that the deck has
    expect(page.locator("#start")).to_contain_text("7 张")
    start(page)
    expect(page.locator("#counts .new")).to_have_text("7")


def test_refresh_shows_that_it_did_something(page, world):
    page.click("#go-home")
    before = updated(page)
    page.wait_for_timeout(1100)
    page.click("#refresh")
    expect(page.locator("#status")).not_to_have_text(before)
    after = updated(page)
    assert after != before
    pull = """(to) => {
      const fire = (type, y) => document.querySelector('#scroll').dispatchEvent(
        Object.assign(new Event(type), {touches: [{clientY: y}], changedTouches: [{clientY: y}]}));
      fire('touchstart', 100); fire('touchmove', to);
      const shown = document.querySelector('#status').textContent;
      fire('touchend', to);
      return shown;
    }"""
    page.wait_for_timeout(1100)
    assert page.evaluate(pull, 250) == "松开就刷新"
    expect(page.locator("#status")).not_to_have_text(after)
    updated(page)


def test_the_end_of_a_set_leads_home_and_the_last_card_can_be_undone(page, world):
    limit_new(world, page, 2)
    start(page)
    answer(page, 3)
    last = answer(page, 3)
    page.click("#undo")
    assert word(page) == last
    answer(page, 3)
    expect(page.locator("#done")).to_be_visible()
    expect(page.locator("#headline")).to_have_text("今天的背完了", timeout=10_000)  # without pressing anything
    expect(page.locator("#start")).to_be_disabled()
    expect(page.locator("#s-done")).to_have_text("2 次")


def test_a_known_new_word_is_replaced_while_reviewing(page, world):
    limit_new(world, page, 3)
    start(page)
    gone = word(page)
    page.click("#known")
    shown = word(page)
    expect(page.locator("#counts .new")).to_have_text("2")
    expect(page.locator("#counts .new")).to_have_text("3", timeout=10_000)  # topped up by itself
    assert word(page) == shown  # and the open card stayed
    seen = [answer(page, 3) for _ in range(3)]
    assert gone not in seen and len(set(seen)) == 3
    expect(page.locator("#headline")).to_have_text("今天的背完了", timeout=10_000)


def test_a_late_reply_does_not_bring_a_finished_word_back(page, world):
    limit_new(world, page, 1)
    start(page)
    page.evaluate("""() => {  // a slow network: nothing comes back until release()
      const real = window.fetch, held = [];
      let slow = true;
      window.fetch = (url, init) => slow && url === '/api/ops'
        ? new Promise((go) => held.push(go)).then(() => real(url, init)) : real(url, init);
      window.waitingReplies = () => held.length;
      window.release = (last) => { slow = !last; held.shift()(); };
    }""")
    answer(page, 2)
    page.wait_for_timeout(5400)
    assert page.evaluate("waitingReplies()") == 1
    word(page)
    page.click("#show")
    label = page.locator('[data-rating="2"] small')
    expect(label).to_have_text("")
    page.evaluate("release(false)")  # the reply describes this very step, so the button gets its text
    expect(label).not_to_have_text("")
    page.click('[data-rating="0"]')
    page.wait_for_timeout(5400)
    assert page.evaluate("waitingReplies()") == 1
    for rating in (2, 2):  # the first step again, then done
        page.click("#show")
        page.click(f'[data-rating="{rating}"]')
    expect(page.locator("#done")).to_be_visible()
    page.evaluate("release(true)")  # about a step that is long over
    page.wait_for_timeout(500)
    expect(page.locator("#done")).to_be_visible()
    expect(page.locator("#headline")).to_have_text("今天的背完了", timeout=15_000)
    assert [x[1] for x in desktop_reviews(world, 4)] == [3, 1, 3, 3]


def test_a_slow_start_is_not_a_blank_screen(page, world):
    page.click("#go-home")
    updated(page)
    page.evaluate("caches.delete('data')")
    os.kill(world.proc.pid, signal.SIGSTOP)
    try:
        page.evaluate("info = null; queue = []; void load()")
        expect(page.locator("#headline")).to_have_text("正在取今天的卡片…")
        expect(page.locator("#start")).to_be_disabled()
    finally:
        os.kill(world.proc.pid, signal.SIGCONT)
    start(page)
    font = "getComputedStyle(document.querySelector('.card')).fontFamily"
    assert page.frame_locator("#card").locator("body").evaluate(f"() => {font}") == "arial"  # the note type's own style


def test_an_open_app_picks_up_a_new_version(page, world):
    page.evaluate("navigator.serviceWorker.ready")
    old = page.evaluate("document.documentElement.dataset.version")
    page.click("#go-home")
    updated(page)
    page.evaluate("window.sameOldPage = true")
    world.stop()
    world.static_copy().joinpath("app.js").write_text((ROOT / "static/app.js").read_text() + "\nwindow.isNew = true;\n")
    world.start()
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")  # back on the screen
    until(page, "window.isNew === true")
    start(page)
    assert page.evaluate("document.documentElement.dataset.version") != old
    assert page.evaluate("window.sameOldPage") is None


def test_an_old_page_from_a_cache_does_not_reload_for_ever(page):
    page.evaluate("sessionStorage.clear()")
    page.add_init_script("""
        if (self === top) {  // not in the sandboxed card
          document.addEventListener("readystatechange", () => { document.documentElement.dataset.version = "stale"; });
          sessionStorage.opened = Number(sessionStorage.opened || 0) + 1;
        }
    """)
    page.reload()
    page.wait_for_timeout(2500)
    assert page.evaluate("Number(sessionStorage.opened)") == 2  # the reload above, and one try at renewing
    start(page)


def test_a_connection_that_hangs_gives_up_and_can_be_retried(page, world):
    page.click("#go-home")
    updated(page)
    os.kill(world.proc.pid, signal.SIGSTOP)  # accepts connections, never answers
    try:
        page.click("#refresh")
        expect(page.locator("#status")).to_have_text("正在更新…")
        expect(page.locator("#start")).to_be_enabled()  # the saved cards need no network
        expect(page.locator("#status")).to_contain_text("没连上服务器", timeout=25_000)
    finally:
        os.kill(world.proc.pid, signal.SIGCONT)
    page.click("#refresh")
    updated(page)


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
    until(page, "JSON.parse(localStorage.outbox).length === 0")
    page.reload()
    updated(page)
    start(page)
    assert word(page) == "honey"
