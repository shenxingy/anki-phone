"""The whole trip in WebKit (Safari's engine) at iPhone size, including a dead server."""

import os
import re
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from conftest import ROOT
from playwright.sync_api import Error, expect, sync_playwright
from test_server import desktop_reviews


def phone(p, browser, language="en-US"):
    look = {k: v for k, v in p.devices["iPhone 15 Pro"].items() if k != "default_browser_type"}
    return browser.new_context(**look, locale=language)


@pytest.fixture
def page(world):
    with sync_playwright() as p:
        browser = p.webkit.launch()
        page = phone(p, browser).new_page()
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
    expect(page.locator("#refresh")).to_be_enabled()
    expect(page.locator("#status")).to_contain_text("Updated ")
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


def left(page, kind="new"):
    return page.evaluate(f"left().{kind}")


def test_review_undo_and_sync(page, world):
    expect(page.locator("#undo")).to_be_hidden()
    assert left(page) == 8
    first = answer(page, 3)
    assert left(page) == 7
    page.click("#undo")
    assert word(page) == first
    assert left(page) == 8
    expect(page.locator("#undo")).to_be_hidden()
    answer(page, 2)
    page.wait_for_timeout(1500)
    assert page.evaluate("outbox.length") == 1  # kept back as long as it is the last one
    answer(page, 3)
    until(page, "outbox.length === 1")
    page.click("#go-home")  # nothing left to undo, so everything is handed in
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


def test_the_app_speaks_the_phones_language_or_the_one_that_was_set(world):
    with sync_playwright() as p:
        browser = p.webkit.launch()

        def greeting(language):
            page = phone(p, browser, language).new_page()
            page.goto(world.url)
            expect(page.locator("#login p").first).not_to_be_empty()
            manifest = page.locator("link[rel=manifest]").evaluate("(el) => el.href")
            assert page.request.get(manifest).json()["name"] == page.title()
            return page.locator("html").get_attribute("lang"), page.title()

        assert greeting("zh-TW") == ("zh-CN", "背单词")
        assert greeting("fr-FR") == ("en-US", "Cards")  # not translated yet
        world.stop()
        world.env["ANKI_PHONE_LANGUAGE"] = "zh"
        world.start()
        assert greeting("en-US") == ("zh-CN", "背单词")


def test_every_text_exists_in_every_language(page):
    texts = page.evaluate("""() => {
      const shape = (x) => typeof x === "object" ? Object.fromEntries(Object.entries(x).map(([k, v]) => [k, shape(v)]))
        : typeof x === "function" ? `takes ${x.length}` : typeof x;
      return Object.fromEntries(Object.entries(TEXT).map(([language, table]) => [language, shape(table)]));
    }""")
    assert len(texts) > 1 and all(table == texts["en"] for table in texts.values())
    used = page.evaluate("""() => ["text", "label", "hint"].flatMap(
      (kind) => [...document.querySelectorAll(`[data-${kind}]`)].map((el) => el.dataset[kind]))""")
    assert len(used) > 30 and not [key for key in used if texts["en"].get(key) != "string"]


