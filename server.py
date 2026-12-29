"""anki-phone: review your own Anki collection from a phone browser, offline included.

Two pieces run on one machine:
  * Anki's official sync server (`anki.syncserver`), which the desktop app syncs with;
  * this web app, which is just another Anki client of that sync server.

Scheduling is always done by Anki's own library. The phone only records what was tapped
and when, so it can work offline and hand the ratings in later.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from anki import scheduler_pb2 as sp
from anki.collection import Collection
from anki.stdmodels import get_stock_notetypes
from anki.utils import ids2str
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

log = logging.getLogger("anki-phone")

ROOT = Path(__file__).resolve().parent
STATIC = Path(os.environ.get("ANKI_PHONE_STATIC", ROOT / "static")).resolve()
DATA = Path(os.environ.get("ANKI_PHONE_DATA", ROOT / "data")).resolve()
PORT = int(os.environ.get("ANKI_PHONE_PORT", "8088"))
SYNC_PORT = int(os.environ.get("ANKI_PHONE_SYNC_PORT", "8090"))
SYNC_EVERY = float(os.environ.get("ANKI_PHONE_SYNC_EVERY", "120"))  # seconds
INSECURE = os.environ.get("ANKI_PHONE_INSECURE_COOKIE") == "1"  # plain-http testing only
ADD_DECK = os.environ.get("ANKI_PHONE_ADD_DECK", "My cards")
LANGUAGE = os.environ.get("ANKI_PHONE_LANGUAGE", "auto")  # a block in static/text.js, or whatever the phone is set to

COOKIE = "anki_phone"
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no look-alikes
CODE_MINUTES = 10
MAX_PICTURE = 1_500_000  # bytes; a bigger one is not shown
MAX_BATCH = 4_000_000  # characters, nearly all of them pictures; the phone comes back for the rest
PLAY_TAG = re.compile(r"\[anki:play:[qa]:\d+\]")
TYPE_TAG = re.compile(r"\[\[type:([^\]]*:)?([^\]:]*)\]\]")
SOUND_TAG = re.compile(r"\[sound:[^\]]*\]")
CSS_IMPORT = re.compile(r"""@import\s+(?:url\()?\s*['"]?([^'")\s;]+)['"]?\s*\)?\s*;?""")
CSS_URL = re.compile(r"""url\(\s*['"]?([^'")]+)['"]?\s*\)""")
IMG_SRC = re.compile(r"""(<img\b[^>]*?\bsrc\s*=\s*)(["'])(.*?)\2""", re.IGNORECASE | re.DOTALL)


def file_in(folder: Path, name: str) -> Path | None:
    """The file of that name right in the folder. Names come from cards and from strangers."""
    try:
        path = (folder / name).resolve()
        return path if path.parent == folder and path.is_file() else None
    except (OSError, ValueError):  # too long for any file, or not a name at all
        return None


# ── secrets ──────────────────────────────────────────────────────────────────


def write_private(path: Path, value: dict) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f, indent=2)


def setup() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / "secrets.json"
    if path.exists():
        sys.exit(f"{path} already exists; delete it first to start over")
    conf = {
        "session_key": secrets.token_hex(32),
        "sync_user": "me",
        "sync_password": secrets.token_urlsafe(18),
    }
    write_private(path, conf)
    print(f"wrote {path}; the desktop app signs in with sync_user / sync_password from it")


