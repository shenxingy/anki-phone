import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import requests
from conftest import ROOT

from server import make_token


def op(kind, **fields):
    return {"uid": str(uuid.uuid4()), "type": kind, "at": int(time.time() * 1000), **fields}


def send(client, world, *ops):
    res = client.post(f"{world.url}/api/ops", json={"ops": list(ops)})
    assert res.ok, res.text
    return res.json()["results"]


def batch(client, world):
    return client.get(f"{world.url}/api/batch").json()


def eventually(check, seconds=8):
    end = time.time() + seconds
    while not (value := check()):
        assert time.time() < end, "timed out"
        time.sleep(0.2)
    return value


def desktop_reviews(world, n):
    def check():
        world.desktop_sync()
        rows = world.reviews()
        return rows if len(rows) >= n else None

    return eventually(check)


def test_the_command_says_what_is_missing(tmp_path):
    env = {**os.environ, "ANKI_PHONE_DATA": str(tmp_path / "data")}
    cmd = [sys.executable, ROOT / "server.py"]
    run = lambda *args: subprocess.run([*cmd, *args], env=env, check=False, capture_output=True, text=True)
    assert "server.py setup" in run().stderr and "server.py setup" in run("pair", "https://x").stderr
    assert "usage" in run("pair").stderr and "usage" in run("sutep").stderr
    assert run("setup").returncode == 0 and "already exists" in run("setup").stderr
    assert "https://x/#pair=" in run("pair", "https://x/").stdout


def test_everything_needs_a_login(world):
    for path in ("/api/batch", "/api/lookup?w=apple", "/media/beep.wav"):
        assert requests.get(world.url + path).status_code == 401
    assert requests.post(world.url + "/api/ops", json={"ops": []}).status_code == 401
    forged = {"anki_phone": "9999999999." + "0" * 64}
    assert requests.get(world.url + "/api/batch", cookies=forged).status_code == 401


def pair_status(world, code):
    return requests.post(world.url + "/api/login", json={"code": code}).status_code


def test_a_pairing_code_works_once_and_expires(world):
    code = world.pairing_code()
    assert pair_status(world, f" {code[:4].lower()}-{code[4:]} ") == 200
    assert pair_status(world, code) == 403
    code = world.pairing_code()
    saved = world.data / "pairing.json"
    saved.write_text(json.dumps({**json.loads(saved.read_text()), "expires": time.time() - 1}))
    assert pair_status(world, code) == 403


def test_guessing_codes_is_slowed_down(world):
    code = world.pairing_code()
    assert [pair_status(world, "AAAAAAAA") for _ in range(9)] == [403] * 8 + [429]
    assert pair_status(world, code) == 429


def test_a_stranger_cannot_make_the_sign_in_fail_badly(world):
    send = lambda data: requests.post(world.url + "/api/login", data=data).status_code
    assert [send(junk) for junk in (b"", b"[]", b'"x"', b"\xff\xfe", b"[" * 900)] == [400] * 5
    assert send(b" " * 5_000_000) == 413
    assert pair_status(world, world.pairing_code()) == 200  # and none of that counts as a wrong code


def test_a_phone_in_use_stays_signed_in(world):
    conf = json.loads((world.data / "secrets.json").read_text())
    get = lambda days: requests.get(world.url + "/api/batch", cookies={"anki_phone": make_token(conf, days)})
    assert get(-1).status_code == 401
    assert "anki_phone" in get(3).cookies  # nearly expired: renewed on use
    assert "anki_phone" not in get(400).cookies


def test_post_needs_the_app_header(world):
    client = world.client()
    del client.headers["x-app"]
    assert client.post(world.url + "/api/ops", json={"ops": []}).status_code == 400


def test_phone_never_seeds_an_empty_server(empty_world):
    client = empty_world.client()
    first = batch(client, empty_world)
    assert first["sync"] == "waiting_for_desktop" and first["cards"] == []
    empty_world.seed()
    assert empty_world.desktop_sync() == "FULL_UPLOAD"
    assert len(batch(client, empty_world)["cards"]) == 8