def test_offline_reviews_survive_a_reload_and_arrive_later(page, world):
    page.evaluate("navigator.serviceWorker.ready")
    until(page, "caches.open('shell-2').then(c => c.match('/')).then(Boolean)")
    page.reload()
    updated(page)
    start(page)
    world.stop()

    seen = [answer(page, 3), answer(page, 3)]
    page.reload()  # the app itself must open with no server
    expect(page.locator("#problem")).to_contain_text("No connection to the server", timeout=15_000)
    expect(page.locator("#today")).to_contain_text("2 cards done (2 new)")
    start(page)
    expect(page.locator("#notice")).to_be_visible()
    assert word(page) not in seen
    seen.append(answer(page, 3))
    assert len(set(seen)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 3

    world.start()
    page.reload()
    updated(page)
    expect(page.locator("#headline")).to_have_text("5 cards left today")
    expect(page.locator("#today")).to_contain_text("3 cards done (3 new)")
    expect(page.locator("#problem")).to_be_hidden()
    assert len(desktop_reviews(world, 3)) == 3
    assert page.evaluate("JSON.parse(localStorage.outbox).length") == 0


def test_running_out_of_cards_offline_says_so(page, world):
    limit_new(world, page, 2)
    start(page)
    world.stop()
    answer(page, 3), answer(page, 3)
    expect(page.locator("#done-title")).to_have_text("That was every card saved on this phone")
    expect(page.locator("#again")).to_be_hidden()
    world.start()
    page.click("#stop")
    updated(page)
    expect(page.locator("#headline")).to_have_text("Done for today")
    assert len(desktop_reviews(world, 2)) == 2


def limit_new(world, page, count):
    col = world.desktop
    conf = col.decks.config_dict_for_deck_id(col.decks.id("Words"))
    conf["new"]["perDay"] = count
    col.decks.update_config(conf)
    world.desktop_sync()
    page.wait_for_timeout(1500)  # the server syncs every second here
    page.click("#go-home")
    expect(page.locator("#headline")).to_have_text(f"{count} card{'s' * (count > 1)} left today")


def test_home_shows_today_and_changes_the_number_of_new_words(page, world):
    limit_new(world, page, 2)
    expect(page.locator("#today")).to_be_hidden()
    start(page)
    answer(page, 3)
    page.click("#go-home")  # in the middle of the set
    expect(page.locator("#headline")).to_have_text("1 card left today")
    expect(page.locator("#detail")).to_have_text("under a minute · 1 new")
    expect(page.locator("#today")).to_have_text("1 card done (1 new) in 1 min")
    expect(page.locator("#active")).to_contain_text("Active on 1 of the last 7 days")
    expect(page.locator("#week li").last).to_contain_text("1")
    updated(page)

    page.click("#extra")
    expect(page.locator("#planned")).to_have_text("7 left")  # all that the deck has, and at once
    expect(page.locator("#headline")).to_have_text("7 cards left today")
    expect(page.locator("#extra")).to_be_disabled()
    until(page, "queue.length === 7")  # now they are really here
    expect(page.locator("#planned")).to_have_text("7 left")

    page.click("#fewer")  # and back
    page.click("#extra")
    page.click("#fewer")  # three quick taps are one change
    expect(page.locator("#planned")).to_have_text("0 left")
    until(page, "queue.length === 0 && link === 'ok'")
    expect(page.locator("#headline")).to_have_text("Done for today")
    page.click("#extra")
    until(page, "queue.length === 7")
    page.wait_for_timeout(300)
    assert page.evaluate("extras.length") == 0
    start(page)
    assert left(page) == 7


def test_refresh_shows_that_it_did_something(page, world):
    page.click("#go-home")
    before = updated(page)
    page.wait_for_timeout(1100)
    page.click("#refresh")
    expect(page.locator("#refresh")).to_have_text("Updated")
    after = updated(page)
    assert after != before
    expect(page.locator("#refresh")).to_have_text("Refresh")  # ready for the next time
    pull = """(to) => {
      const fire = (type, y) => document.querySelector('#scroll').dispatchEvent(
        Object.assign(new Event(type), {touches: [{clientY: y}], changedTouches: [{clientY: y}]}));
      fire('touchstart', 100); fire('touchmove', to);
      const shown = document.querySelector('#refresh').textContent;
      fire('touchend', to);
      return shown;
    }"""
    assert page.evaluate(pull, 250) == "Let go to refresh"
    expect(page.locator("#status")).not_to_have_text(after)
    updated(page)


def test_a_set_ends_with_a_summary_and_can_be_left_and_picked_up(page):
    page.click("#go-home")
    updated(page)
    page.evaluate("setSize = 3; render()")
    expect(page.locator("#start")).to_contain_text("Start a set 3 cards")
    start(page)
    expect(page.locator("#progress")).to_have_text("1 / 3 New")
    forgotten = answer(page, 0)
    expect(page.locator("#progress")).to_have_text("2 / 3 New")
    page.click("#go-home")
    expect(page.locator("#start")).to_contain_text("Continue this set 2 to go")
    start(page)
    expect(page.locator("#progress")).to_contain_text("2 / 3")
    answer(page, 3)
    last = answer(page, 3)
    expect(page.locator("#done-title")).to_have_text("Set finished")
    expect(page.locator("#result")).to_contain_text(re.compile(r"3 cards in \d+ s\. 2\sremembered, 1\sforgotten"))
    expect(page.locator("#missed")).to_have_text("Missed: " + forgotten)
    expect(page.locator("#ahead")).to_contain_text("6 cards left today")
    page.click("#undo")  # also from here
    assert word(page) == last
    expect(page.locator("#progress")).to_contain_text("3 / 3")
    answer(page, 3)
    page.click("#again")
    expect(page.locator("#progress")).to_contain_text("1 / 3")
    page.click("#go-home")
    expect(page.locator("#start")).to_contain_text("Start a set")


def test_the_end_of_the_day_offers_more_and_the_last_card_can_be_undone(page, world):
    limit_new(world, page, 2)
    start(page)
    expect(page.locator("#progress")).to_have_text("2 left New")
    answer(page, 3)
    last = answer(page, 3)
    expect(page.locator("#done-title")).to_have_text("Done for today")
    page.wait_for_timeout(1000)  # the numbers have been fetched again meanwhile
    page.click("#undo")
    assert word(page) == last
    answer(page, 3)
    expect(page.locator("#done-title")).to_have_text("Done for today")
    expect(page.locator("#again")).to_contain_text("Learn 6 more")
    page.click("#stop")
    expect(page.locator("#headline")).to_have_text("Done for today")
    expect(page.locator("#today")).to_contain_text("2 cards done")
    updated(page)
    expect(page.locator("#start")).to_contain_text("Learn 6 more")
    page.click("#start")  # straight into them
    assert word(page)
    assert left(page) == 6


def test_a_known_new_word_is_replaced_while_reviewing(page, world):
    limit_new(world, page, 3)
    start(page)
    gone = [word(page)]
    page.click("#known")
    shown = word(page)
    assert left(page) == 2
    page.click("#undo")
    assert word(page) == gone[0]
    page.click("#known")
    assert word(page) == shown
    seen = [answer(page, 3)]  # now the known word is handed in
    until(page, "left().new === 2")  # topped up by itself, and not as a surprise at the end
    seen.append(answer(page, 3))
    gone.append(word(page))
    page.click("#known")  # the last one: its replacement comes right away
    until(page, f"current && current.word !== '{gone[1]}'")
    seen.append(answer(page, 3))
    assert len(set(seen + gone)) == 5
    expect(page.locator("#done-title")).to_have_text("Done for today")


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
    until(page, "waitingReplies() === 1")  # the only word, back at once: its answer is not kept waiting
    word(page)
    page.click("#show")
    label = page.locator('[data-rating="2"] small')
    expect(label).to_have_text("")
    page.evaluate("release(false)")  # the reply describes this very step, so the button gets its text
    expect(label).to_have_text("1d")
    page.click('[data-rating="0"]')
    until(page, "waitingReplies() === 1")
    for rating in (2, 2):  # the first step again, then done
        page.click("#show")
        page.click(f'[data-rating="{rating}"]')
    expect(page.locator("#done")).to_be_visible()
    page.evaluate("release(true)")  # about a step that is long over
    page.wait_for_timeout(800)
    expect(page.locator("#done-title")).to_have_text("Done for today")
    page.click("#stop")
    expect(page.locator("#headline")).to_have_text("Done for today")
    assert [x[1] for x in desktop_reviews(world, 4)] == [3, 1, 3, 3]


def test_a_tap_on_the_card_shows_the_answer(page):
    shown = word(page)
    frame = page.frame_locator("#card")
    frame.locator("#qa").evaluate("(el) => el.insertAdjacentHTML('beforeend', '<button>hint</button>')")
    page.wait_for_timeout(400)
    frame.locator("button").click()  # the card's own controls keep working
    page.wait_for_timeout(200)
    assert page.evaluate("side") == "q"
    box = page.locator("#card").bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] - 40)  # empty space
    expect(page.locator("#ratings")).to_be_visible()
    expect(page.locator('[data-rating="2"] small')).to_have_text("<10m")
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] - 40)  # nothing more to show
    page.wait_for_timeout(400)
    assert word(page) == shown and page.evaluate("side") == "a"