def pair(address: str) -> None:
    """Print a sign-in link that works once. There is no password to remember or leak."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    digest = hashlib.sha256(code.encode()).hexdigest()
    write_private(DATA / "pairing.json", {"code_hash": digest, "expires": time.time() + CODE_MINUTES * 60})
    print(f"Open this on the phone within {CODE_MINUTES} minutes:\n\n  {address.rstrip('/')}/#pair={code}\n")
    print(f"or type this code in the app: {code}")


def redeem(code: str) -> bool:
    path = DATA / "pairing.json"
    try:
        saved = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    digest = hashlib.sha256(re.sub(r"[^0-9A-Z]", "", code.upper()).encode()).hexdigest()
    if time.time() > saved["expires"] or not hmac.compare_digest(digest, saved["code_hash"]):
        return False
    path.unlink()
    return True


# ── the Anki client ──────────────────────────────────────────────────────────


class Phone:
    """Owns the collection. Every method runs on one worker thread."""

    def __init__(self, conf: dict) -> None:
        self.conf = conf
        self.dir = DATA / "phone"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "collection.anki2"
        self.col = Collection(str(self.path))
        self.media = Path(self.col.media.dir()).resolve()
        self.auth = None
        self.sync_state = "never"
        self.ops = sqlite3.connect(self.dir / "ops.db", check_same_thread=False)
        self.ops.execute("create table if not exists ops (uid text primary key, at integer, result text)")
        self.ops.commit()

    def close(self) -> None:
        self.col.close()
        self.ops.close()

    # sync -------------------------------------------------------------------

    def sync(self) -> str:
        try:
            if self.auth is None:
                self.auth = self.col.sync_login(
                    self.conf["sync_user"], self.conf["sync_password"], f"http://127.0.0.1:{SYNC_PORT}/"
                )
            out = self.col.sync_collection(self.auth, False)
            need = out.ChangesRequired.Name(out.required)
            if need == "FULL_UPLOAD":
                # The server is empty. Only the desktop may seed it, never the phone.
                self.sync_state = "waiting_for_desktop"
                return self.sync_state
            if need in ("FULL_DOWNLOAD", "FULL_SYNC"):
                self._full_download()
            # Two empty collections also count as in sync, but there is nothing to review yet.
            self.sync_state = "ok" if self.col.card_count() else "waiting_for_desktop"
            if not self.col.media_sync_status().active:
                self.col.sync_media(self.auth)  # runs in the background
        except Exception as exc:  # noqa: BLE001 - reviewing must go on without sync
            log.warning("sync failed: %s", exc)
            self.auth = None
            self.sync_state = "error"
        return self.sync_state

    def _full_download(self) -> None:
        had_cards = self.col.card_count() > 0
        self.col.close_for_full_sync()
        try:
            if had_cards:
                backups = self.dir / "backups"
                backups.mkdir(exist_ok=True)
                shutil.copy2(self.path, backups / f"collection-{int(time.time())}.anki2")
            self.col.full_upload_or_download(auth=self.auth, server_usn=None, upload=False)
        finally:
            self.col.reopen(after_full_sync=True)

    # reading ----------------------------------------------------------------

    def decks(self) -> list[dict]:
        found: list[dict] = []

        def walk(node, prefix: str) -> None:
            for child in node.children:
                name = f"{prefix}{child.name}"
                found.append(
                    {
                        "id": str(child.deck_id),
                        "name": name,
                        "new": child.new_count,
                        "learn": child.learn_count,
                        "review": child.review_count,
                        "total": child.total_including_children,
                    }
                )
                walk(child, f"{name} / ")

        walk(self.col.sched.deck_due_tree(), "")
        return [d for d in found if d["total"]]

    def batch(self, deck: int | None, limit: int = 100) -> dict:
        state = self.sync()
        decks = self.decks()
        ids = [int(d["id"]) for d in decks]
        if deck not in ids:
            current = int(self.col.decks.get_current_id())
            busiest = max(decks, key=lambda d: d["review"] + d["learn"] + d["new"], default=None)
            deck = current if current in ids else int(busiest["id"]) if busiest else None
        cards: list[dict] = []
        styles: list[str] = []  # cards of one type share theirs, and it can be far bigger than the card
        new_left = tomorrow = 0
        if deck is not None:
            dids = ids2str(self.col.decks.deck_and_child_ids(deck))
            new_left = self.col.db.scalar(f"select count() from cards where queue = 0 and did in {dids}")
            tomorrow = self.col.db.scalar(
                f"select count() from cards where did in {dids} and (queue in (2, 3) and due = ? or queue = 1 and due >= ?)",
                self.col.sched.today + 1, self.col.sched.day_cutoff,
            )
            day_began = (self.col.sched.day_cutoff - 86400) * 1000
            seen_today = set(self.col.db.list("select cid from revlog where type < 4 and id >= ?", day_began))
            self.col.decks.select(deck)
            queued = self.col.sched.get_queued_cards(fetch_limit=limit)
            kinds = {0: "new", 1: "learn", 2: "review"}
            size = 0
            for item in queued.cards:
                payload = self.card(item.card.id, item.states)
                size += len(payload["q"]) + len(payload["a"])
                if cards and size > MAX_BATCH:
                    break
                css = payload.pop("css")
                if css not in styles:
                    styles.append(css)
                payload["style"] = styles.index(css)
                payload["kind"] = kinds.get(item.queue, "review")
                payload["today"] = item.card.id in seen_today
                if payload["kind"] == "learn" and item.card.due > 1_000_000_000:
                    payload["due_at"] = item.card.due * 1000
                cards.append(payload)
        # Learning cards that Anki holds back for now, so that they do not turn up unexplained.
        later = [None, 0]
        if deck is not None:
            shown = ids2str([c["id"] for c in cards])
            later = self.col.db.first(
                f"select min(due), count() from cards where queue = 1 and did in {dids} and id not in {shown} and due < ?",
                self.col.sched.day_cutoff,
            )
        return {
            **self.progress(),
            "later": {"at": (later[0] or 0) * 1000, "count": later[1]},
            "sync": state,
            "deck": str(deck) if deck is not None else None,
            "decks": decks,
            "add_deck": ADD_DECK,
            "cards": cards,
            "styles": styles,
            "new_left": new_left,
            "tomorrow": tomorrow,
            "fetched_at": int(time.time() * 1000),
        }

    def progress(self) -> dict:
        """Words per day, and how long a word takes this person, so the phone can say minutes and not just cards."""
        ends = self.col.sched.day_cutoff
        rows = self.col.db.all(  # one row per word and day of the last 14; day 0 is today
            "select (? - r.id / 1000) / 86400 as ago, (? - f.first / 1000) / 86400, count(), sum(r.time) from revlog r "
            "join (select cid, min(id) as first from revlog where type < 4 group by cid) f on f.cid = r.cid "
            "where r.type < 4 and r.id >= ? group by r.cid, ago",
            ends - 1, ends - 1, (ends - 14 * 86400) * 1000,
        )
        days = Counter(ago for ago, *_ in rows)
        today = [r for r in rows if r[0] == 0]

        def seconds(some: list, per_answer: bool = False, usual: float = 8) -> float:
            count = sum(r[2] for r in some) if per_answer else len(some)
            return sum(r[3] for r in some) / count / 1000 if count >= 20 else usual

        return {
            "day_ends": ends * 1000,
            "words_today": len(today),
            "new_today": sum(first == 0 for _, first, *_ in today),
            "ms_today": sum(r[3] for r in today),
            "week": [days[ago] for ago in range(6, -1, -1)],
            "pace": {  # seconds: a word on its first day, a word on a later day, a single answer
                "new": seconds([r for r in rows if r[0] == r[1]], usual=30),
                "review": seconds([r for r in rows if r[0] < r[1]]),
                "answer": seconds(rows, per_answer=True),
            },
        }

    def card(self, cid: int, states=None) -> dict:
        card = self.col.get_card(cid)
        out = card.render_output()
        name = card.note().fields[card.note_type()["sortf"]]
        return {
            "id": str(cid),
            "word": html.unescape(re.sub(r"<[^>]*>", "", SOUND_TAG.sub("", name))).strip()[:60],
            "ord": card.ord + 1,
            "css": self._inline_css(card.note_type()["css"]),
            "q": self._inline_html(TYPE_TAG.sub("", out.question_text)),
            "a": self._inline_html(TYPE_TAG.sub(lambda m: self._typed(card, *m.groups()), out.answer_text)),
            "q_audio": [t.filename for t in out.question_av_tags if hasattr(t, "filename")],
            "a_audio": [t.filename for t in out.answer_av_tags if hasattr(t, "filename")],
            "buttons": self.buttons(cid, states),
        }

    def _typed(self, card, filters: str | None, field: str) -> str:
        """The phone has no box to type in, but the answer side still has to say what is right."""
        text = dict(card.note().items()).get(field, "")
        if "cloze:" in (filters or ""):
            text = self.col.extract_cloze_for_typing(text, card.ord + 1)
        return SOUND_TAG.sub("", text)

    def buttons(self, cid: int, states=None) -> list[dict]:
        states = states or self.col._backend.get_scheduling_states(cid)
        labels = self.col._backend.describe_next_states(states)
        result = []
        for label, state in zip(labels, (states.again, states.hard, states.good, states.easy)):
            secs = None
            kind = state.normal.WhichOneof("kind")
            if kind == "learning":
                secs = state.normal.learning.scheduled_secs
            elif kind == "relearning":
                secs = state.normal.relearning.learning.scheduled_secs
            if secs is not None and secs >= 43200:
                secs = None  # not coming back today
            result.append({"label": re.sub("[\u2068\u2069]", "", label), "secs": secs})
        return result

    def lookup(self, word: str) -> dict:
        nid = self.col.db.scalar("select id from notes where sfld = ? collate nocase limit 1", word.strip())
        cid = nid and self.col.db.scalar("select id from cards where nid = ? order by ord limit 1", nid)
        if not cid:
            return {"found": False}
        kind, queue = self.col.db.first("select type, queue from cards where id = ?", cid)
        return {"found": True, "card": self.card(cid), "is_new": kind == 0, "suspended": queue == -1}

    # media ------------------------------------------------------------------

    def media_file(self, name: str) -> Path | None:
        return file_in(self.media, name)

    def _data_uri(self, name: str) -> str | None:
        if re.match(r"[a-z][a-z0-9+.-]*:|//", name, re.IGNORECASE):
            return None
        path = self.media_file(urllib.request.unquote(name))
        if not path or path.stat().st_size > MAX_PICTURE:
            return None
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"

    def _inline_css(self, css: str, depth: int = 0) -> str:
        """Cards render in a sandboxed frame that cannot load files, so inline them."""

        def imported(m: re.Match) -> str:
            path = self.media_file(m[1])
            if not path or depth > 2:
                return ""
            return self._inline_css(path.read_text("utf8", "replace"), depth + 1)

        def linked(m: re.Match) -> str:
            uri = self._data_uri(m[1])
            return f'url("{uri}")' if uri else m[0]

        return CSS_URL.sub(linked, CSS_IMPORT.sub(imported, css))

    def _inline_html(self, text: str) -> str:
        def image(m: re.Match) -> str:
            uri = self._data_uri(html.unescape(m[3]))
            return f"{m[1]}{m[2]}{uri or m[3]}{m[2]}"

        text = IMG_SRC.sub(image, PLAY_TAG.sub("", text))
        return re.sub(
            r"(<style[^>]*>)(.*?)(</style>)", lambda m: m[1] + self._inline_css(m[2]) + m[3], text, flags=re.DOTALL | re.IGNORECASE
        )

    # writing ----------------------------------------------------------------

    def apply(self, ops: list[dict]) -> list[dict]:
        """Apply phone operations in order. Re-sending one is harmless: uid is remembered."""
        handlers = {"answer": self._answer, "suspend": self._suspend, "promote": self._promote}
        handlers |= {"add": self._add, "more": self._more}
        results = []
        for op in ops:
            uid = str(op["uid"])
            row = self.ops.execute("select result from ops where uid = ?", (uid,)).fetchone()
            if row:
                results.append(json.loads(row[0]))
                continue
            try:
                res = handlers[op["type"]](op)
            except Exception as exc:  # noqa: BLE001 - one bad op must not block the rest
                log.warning("this was not applied: %s because: %s", op, exc)  # the phone lets go of it now
                res = {"status": "failed", "error": str(exc)}
            res["uid"] = uid
            self.ops.execute("insert into ops values (?, ?, ?)", (uid, int(time.time()), json.dumps(res)))
            self.ops.commit()
            results.append(res)
        return results

    def _drop_queue(self) -> None:
        """While Anki has a queue cached it only takes answers for the card on top, and the phone's come in any order.
        Every statement but a select drops that cache; this one changes nothing."""
        self.col.db.execute("pragma data_version")

    def _answer(self, op: dict) -> dict:
        cid, rating = int(op["card"]), int(op["rating"])
        if rating not in range(4):
            raise ValueError("bad rating")
        now = int(time.time() * 1000)
        at = max(min(int(op["at"]), now), now - 30 * 86_400_000)
        row = self.col.db.first("select queue, due from cards where id = ?", cid)
        if row is None:
            return {"status": "missing"}
        if op.get("kind") == "learn" and row[0] == 2 and row[1] > self.col.sched.today:
            return {"status": "superseded"}  # the phone showed a learning step that is already finished
        latest = self.col.db.scalar("select max(id) from revlog where cid = ?", cid)
        if latest and latest >= at:
            return {"status": "superseded"}  # reviewed later somewhere else
        self._drop_queue()
        states = self.col._backend.get_scheduling_states(cid)
        self.col.sched.answer_card(
            sp.CardAnswer(
                card_id=cid,
                current_state=states.current,
                new_state=(states.again, states.hard, states.good, states.easy)[rating],
                rating=rating,
                answered_at_millis=at,
                milliseconds_taken=max(0, min(int(op.get("took", 0)), 60_000)),
            )
        )
        return {"status": "ok", "card": str(cid), "buttons": self.buttons(cid)}

    def _suspend(self, op: dict) -> dict:
        self.col.sched.suspend_cards([int(op["card"])])
        return {"status": "ok"}

    def _promote(self, op: dict) -> dict:
        cid = int(op["card"])
        kind, queue = self.col.db.first("select type, queue from cards where id = ?", cid)
        if queue == -1:
            self.col.sched.unsuspend_cards([cid])
        if kind != 0:
            return {"status": "already"}
        self.col.sched.reposition_new_cards([cid], 0, 1, False, False)
        return {"status": "ok"}

    def _more(self, op: dict) -> dict:
        """Raise or lower today's limit of new cards; tomorrow it is back to the deck's own setting."""
        if int(op["at"]) < (self.col.sched.day_cutoff - 86400) * 1000:
            return {"status": "superseded"}  # handed in late: it was about a day that is over
        self.col.decks.select(int(op["deck"]))
        self.col.sched.extend_limits(max(-100, min(int(op["count"]), 100)), 0)
        return {"status": "ok"}

    def _add(self, op: dict) -> dict:
        front, back = (str(op.get(k, "")).strip() for k in ("front", "back"))
        if not front:
            raise ValueError("empty card")
        note = self.col.new_note(self._basic())
        note.fields[0], note.fields[1] = (html.escape(s).replace("\n", "<br>") for s in (front, back))
        self.col.add_note(note, self.col.decks.id(ADD_DECK))
        return {"status": "ok"}

    def _basic(self) -> dict:
        """A plain front and back. Its name depends on the desktop's language, and it may have been deleted."""
        models = self.col.models
        named = models.by_name("Basic")
        if named and len(named["flds"]) > 1:
            return named
        for m in models.all():
            if len(m["flds"]) == 2 and len(m["tmpls"]) == 1 and m["type"] == 0:
                return m
        _, stock = get_stock_notetypes(self.col)[0]
        return models.get(models.add_dict(stock(self.col)).id)