def test_a_batch_is_small_enough_for_a_slow_uplink(world):
    col = world.desktop
    basic = col.models.by_name("Basic")
    basic["css"] = ".card { font-size: 20px } /* " + "x" * 50_000 + " */"
    col.models.update_dict(basic)
    world.desktop_sync()
    res = world.client().get(f"{world.url}/api/batch")
    batch = res.json()
    assert len(batch["cards"]) == 8
    assert batch["styles"] == [basic["css"]]
    assert {c["style"] for c in batch["cards"]} == {0}
    assert res.headers["content-encoding"] == "gzip"


def test_cards_with_big_pictures_come_in_parts(world):
    col = world.desktop
    noise = os.urandom(900_000)
    for i, nid in enumerate(col.find_notes("")):
        (Path(col.media.dir()) / f"{i}.png").write_bytes(noise + bytes([i]))
        note = col.get_note(nid)
        note.fields[1] += f'<img src="{i}.png">'
        col.update_note(note)
    world.desktop_sync()
    client = world.client()
    now = eventually(lambda: (b := batch(client, world)) and "data:image" in b["cards"][-1]["a"] and b, 15)
    assert 1 < len(now["cards"]) < 8 and now["decks"][0]["new"] == 8  # the phone knows that there are more
    send(client, world, *(op("answer", card=c["id"], rating=3) for c in now["cards"]))
    assert not {c["id"] for c in now["cards"]} & {c["id"] for c in batch(client, world)["cards"]}


def test_answers_reach_the_desktop_once_with_their_own_time(world):
    client = world.client()
    cards = batch(client, world)["cards"]
    # Last card first: offline answers rarely match the order of the server's queue.
    an_hour_ago = int(time.time() * 1000) - 3_600_000
    answers = [
        op("answer", card=cards[-1]["id"], rating=3, at=an_hour_ago, took=1500),
        op("answer", card=cards[2]["id"], rating=0, at=an_hour_ago + 5000, took=900),
    ]
    first = send(client, world, *answers)
    assert [r["status"] for r in first] == ["ok", "ok"]
    assert send(client, world, *answers) == first
    rows = desktop_reviews(world, 2)
    assert rows == [[int(cards[-1]["id"]), 4, an_hour_ago], [int(cards[2]["id"]), 1, an_hour_ago + 5000]]


def test_answers_in_any_order_when_there_is_only_one_deck(empty_world):
    col = empty_world.desktop
    for word in ("one", "two", "three"):
        note = col.new_note(col.models.by_name("Basic"))
        note.fields[:] = [word, "x"]
        col.add_note(note, 1)
    assert col.decks.count() == 1
    empty_world.desktop_sync()
    client = empty_world.client()
    cards = batch(client, empty_world)["cards"]
    answers = [op("answer", card=c["id"], rating=3) for c in reversed(cards)]
    assert [r["status"] for r in send(client, empty_world, *answers)] == ["ok"] * 3
    assert [d["name"] for d in batch(client, empty_world)["decks"]] == ["Default"]


def test_a_later_desktop_review_wins(world):
    client = world.client()
    card = batch(client, world)["cards"][0]
    col = world.desktop
    top = col.sched.get_queued_cards(fetch_limit=1).cards[0]
    assert str(top.card.id) == card["id"]
    shown = col.get_card(top.card.id)
    shown.start_timer()
    review = col.sched.build_answer(card=shown, states=top.states, rating=2)
    col.sched.answer_card(review)
    world.desktop_sync()
    time.sleep(0.1)
    send(client, world)  # nothing to apply, but makes the phone side sync
    stale = op("answer", card=card["id"], rating=0, at=int(time.time() * 1000) - 60_000)
    eventually(lambda: send(client, world, {**stale, "uid": str(uuid.uuid4())})[0]["status"] == "superseded")


def test_one_bad_operation_does_not_block_the_rest(world):
    client = world.client()
    card = batch(client, world)["cards"][0]["id"]
    results = send(
        client, world, op("answer", card="1", rating=2), op("nonsense"), op("answer", card=card, rating=9),
        op("answer", card=card, rating=2),
    )
    assert [r["status"] for r in results] == ["missing", "failed", "failed", "ok"]