def test_a_script_in_a_card_reaches_neither_the_session_nor_other_sites(page, world):
    """Shared decks can contain scripts. This one tries everything it can think of."""
    calls = []

    class OtherSite(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_):
            pass

    site = ThreadingHTTPServer(("127.0.0.1", 0), OtherSite)
    Thread(target=site.serve_forever, daemon=True).start()
    word(page)
    page.evaluate("""([site, home]) => {
      window.told = {};
      addEventListener("message", (e) => { if (e.data.name) told[e.data.name] = e.data.value; });
      const card = async (site, home) => {
        const tell = async (name, attempt) => {
          let value;
          try { value = await attempt(); } catch (e) { value = "blocked"; }
          parent.postMessage({ name, value: String(value) }, "*");
        };
        await tell("cookie", () => document.cookie || "blocked");
        await tell("page", () => parent.document.title);
        await tell("storage", () => localStorage.length);
        await tell("batch", async () => (await fetch(home + "/api/batch", { credentials: "include" })).text());
        await tell("change", async () => (await fetch(home + "/api/ops",
          { method: "POST", credentials: "include", headers: { "x-app": "1" }, body: '{"ops": []}' })).status);
        await tell("fetch", async () => (await fetch(site + "/fetch")).status);
        await tell("beacon", () => (navigator.sendBeacon(site + "/beacon"), "tried"));
        new Image().src = site + "/image";
        await tell("window", () => open(site + "/window") || "blocked");
        await tell("top", () => { top.location = site + "/top"; return "tried"; });
        await tell("end", () => new Promise((done) => setTimeout(done, 500)));
        location = site + "/frame";
      };
      current.q = `<script>(${card})(${JSON.stringify(site)}, ${JSON.stringify(home)})<\\/script>`;
      draw();
    }""", [f"http://127.0.0.1:{site.server_port}", world.url])
    until(page, "'end' in told")
    page.wait_for_timeout(700)
    told = page.evaluate("told")
    site.shutdown()
    assert {k for k, v in told.items() if v == "blocked"} >= {"cookie", "page", "storage", "batch", "change", "fetch", "window"}, told
    assert calls == []
    assert page.url.startswith(world.url)