# ── web ──────────────────────────────────────────────────────────────────────

failures: deque[float] = deque(maxlen=50)
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' data:; "
    "img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def make_token(conf: dict, days: float = 400) -> str:  # 400 days is the longest browsers allow
    expires = str(int(time.time() + days * 86400))
    return f"{expires}.{hmac.new(conf['session_key'].encode(), expires.encode(), 'sha256').hexdigest()}"


def days_left(request: Request) -> float:
    expires, _, sig = request.cookies.get(COOKIE, "").partition(".")
    good = hmac.new(request.app.state.conf["session_key"].encode(), expires.encode(), "sha256").hexdigest()
    if not hmac.compare_digest(sig.encode(), good.encode()) or not expires.isdigit():
        return 0
    return (int(expires) - time.time()) / 86400


def sign_in(res: Response, conf: dict) -> Response:
    res.set_cookie(
        COOKIE, make_token(conf), max_age=400 * 86400, httponly=True, secure=not INSECURE, samesite="strict"
    )
    return res


def guarded(handler):
    async def wrapped(request: Request) -> Response:
        left = days_left(request)
        if left <= 0:
            return JSONResponse({"error": "login"}, 401)
        if request.method == "POST" and request.headers.get("x-app") != "1":
            return JSONResponse({"error": "bad request"}, 400)
        res = await handler(request)
        return sign_in(res, request.app.state.conf) if left < 399 else res  # a phone in use stays signed in

    return wrapped