def test_suspend_promote_lookup_and_add(world):
    client = world.client()
    cards = batch(client, world)["cards"]
    find = lambda w: client.get(f"{world.url}/api/lookup", params={"w": w}).json()
    assert find("HONEY")["is_new"] and not find("zebra")["found"]
    send(
        client, world, op("suspend", card=cards[0]["id"]), op("promote", card=find("honey")["card"]["id"]),
        op("add", front="zebra <b>", back="striped\nanimal"),
    )
    after = batch(client, world)["cards"]
    assert "honey" in after[0]["q"] and cards[0]["id"] not in [c["id"] for c in after]

    def added():
        world.desktop_sync()
        return world.desktop.db.first("select flds from notes where flds like 'zebra%'")

    assert eventually(added) == ["zebra &lt;b&gt;\x1fstriped<br>animal"]


def test_adding_works_without_a_plain_note_type(world):
    col = world.desktop
    for m in col.models.all():
        if len(m["flds"]) == 2 and len(m["tmpls"]) == 1 and m["type"] == 0:
            col.models.remove(m["id"])
    assert world.desktop_sync().startswith("FULL")
    client = world.client()
    eventually(lambda: not batch(client, world)["cards"])  # their cards went with them
    assert send(client, world, op("add", front="zebra", back="striped"))[0]["status"] == "ok"
    assert batch(client, world)["cards"][0]["word"] == "zebra"


def test_media_is_served_but_nothing_else_is(world):
    client = world.client()
    batch(client, world)
    eventually(lambda: client.get(f"{world.url}/media/beep.wav").status_code == 200, 15)
    for name in ("..%2Fcollection.anki2", "..%2F..%2Fsecrets.json", "%2Fetc%2Fpasswd"):
        assert client.get(f"{world.url}/media/{name}").status_code == 404
    assert client.get(f"{world.url}/..%2Fserver.py").status_code == 404


def test_cards_to_type_in_still_say_what_is_right(world):
    col = world.desktop
    typed = col.new_note(col.models.by_name("Basic (type in the answer)"))
    typed.fields[:] = ["capital of Portugal", "<b>Lisbon</b> [sound:beep.wav]"]
    model = col.models.by_name("Cloze")
    for side in ("qfmt", "afmt"):
        model["tmpls"][0][side] = "{{cloze:Text}} {{type:cloze:Text}}"
    col.models.update_dict(model)
    cloze = col.new_note(model)
    cloze.fields[0] = "Paris is in {{c1::France}}, Rome in {{c2::Italy}}"
    for note in (typed, cloze):
        col.add_note(note, col.decks.id("Words"))
    world.desktop_sync()
    seen = lambda html: " ".join(re.sub("<[^>]*>", " ", html).split())
    cards = {(c["word"][:5], c["ord"]): (seen(c["q"]), seen(c["a"])) for c in batch(world.client(), world)["cards"]}
    assert cards["capit", 1] == ("capital of Portugal", "capital of Portugal Lisbon")
    assert cards["Paris", 2] == ("Paris is in France , Rome in [...]", "Paris is in France , Rome in Italy Italy")


def test_impossible_file_names_break_nothing(world):
    col = world.desktop
    note = col.new_note(col.models.by_name("Basic"))
    note.fields[:] = [f'odd <img src="{"x" * 5000}.png"> <img src="%00">', "meaning"]
    col.add_note(note, col.decks.id("Words"))
    world.desktop_sync()
    client = world.client()
    assert "odd" in [c["word"] for c in batch(client, world)["cards"]]
    for path in ("/%00", "/media/%00", "/media/" + "x" * 5000):
        assert client.get(world.url + path).status_code == 404


def test_new_audio_arrives_without_opening_the_app(world):
    client = world.client()
    (Path(world.desktop.media.dir()) / "late.wav").write_bytes(b"RIFF")
    world.desktop_sync()
    eventually(lambda: client.get(f"{world.url}/media/late.wav").status_code == 200, 15)


def test_forced_upload_from_the_desktop_keeps_a_backup(world):
    client = world.client()
    batch(client, world)
    col = world.desktop
    basic = col.models.by_name("Basic")
    col.models.add_field(basic, col.models.new_field("Extra"))
    col.models.update_dict(basic)
    assert world.desktop_sync().startswith("FULL")
    send(client, world)

    backups = world.data / "phone" / "backups"
    eventually(lambda: backups.exists() and list(backups.iterdir()))
    assert len(batch(client, world)["cards"]) == 8


