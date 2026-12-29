"""Runs the real server and a real "desktop" collection against each other, with a made-up deck."""

import os
import shutil
import socket
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest
import requests
from anki.collection import Collection
from anki.errors import SyncError

ROOT = Path(__file__).resolve().parent.parent
WORDS = ["apple", "brave", "cloud", "dance", "eager", "flame", "grape", "honey"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.data = tmp / "data"
        self.port, self.sync_port = free_port(), free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.env = {
            **os.environ,
            "ANKI_PHONE_DATA": str(self.data),
            "ANKI_PHONE_PORT": str(self.port),
            "ANKI_PHONE_SYNC_PORT": str(self.sync_port),
            "ANKI_PHONE_INSECURE_COOKIE": "1",
            "ANKI_PHONE_SYNC_EVERY": "1",
        }
        subprocess.run([sys.executable, ROOT / "server.py", "setup"], env=self.env, check=True, capture_output=True)
        self.proc = None
        self.auth = None
        (tmp / "desktop").mkdir(exist_ok=True)
        self.desktop = Collection(str(tmp / "desktop" / "collection.anki2"))
        self.start()

    def start(self) -> None:
        self.log = open(self.tmp / "server.log", "a")
        self.proc = subprocess.Popen([sys.executable, ROOT / "server.py"], env=self.env, stdout=self.log, stderr=self.log)
        for _ in range(100):
            try:
                requests.get(self.url, timeout=1)
                return
            except requests.ConnectionError:
                assert self.proc.poll() is None, (self.tmp / "server.log").read_text()
                time.sleep(0.1)
        raise AssertionError("server did not start")

    def stop(self) -> None:
        if self.proc:
            self.proc.terminate()
            self.proc.wait(15)
            self.proc = None

    def static_copy(self) -> Path:
        """Files the next start() serves instead of the repository's, to act out a new release."""
        copy = shutil.copytree(ROOT / "static", self.tmp / "static")
        self.env["ANKI_PHONE_STATIC"] = str(copy)
        return copy

    def close(self) -> None:
        self.stop()
        self.desktop.close()

    def seed(self) -> None:
        col = self.desktop
        with wave.open(str(Path(col.media.dir()) / "beep.wav"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
            w.writeframes(b"\0\0" * 800)
        deck = col.decks.id("Words")
        basic = col.models.by_name("Basic")
        for word in WORDS:
            note = col.new_note(basic)
            note.fields[:] = [f"{word}", f"meaning of {word} [sound:beep.wav]"]
            col.add_note(note, deck)
        col.decks.select(deck)

    def desktop_sync(self) -> str:
        for _ in range(20):
            try:
                return self._desktop_sync()
            except SyncError as exc:  # the phone's side was syncing that very moment; a person would press Sync again
                if "one copy" not in str(exc):
                    raise
                time.sleep(0.25)
        raise AssertionError("the sync server stayed busy")

    def _desktop_sync(self) -> str:
        import json

        conf = json.loads((self.data / "secrets.json").read_text())
        col = self.desktop
        if self.auth is None:
            self.auth = col.sync_login(conf["sync_user"], conf["sync_password"], f"http://127.0.0.1:{self.sync_port}/")
        out = col.sync_collection(self.auth, False)
        need = out.ChangesRequired.Name(out.required)
        if need.startswith("FULL"):
            col.close_for_full_sync()
            col.full_upload_or_download(auth=self.auth, server_usn=None, upload=True)
            col.reopen(after_full_sync=True)
        col.sync_media(self.auth)
        while col.media_sync_status().active:
            time.sleep(0.05)
        return need

    def pairing_code(self) -> str:
        cmd = [sys.executable, ROOT / "server.py", "pair", self.url]
        out = subprocess.run(cmd, env=self.env, check=True, capture_output=True, text=True).stdout
        return out.split("#pair=")[1].split()[0]

    def client(self) -> requests.Session:
        s = requests.Session()
        s.headers["x-app"] = "1"
        assert s.post(f"{self.url}/api/login", json={"code": self.pairing_code()}).ok
        return s

    def reviews(self) -> list:
        return self.desktop.db.all("select cid, ease, id from revlog order by id")


@pytest.fixture
def empty_world(tmp_path):
    world = World(tmp_path)
    yield world
    world.close()


@pytest.fixture
def world(empty_world):
    empty_world.seed()
    assert empty_world.desktop_sync() == "FULL_UPLOAD"
    return empty_world