async def on_worker(request: Request, fn, *args):
    return await asyncio.get_running_loop().run_in_executor(request.app.state.pool, fn, *args)


async def read_json(request: Request, limit: int) -> dict:
    """Anyone can reach the sign-in, so nothing is read without a limit."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413)
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise HTTPException(400)
    return value


async def login(request: Request) -> Response:
    now = time.time()
    if sum(t > now - 600 for t in failures) >= 8:
        return JSONResponse({"error": "too many attempts, wait 10 minutes"}, 429)
    if not redeem(str((await read_json(request, 1000)).get("code", ""))[:40]):
        failures.append(now)
        return JSONResponse({"error": "wrong code"}, 403)
    return sign_in(JSONResponse({"ok": True}), request.app.state.conf)


@guarded
async def get_batch(request: Request) -> Response:
    deck = request.query_params.get("deck", "")
    phone = request.app.state.phone
    batch = await on_worker(request, phone.batch, int(deck) if deck.isdigit() else None)
    running, state = request.query_params.get("app", "")[:12], request.app.state
    if running != state.seen_version:  # tells a phone stuck on an old version from a real bug
        log.info("a phone runs version %r, current is %r", running, state.version)
        state.seen_version = running
    return JSONResponse({**batch, "version": state.version})


@guarded
async def get_lookup(request: Request) -> Response:
    word = request.query_params.get("w", "")[:100]
    return JSONResponse(await on_worker(request, request.app.state.phone.lookup, word))


@guarded
async def post_ops(request: Request) -> Response:
    ops = (await read_json(request, 10_000_000)).get("ops", [])[:1000]
    phone = request.app.state.phone
    results = await on_worker(request, phone.apply, ops)
    request.app.state.pool.submit(phone.sync)  # hand it to the sync server right away
    return JSONResponse({"results": results})


@guarded
async def get_media(request: Request) -> Response:
    path = request.app.state.phone.media_file(request.path_params["name"])
    if not path:
        return Response(status_code=404)
    # Never let a media file run as a page on this origin.
    headers = {"Cache-Control": "private, max-age=31536000", "Content-Security-Policy": "sandbox; default-src 'none'"}
    return FileResponse(path, headers={**headers, "X-Content-Type-Options": "nosniff"})


def build_page() -> tuple[str, str]:
    """The app as one file, so no cache on the way can pair a new page with an old script."""
    text = (STATIC / "index.html").read_text("utf8")
    for tag, name, inline in (
        ('<link rel="stylesheet" href="/style.css">', "style.css", "<style>\n{}</style>"),
        ('<script src="/text.js"></script>', "text.js", "<script>\n{}</script>"),
        ('<script src="/app.js"></script>', "app.js", "<script>\n{}</script>"),
    ):
        assert tag in text, tag
        text = text.replace(tag, inline.format((STATIC / name).read_text("utf8")))
    text = text.replace("<html", f'<html data-lang="{html.escape(LANGUAGE)}"', 1)
    version = hashlib.sha256(text.encode()).hexdigest()[:12]
    return text.replace("<html", f'<html data-version="{version}"', 1), version


async def index(request: Request) -> Response:
    headers = {"Cache-Control": "no-cache", "Content-Security-Policy": CSP, "Referrer-Policy": "no-referrer"}
    return Response(request.app.state.page, headers=headers, media_type="text/html")


async def static(request: Request) -> Response:
    name = request.path_params["name"]
    path = file_in(STATIC, name)
    if not path:
        return Response(status_code=404)
    headers = {"Cache-Control": "no-cache", "Content-Security-Policy": CSP, "Referrer-Policy": "no-referrer"}
    kind = "application/manifest+json" if path.suffix == ".webmanifest" else None
    return FileResponse(path, headers={**headers, "X-Content-Type-Options": "nosniff"}, media_type=kind)


def start_sync_server(conf: dict) -> subprocess.Popen:
    base = DATA / "sync"
    base.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "SYNC_USER1": f"{conf['sync_user']}:{conf['sync_password']}",
        "SYNC_BASE": str(base),
        "SYNC_HOST": "127.0.0.1",
        "SYNC_PORT": str(SYNC_PORT),
        "RUST_LOG": "anki=warn",
    }
    proc = subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{SYNC_PORT}/health", timeout=1).close()
            return proc
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError("Anki sync server did not start")


async def keep_synced(app: Starlette) -> None:
    """Fetch what the desktop uploads (audio above all) before anyone opens the app."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(SYNC_EVERY)
        await loop.run_in_executor(app.state.pool, app.state.phone.sync)