def test_a_finished_learning_step_is_not_answered_again(world):
    phone = world.client()
    card = phone.get(f"{world.url}/api/batch").json()["cards"][0]["id"]
    op = {"type": "answer", "card": card, "took": 900}
    now = int(time.time() * 1000)
    ops = [
        {**op, "uid": "a", "kind": "new", "rating": 2, "at": now - 9000},
        {**op, "uid": "b", "kind": "learn", "rating": 2, "at": now - 6000},
        {**op, "uid": "c", "kind": "learn", "rating": 2, "at": now - 3000},  # shown once too often
    ]
    results = phone.post(f"{world.url}/api/ops", json={"ops": ops}).json()["results"]
    assert [r["status"] for r in results] == ["ok", "ok", "superseded"]


def past_review(col, card, days_ago, i=0, ms=900):
    stamp = (col.sched.day_cutoff - days_ago * 86400 - 3600 * 5) * 1000 + i
    col.db.execute("insert into revlog values (?, ?, -1, 3, 1, 1, 2500, ?, 1)", stamp, card, ms)
    col.set_config("touched", stamp)  # a bare insert does not mark the collection as changed


def test_progress_counts_words_per_day(world):
    col = world.desktop
    cards = col.db.list("select id from cards limit 3")
    for ago, words, times in ((1, 3, 2), (2, 1, 1), (4, 2, 1)):  # nothing yet today, a gap three days ago
        for card in cards[:words]:
            for i in range(times):
                past_review(col, card, ago, card % 1000 * 10 + i)
    world.desktop_sync()
    now = batch(world.client(), world)
    assert now["week"] == [0, 0, 2, 0, 1, 3, 0]
    assert (now["words_today"], now["new_today"], now["ms_today"]) == (0, 0, 0)
    assert now["pace"] == {"new": 30, "review": 8, "answer": 8}  # too little to go by, so the usual


def test_pace_comes_from_the_persons_own_reviews(world):
    col = world.desktop
    basic = col.models.by_name("Basic")
    for i in range(30):
        note = col.new_note(basic)
        note.fields[:] = [f"extra{i}", "x"]
        col.add_note(note, col.decks.id("Words"))
    for i, card in enumerate(col.db.list("select id from cards")):
        past_review(col, card, 5, i * 10, ms=4000)  # twice on its first day, once on a later one
        past_review(col, card, 5, i * 10 + 1, ms=6000)
        past_review(col, card, 3, i * 10, ms=5000)
        past_review(col, card, 40, i * 10, ms=60_000) if i == 0 else None  # long ago, so not today's pace
    world.desktop_sync()
    pace = batch(world.client(), world)["pace"]
    assert pace["new"] == 10 and pace["answer"] == 5 and 5 <= pace["review"] < 5.2


def test_todays_new_words_can_be_raised_and_taken_back(world):
    client = world.client()
    col = world.desktop
    conf = col.decks.config_dict_for_deck_id(col.decks.id("Words"))
    conf["new"]["perDay"] = 3
    col.decks.update_config(conf)
    world.desktop_sync()
    now = batch(client, world)
    new = lambda: batch(client, world)["decks"][0]["new"]
    more = lambda count, **kw: send(client, world, op("more", deck=now["deck"], count=count, **kw))[0]["status"]
    assert (new(), now["new_left"]) == (3, 8)
    assert (more(4), new()) == ("ok", 7)
    assert (more(-4), new()) == ("ok", 3)
    assert (more(-3), new()) == ("ok", 0)
    assert (more(2), new()) == ("ok", 2)
    yesterday = int(time.time() * 1000) - 25 * 3_600_000
    assert (more(5, at=yesterday), new()) == ("superseded", 2)  # it was about a day that is over


def test_a_batch_says_what_is_left_for_later(world):
    client = world.client()
    now = batch(client, world)
    assert [c["word"] for c in now["cards"]][:2] == ["apple", "brave"]
    assert now["tomorrow"] == 0 and not any(c["today"] for c in now["cards"])
    cards = [c["id"] for c in now["cards"]]
    send(client, world, op("answer", card=cards[0], rating=2), op("answer", card=cards[1], rating=2))
    send(client, world, op("answer", card=cards[1], rating=2))  # done with the steps, back in a day
    now = batch(client, world)
    assert now["tomorrow"] == 1
    assert (now["words_today"], now["new_today"]) == (2, 2)
    assert {c["word"]: c["today"] for c in now["cards"]}["apple"] is True
