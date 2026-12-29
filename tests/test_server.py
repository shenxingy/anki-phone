import json
import time
import uuid
from pathlib import Path

import requests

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


def test_a_phone_in_use_stays_signed_in(world):
    conf = json.loads((world.data / "secrets.json").read_text())
    get = lambda days: requests.get(world.url + "/api/batch", cookies={"anki_phone": make_token(conf, days)})  # noqa: E731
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
    find = lambda w: client.get(f"{world.url}/api/lookup", params={"w": w}).json()  # noqa: E731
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


def test_media_is_served_but_nothing_else_is(world):
    client = world.client()
    batch(client, world)
    eventually(lambda: client.get(f"{world.url}/media/beep.wav").status_code == 200, 15)
    for name in ("..%2Fcollection.anki2", "..%2F..%2Fsecrets.json", "%2Fetc%2Fpasswd"):
        assert client.get(f"{world.url}/media/{name}").status_code == 404
    assert client.get(f"{world.url}/..%2Fserver.py").status_code == 404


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


def test_progress_counts_days_and_streak(world):
    col = world.desktop
    card = col.db.scalar("select id from cards limit 1")
    ends = col.sched.day_cutoff
    for ago, times in ((1, 3), (2, 1), (4, 2)):  # nothing yet today, a gap three days ago
        for i in range(times):
            stamp = (ends - ago * 86400 - 3600 * 5) * 1000 + i
            col.db.execute("insert into revlog values (?, ?, -1, 3, 1, 1, 2500, 900, 1)", stamp, card)
    col.set_config("touched", True)  # a bare insert does not mark the collection as changed
    world.desktop_sync()
    batch = world.client().get(f"{world.url}/api/batch").json()
    assert batch["week"] == [0, 0, 2, 0, 1, 3, 0]
    assert (batch["streak"], batch["done_today"], batch["new_today"]) == (2, 0, 0)