def test_a_double_tap_does_not_rate_the_card(page):
    shown = word(page)
    page.wait_for_timeout(400)
    box = page.locator("#show").bounding_box()
    for x in (0.1, 0.9):  # where a rating is about to appear
        page.mouse.dblclick(box["x"] + box["width"] * x, box["y"] + box["height"] / 2)
        page.wait_for_timeout(500)
        assert page.evaluate("[side, round.done]") == ["a", 0]
        page.evaluate("side = 'q'; draw()")
        page.wait_for_timeout(400)
    assert word(page) == shown


def test_the_words_sound_plays_and_moving_on_stops_it(page):
    page.evaluate("current.q_audio = current.a_audio; current.a_audio = []; draw(); player.loop = true")  # a long word on the front
    page.click("#play")
    until(page, "!player.paused && player.currentTime > 0")
    page.click("#show")  # looking at the answer does not cut the word off
    page.wait_for_timeout(400)
    assert not page.evaluate("player.paused")
    page.click("#go-home")
    until(page, "player.paused")


def test_going_back_leads_home(page):
    answer(page, 3)  # cards come and go without leaving steps to go back through
    answer(page, 3)
    page.click("#open-add")
    for text in ("honey", "grape"):
        page.fill("#word", text)
        page.click("#lookup .primary")
        expect(page.frame_locator("iframe#preview").locator("#qa")).to_contain_text(text)
    shown = word(page)
    page.go_back()
    expect(page.locator("#add")).to_be_hidden()
    expect(page.locator("#headline")).to_be_visible()
    updated(page)
    page.go_forward()
    expect(page.locator("#show")).to_be_visible()
    assert word(page) == shown


