import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread

from .ledger import ledgerIdentity
from .market import orderInt
from .trading import Config

EDITABLE = tuple(field.name for field in fields(Config) if field.name not in ("liveEnabled", "allowedMints"))


def storedIdentity(path):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return ledgerIdentity(db)


class PaperControls:
    def __init__(self, dbPath, configPath, examplePath, runPaper):
        self.baseDb = self.dbPath = dbPath
        self.configPath = configPath
        self.examplePath = examplePath
        self.runPaper = runPaper
        self.lock = Lock()
        self.stop = Event()
        self.pause = Event()
        self.thread = None
        self.error = None

    def active(self):
        return self.thread is not None and self.thread.is_alive()

    def requirePaper(self):
        identity = storedIdentity(self.baseDb)
        if identity and not identity.startswith("paper:"):
            raise ValueError("This viewer is open on a replay ledger. Open a paper ledger to use run controls.")
        return identity

    def config(self):
        path = self.configPath if self.configPath.exists() else self.examplePath
        return Config.load(path)

    def settings(self):
        cfg = self.config()
        return {
            "fields": {name: str(getattr(cfg, name)) for name in EDITABLE},
            "filename": self.configPath.name,
            "saved": self.configPath.exists(),
            "writable": self.configPath.resolve() != self.examplePath.resolve(),
        }

    def save(self, payload):
        self.requirePaper()
        if self.active():
            raise ValueError("Stop the paper run before saving settings.")
        if self.configPath.resolve() == self.examplePath.resolve():
            raise ValueError("Open a local config file to save settings.")
        if not isinstance(payload, dict) or set(payload) != set(EDITABLE):
            raise ValueError("Provide every paper setting once.")
        try:
            values = {name: orderInt(payload[name]) for name in EDITABLE}
        except ValueError:
            raise ValueError("Settings must use nonnegative whole units.") from None
        current = self.config()
        cfg = Config.fromMapping({**asdict(current), **values})
        self.configPath.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.configPath.parent,
                                    delete=False) as output:
                temp = Path(output.name)
                output.write(json.dumps(asdict(cfg), indent=2) + "\n")
            os.replace(temp, self.configPath)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return self.settings()

    def status(self, mode):
        active = self.active()
        filePaused = mode == "paper" and (self.dbPath.parent / "PAUSE").exists()
        if active:
            state = "stopping" if self.stop.is_set() else "paused" if filePaused or self.pause.is_set() else "running"
        else:
            state = "error" if self.error else "stopped"
        return {
            "state": state,
            "error": self.error,
            "filename": self.dbPath.name,
            "readOnly": mode == "replay",
            "filePaused": filePaused,
            "pausedInPanel": active and self.pause.is_set(),
        }

    def act(self, action):
        baseIdentity = self.requirePaper()
        if action == "start":
            if self.active():
                raise ValueError("A paper run is already active.")
            cfg = self.config()
            self.dbPath = self.baseDb
            if baseIdentity is not None and baseIdentity != cfg.paperIdentity():
                self.dbPath = self.baseDb.with_name(
                    f"{self.baseDb.stem}-{cfg.fingerprint()[:16]}{self.baseDb.suffix}")
            self.error = None
            self.stop.clear()
            self.pause.clear()
            self.thread = Thread(target=self.work, args=(self.dbPath, cfg), daemon=True)
            self.thread.start()
        elif action in ("pause", "resume", "stop"):
            if not self.active() or self.stop.is_set():
                raise ValueError("There is no active paper run to control.")
            if action == "pause":
                self.pause.set()
            elif action == "resume":
                self.pause.clear()
            else:
                self.stop.set()
        else:
            raise ValueError("Unknown paper action.")
        return self.status("paper")

    def work(self, path, cfg):
        try:
            self.runPaper(path, cfg, stop=self.stop, pause=self.pause)
        except ValueError as error:
            self.error = str(error)
        except (OSError, sqlite3.Error):
            self.error = "Paper run stopped. Check local ledger access."

    def close(self):
        self.stop.set()
        if self.active():
            self.thread.join(timeout=8)
