"""Atomic writes for session files that tolerate sync clients (OneDrive) briefly locking the target.

Same temporary-file-then-replace protocol and retry as storage.atomic_bytes (whose source is copied into
every run's runner snapshot); kept separate so session files never depend on the solver runner modules.
"""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

RETRY_SECONDS = 30.0


def _retry(action):
    deadline, delay, waited = RETRY_SECONDS, 0.05, 0.0
    while True:
        try:
            return action()
        except PermissionError:
            # A sync or indexing process holding the file open; give up only after `deadline` seconds.
            if waited >= deadline:
                raise
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, 1.0)


def atomic_bytes(path, content):
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        _retry(lambda: os.replace(temporary, path))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except PermissionError:
            pass


def atomic_json(path, value):
    atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def unlink(path):
    _retry(lambda: Path(path).unlink())
