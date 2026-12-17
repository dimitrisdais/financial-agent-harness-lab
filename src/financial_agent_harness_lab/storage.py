"""Writes for metadata that must survive a failed attempt."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

RETRY_SECONDS = 30.0


def _replace(temporary, path):
    """os.replace, retried while Windows reports a sharing violation: a sync client (OneDrive), indexer or
    virus scanner can hold a just-written file open for a moment."""
    waited, delay = 0.0, 0.05
    while True:
        try:
            return os.replace(temporary, path)
        except PermissionError:
            if waited >= RETRY_SECONDS:
                raise
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, 1.0)


def atomic_bytes(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        _replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except PermissionError:
            pass


def atomic_json(path, value):
    atomic_bytes(path,(json.dumps(value,ensure_ascii=False,indent=2)+"\n").encode())