@asynccontextmanager
async def lifespan(app: Starlette):
    os.umask(0o077)
    conf = json.loads((DATA / "secrets.json").read_text())
    app.state.conf = conf
    app.state.page, app.state.version = build_page()
    app.state.seen_version = None
    app.state.pool = pool = ThreadPoolExecutor(1)
    server = start_sync_server(conf)
    loop = asyncio.get_running_loop()
    try:
        app.state.phone = await loop.run_in_executor(pool, Phone, conf)
        await loop.run_in_executor(pool, app.state.phone.sync)
        syncing = asyncio.create_task(keep_synced(app))
        yield
        syncing.cancel()
        await loop.run_in_executor(pool, app.state.phone.close)
    finally:
        pool.shutdown()
        server.terminate()


app = Starlette(
    lifespan=lifespan,
    middleware=[Middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)],  # home uplinks are slow
    routes=[
        Route("/api/login", login, methods=["POST"]),
        Route("/api/batch", get_batch),
        Route("/api/lookup", get_lookup),
        Route("/api/ops", post_ops, methods=["POST"]),
        Route("/media/{name}", get_media),
        Route("/", index),
        Route("/{name}", static),
    ],
)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] and not (sys.argv[1] == "pair" and len(sys.argv) == 3):
        sys.exit("usage: server.py [setup | pair https://your.address]")
    elif not (DATA / "secrets.json").exists():
        sys.exit(f"nothing in {DATA} yet; run this first: {sys.executable} server.py setup")
    elif sys.argv[1:]:
        pair(sys.argv[2])
    else:
        uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