def test_light_cards_turn_dark_at_night_and_dark_ones_stay(page):
    word(page)
    html = page.frame_locator("#card").locator("html")
    look = lambda css: page.evaluate("(css) => { current.css = css; draw(); }", css)
    expect(html).not_to_have_class("dim")
    page.emulate_media(color_scheme="dark")
    expect(html).to_have_class("dim")  # Anki's own style: black on white
    look(".card { background-color: #000; color: #fff }")
    expect(html).not_to_have_class("dim")
    look("html { background: #f5f5f5 }")
    expect(html).to_have_class("dim")
    look(".card { background: #fff } .nightMode { background: #111 }")
    expect(page.frame_locator("#card").locator("body")).to_have_class(re.compile("nightMode"))
    expect(html).not_to_have_class("dim")
    page.emulate_media(color_scheme="light")
    expect(page.frame_locator("#card").locator("body")).not_to_have_class(re.compile("nightMode"))


def test_switching_decks(page, world):
    col = world.desktop
    note = col.new_note(col.models.by_name("Basic"))
    note.fields[:] = ["otter", "meaning of otter"]
    col.add_note(note, col.decks.id("Animals"))
    world.desktop_sync()
    page.wait_for_timeout(1500)
    page.click("#go-home")
    updated(page)
    expect(page.locator("#deck")).to_have_text("Words")
    page.click("#deck-section summary")
    expect(page.locator("#decks [aria-checked=true]")).to_contain_text("8 new")
    page.click("#decks button:has-text('Animals')")
    expect(page.locator("#deck")).to_have_text("Animals")
    expect(page.locator("#headline")).to_have_text("1 card left today")
    start(page)
    assert word(page) == "otter"


def test_a_slow_start_is_not_a_blank_screen(page, world):
    page.click("#go-home")
    updated(page)
    page.evaluate("caches.delete('data')")
    os.kill(world.proc.pid, signal.SIGSTOP)
    try:
        page.evaluate("info = null; queue = []; void refresh()")
        expect(page.locator("#headline")).to_have_text("Getting today’s cards…")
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
    page.evaluate("patienceMs = 4000")
    os.kill(world.proc.pid, signal.SIGSTOP)  # accepts connections, never answers
    try:
        page.click("#refresh")
        expect(page.locator("#refresh")).to_have_text("Updating…")
        expect(page.locator("#start")).to_be_enabled()  # the saved cards need no network
        expect(page.locator("#problem")).to_contain_text("No connection to the server", timeout=9_000)
    finally:
        os.kill(world.proc.pid, signal.SIGCONT)
    page.click("#refresh")
    updated(page)
    expect(page.locator("#problem")).to_be_hidden()


def test_look_up_promote_and_add(page, world):
    page.click("#open-add")
    page.fill("#word", "honey")
    page.click("#lookup .primary")
    expect(page.frame_locator("iframe#preview").locator("#qa")).to_contain_text("meaning of honey")
    page.click("#promote")
    page.fill("#word", "zebra")
    page.press("#word", "Enter")
    expect(page.locator("#add-status")).to_contain_text("Not in your cards yet")
    page.fill("#back", "striped animal")
    page.mouse.click(200, 40)  # beside the sheet, but something is typed
    page.click("#new-card .primary")
    expect(page.locator("#new-card")).to_be_hidden()
    page.mouse.click(200, 40)
    expect(page.locator("#add")).to_be_hidden()
    until(page, "JSON.parse(localStorage.outbox).length === 0")
    page.reload()
    updated(page)
    start(page)
    assert word(page) == "honey"
